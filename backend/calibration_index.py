"""Spatial index for DRCOG Bike Counts, Active Transportation Corridors, and COTREX metadata.

Stdlib-only so Flask `/api/inspect-edge` and `golden_routes.py` corridor coverage
diagnostics can query nearest bike count stations, active transportation corridors,
and COTREX trail attributes without external GIS dependencies.
"""

import json
import math
import os
import threading

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DRCOG_COUNTS_PATH = os.path.join(BACKEND_DIR, "drcog_bike_counts.json")
DEFAULT_DRCOG_CORRIDORS_PATH = os.path.join(BACKEND_DIR, "drcog_active_corridors.json")
DEFAULT_COTREX_PATH = os.path.join(BACKEND_DIR, "cotrex_bike_offstreet_data.json")


def _haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp * 0.5) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl * 0.5) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _point_to_seg_m(lat, lon, lat1, lon1, lat2, lon2):
    # Local equirectangular projection around query point (accurate within a few km)
    cos_lat = math.cos(math.radians(lat))
    kx = 111320.0 * cos_lat
    ky = 110540.0
    x1 = (lon1 - lon) * kx
    y1 = (lat1 - lat) * ky
    x2 = (lon2 - lon) * kx
    y2 = (lat2 - lat) * ky
    dx = x2 - x1
    dy = y2 - y1
    denom = dx * dx + dy * dy
    if denom <= 1e-12:
        return math.hypot(x1, y1)
    t = max(0.0, min(1.0, -(x1 * dx + y1 * dy) / denom))
    px = x1 + t * dx
    py = y1 + t * dy
    return math.hypot(px, py)


def _iter_line_coords(geom):
    if not isinstance(geom, dict):
        return
    gtype = geom.get("type")
    coords = geom.get("coordinates") or []
    if gtype == "LineString":
        yield coords
    elif gtype == "MultiLineString":
        for line in coords:
            yield line


class CalibrationIndex:
    """Lazy-loaded grid spatial index for DRCOG calibration layers & COTREX metadata."""

    def __init__(
        self,
        counts_path=DEFAULT_DRCOG_COUNTS_PATH,
        corridors_path=DEFAULT_DRCOG_CORRIDORS_PATH,
        cotrex_path=DEFAULT_COTREX_PATH,
        cell_size=0.002,
    ):
        self.counts_path = counts_path
        self.corridors_path = corridors_path
        self.cotrex_path = cotrex_path
        self.cell_size = float(cell_size)

        self._lock = threading.Lock()
        self._loaded = False
        self._counts = []  # list of dicts
        self._counts_grid = {}
        self._corridor_segs = []  # list of (lat1, lon1, lat2, lon2, meta_dict)
        self._corridor_grid = {}
        self._cotrex_segs = []  # list of (lat1, lon1, lat2, lon2, meta_dict)
        self._cotrex_grid = {}

    def _cell(self, lat, lon):
        return (int(math.floor(lat / self.cell_size)), int(math.floor(lon / self.cell_size)))

    def _add_line_seg(self, seg_list, grid, lat1, lon1, lat2, lon2, meta):
        idx = len(seg_list)
        seg_list.append((lat1, lon1, lat2, lon2, meta))
        c1 = self._cell(min(lat1, lat2), min(lon1, lon2))
        c2 = self._cell(max(lat1, lat2), max(lon1, lon2))
        if (c2[0] - c1[0]) > 40 or (c2[1] - c1[1]) > 40:
            return
        for x in range(c1[0], c2[0] + 1):
            for y in range(c1[1], c2[1] + 1):
                grid.setdefault((x, y), []).append(idx)

    def ensure_loaded(self):
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            self._load_counts()
            self._load_corridors()
            self._load_cotrex()
            self._loaded = True

    def _load_counts(self):
        if not self.counts_path or not os.path.isfile(self.counts_path):
            return
        try:
            with open(self.counts_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            print(f"[Calibration] Could not load DRCOG bike counts: {exc}")
            return
        for feat in data.get("features") or []:
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or []
            if geom.get("type") != "Point" or len(coords) < 2:
                continue
            lon, lat = float(coords[0]), float(coords[1])
            props = feat.get("properties") or {}
            rec = {
                "count_loc_id": props.get("COUNT_LOC_ID"),
                "name": props.get("NAME") or "DRCOG Count Station",
                "county": props.get("COUNTY") or "",
                "loc_detail": props.get("LOC_DETAIL") or "",
                "median_daily_bikes": props.get("MEDIAN_DAILY_BIKES"),
                "mean_daily_bikes": props.get("MEAN_DAILY_BIKES"),
                "sample_count": props.get("SAMPLE_COUNT"),
                "latest_year": props.get("LATEST_YEAR"),
                "lat": lat,
                "lon": lon,
            }
            idx = len(self._counts)
            self._counts.append(rec)
            self._counts_grid.setdefault(self._cell(lat, lon), []).append(idx)

    def _load_corridors(self):
        if not self.corridors_path or not os.path.isfile(self.corridors_path):
            return
        try:
            with open(self.corridors_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            print(f"[Calibration] Could not load DRCOG active corridors: {exc}")
            return
        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            meta = {
                "name": props.get("NAME") or "DRCOG Active Corridor",
                "fac_type": props.get("FAC_TYPE") or "",
                "status": props.get("STATUS") or "",
                "surface": props.get("SURFACE") or "",
                "on_off": props.get("ON_OFF") or "",
            }
            for line in _iter_line_coords(feat.get("geometry")):
                for i in range(len(line) - 1):
                    p1, p2 = line[i], line[i + 1]
                    if len(p1) >= 2 and len(p2) >= 2:
                        self._add_line_seg(
                            self._corridor_segs,
                            self._corridor_grid,
                            float(p1[1]),
                            float(p1[0]),
                            float(p2[1]),
                            float(p2[0]),
                            meta,
                        )

    def _load_cotrex(self):
        if not self.cotrex_path or not os.path.isfile(self.cotrex_path):
            return
        try:
            with open(self.cotrex_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            print(f"[Calibration] Could not load COTREX trails: {exc}")
            return
        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            meta = {
                "name": props.get("NAME") or "COTREX Trail",
                "facility_type": props.get("FACILITYTYPE") or "",
                "surface": props.get("SOURCE_SURFACE_TYPE") or "",
                "bicycles_allowed": props.get("BICYCLES") or "Yes",
                "manager": props.get("MANAGER") or "",
                "plowed": props.get("PLOWED") or "",
                "seasonality": props.get("SEASONALITY") or "",
            }
            for line in _iter_line_coords(feat.get("geometry")):
                for i in range(len(line) - 1):
                    p1, p2 = line[i], line[i + 1]
                    if len(p1) >= 2 and len(p2) >= 2:
                        self._add_line_seg(
                            self._cotrex_segs,
                            self._cotrex_grid,
                            float(p1[1]),
                            float(p1[0]),
                            float(p2[1]),
                            float(p2[0]),
                            meta,
                        )

    def nearest_bike_count(self, lat, lon, max_dist_m=300.0):
        self.ensure_loaded()
        if not self._counts:
            return None
        cx, cy = self._cell(lat, lon)
        ring = max(1, int(math.ceil(max_dist_m / (self.cell_size * 85000.0))))
        best = None
        best_d = max_dist_m
        for dx in range(-ring, ring + 1):
            for dy in range(-ring, ring + 1):
                for idx in self._counts_grid.get((cx + dx, cy + dy), ()):
                    rec = self._counts[idx]
                    d = _haversine_m(lat, lon, rec["lat"], rec["lon"])
                    if d <= best_d:
                        best_d = d
                        best = rec
        if best is None:
            return None
        out = dict(best)
        out["distance_meters"] = round(best_d, 1)
        return out

    def match_active_corridor(self, lat, lon, max_dist_m=25.0):
        self.ensure_loaded()
        if not self._corridor_segs:
            return None
        cx, cy = self._cell(lat, lon)
        best = None
        best_d = max_dist_m
        seen = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in self._corridor_grid.get((cx + dx, cy + dy), ()):
                    if idx in seen:
                        continue
                    seen.add(idx)
                    lat1, lon1, lat2, lon2, meta = self._corridor_segs[idx]
                    d = _point_to_seg_m(lat, lon, lat1, lon1, lat2, lon2)
                    if d <= best_d:
                        best_d = d
                        best = meta
        if best is None:
            return None
        out = dict(best)
        out["distance_meters"] = round(best_d, 1)
        return out

    def match_cotrex_trail(self, lat, lon, max_dist_m=20.0):
        self.ensure_loaded()
        if not self._cotrex_segs:
            return None
        cx, cy = self._cell(lat, lon)
        best = None
        best_d = max_dist_m
        seen = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in self._cotrex_grid.get((cx + dx, cy + dy), ()):
                    if idx in seen:
                        continue
                    seen.add(idx)
                    lat1, lon1, lat2, lon2, meta = self._cotrex_segs[idx]
                    d = _point_to_seg_m(lat, lon, lat1, lon1, lat2, lon2)
                    if d <= best_d:
                        best_d = d
                        best = meta
        if best is None:
            return None
        out = dict(best)
        out["distance_meters"] = round(best_d, 1)
        return out

    def summarize_route_corridor_coverage(self, segments, corridor_dist_m=30.0, count_dist_m=150.0):
        """Compute DRCOG Active Transportation Corridor overlap & nearby bike count stations for a route."""
        self.ensure_loaded()
        total_m = 0.0
        atc_m = 0.0
        matched_stations = {}

        for seg in segments or []:
            length = float(seg.get("length") or 0.0)
            coords = seg.get("coords") or []
            if length <= 0.0 or len(coords) < 2:
                continue
            total_m += length
            mid_lat = (float(coords[0][0]) + float(coords[-1][0])) * 0.5
            mid_lon = (float(coords[0][1]) + float(coords[-1][1])) * 0.5
            if self.match_active_corridor(mid_lat, mid_lon, max_dist_m=corridor_dist_m) is not None:
                atc_m += length
            station = self.nearest_bike_count(mid_lat, mid_lon, max_dist_m=count_dist_m)
            if station and station.get("count_loc_id"):
                sid = station["count_loc_id"]
                if sid not in matched_stations or station["distance_meters"] < matched_stations[sid]["distance_meters"]:
                    matched_stations[sid] = station

        station_list = sorted(
            matched_stations.values(),
            key=lambda s: float(s.get("median_daily_bikes") or 0.0),
            reverse=True,
        )
        max_daily = max(
            (float(s.get("median_daily_bikes") or 0.0) for s in station_list),
            default=None,
        )
        return {
            "active_corridor_pct": round((atc_m / total_m * 100.0) if total_m > 0.0 else 0.0, 1),
            "active_corridor_meters": round(atc_m, 1),
            "nearby_count_stations": len(station_list),
            "peak_station_daily_bikes": round(max_daily, 1) if max_daily is not None else None,
            "top_stations": [
                {
                    "name": s["name"],
                    "median_daily_bikes": s["median_daily_bikes"],
                    "distance_meters": s["distance_meters"],
                }
                for s in station_list[:5]
            ],
        }


_DEFAULT_INDEX = None
_DEFAULT_INDEX_LOCK = threading.Lock()


def get_calibration_index():
    global _DEFAULT_INDEX
    if _DEFAULT_INDEX is None:
        with _DEFAULT_INDEX_LOCK:
            if _DEFAULT_INDEX is None:
                _DEFAULT_INDEX = CalibrationIndex()
    return _DEFAULT_INDEX
