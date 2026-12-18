#!/usr/bin/env python3
"""Import tracks and location history from Dawarich into Colorado Bike Map.

Supports both the live Dawarich v1 API (https://dawarich.lockdev.com) and local
Dawarich GPX/GeoJSON export files. Defaults to importing everything (all travel
modes, all regions, all dates, tracks + untracked point sessions) and exposes
composable flags to narrow by mode, region/bbox, source, date range, or distance.

Examples:
  # Dry-run everything from Dawarich
  python3 tools/import_dawarich.py --dry-run

  # Import everything from Dawarich into your account (idempotent)
  export DAWARICH_API_KEY=...
  export BIKE_MAP_TOKEN=cbm_...
  python3 tools/import_dawarich.py

  # Import only Front Range cycling tracks since 2025-01-01
  python3 tools/import_dawarich.py --modes cycling --region front-range --since 2025-01-01

  # Import from a local Dawarich GPX or GeoJSON export file
  python3 tools/import_dawarich.py --file ~/Downloads/dawarich-export.geojson
"""
from __future__ import annotations

import argparse
from collections import Counter
import datetime
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

DEFAULT_DAWARICH_URL = "https://dawarich.lockdev.com"
DEFAULT_BIKE_MAP_URL = "https://bike.lockdev.com"
USER_AGENT = "colorado-bike-map-dawarich-importer/1"

MODE_PRESETS: dict[str, set[str]] = {
    "cycling": {
        "cycling",
        "biking",
        "bicycle",
        "bike",
        "ebike",
        "e_bike",
        "mountain_biking",
        "road_biking",
    },
    "active": {
        "cycling",
        "biking",
        "bicycle",
        "bike",
        "ebike",
        "e_bike",
        "mountain_biking",
        "road_biking",
        "walking",
        "walk",
        "running",
        "run",
        "hiking",
        "hike",
        "foot",
    },
    "driving": {
        "driving",
        "car",
        "automotive",
        "motorcycle",
        "motorcycling",
    },
    "transit": {
        "bus",
        "train",
        "subway",
        "tram",
        "ferry",
        "transit",
        "rail",
    },
    "flying": {
        "flying",
        "flight",
        "airplane",
        "plane",
    },
}

# (min_lon, min_lat, max_lon, max_lat)
REGION_BBOXES: dict[str, tuple[float, float, float, float]] = {
    "front-range": (-105.70, 39.40, -104.70, 40.35),
    "front_range": (-105.70, 39.40, -104.70, 40.35),
    "boulder": (-105.35, 39.95, -105.17, 40.10),
    "broomfield": (-105.17, 39.88, -104.97, 40.03),
}


def _http_json(
    method: str,
    url: str,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 60,
) -> tuple[int, Any, dict[str, str]]:
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, (json.loads(raw) if raw else {}), resp_headers
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {body}") from exc


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def parse_timestamp(value: Any) -> datetime.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    normalized = text.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def format_iso_utc(dt: datetime.datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_mode(value: Any) -> str:
    if value is None:
        return "unknown"
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", str(value).strip().lower()).strip("_")
    return cleaned or "unknown"


def expand_mode_filter(modes_arg: str | None) -> set[str] | None:
    """Return allowed normalized mode names, or None when importing all modes."""
    raw = str(modes_arg or "all").strip().lower()
    if not raw or raw == "all" or raw == "*":
        return None
    allowed: set[str] = set()
    for part in raw.split(","):
        token = normalize_mode(part)
        if token == "all":
            return None
        if token in MODE_PRESETS:
            allowed.update(MODE_PRESETS[token])
        else:
            allowed.add(token)
    return allowed


def resolve_bbox(region_arg: str | None, bbox_arg: str | None) -> tuple[float, float, float, float] | None:
    if bbox_arg and str(bbox_arg).strip():
        parts = [float(p.strip()) for p in str(bbox_arg).split(",")]
        if len(parts) != 4:
            raise ValueError("--bbox must have 4 comma-separated floats: min_lon,min_lat,max_lon,max_lat")
        min_lon, min_lat, max_lon, max_lat = parts
        if min_lon > max_lon or min_lat > max_lat:
            raise ValueError("--bbox min values must be <= max values")
        return (min_lon, min_lat, max_lon, max_lat)

    region = str(region_arg or "all").strip().lower()
    if not region or region == "all":
        return None
    if region not in REGION_BBOXES:
        valid = ", ".join(sorted({"all", "front-range", "boulder", "broomfield"}))
        raise ValueError(f"Unknown --region '{region}'. Expected one of: {valid}")
    return REGION_BBOXES[region]


def _iter_coords(geometry: dict[str, Any] | None) -> list[tuple[float, float]]:
    if not isinstance(geometry, dict):
        return []
    gtype = geometry.get("type")
    if gtype == "Feature":
        return _iter_coords(geometry.get("geometry"))
    if gtype == "LineString":
        return [(float(c[0]), float(c[1])) for c in (geometry.get("coordinates") or []) if isinstance(c, (list, tuple)) and len(c) >= 2]
    if gtype == "MultiLineString":
        out: list[tuple[float, float]] = []
        for seg in geometry.get("coordinates") or []:
            for c in seg or []:
                if isinstance(c, (list, tuple)) and len(c) >= 2:
                    out.append((float(c[0]), float(c[1])))
        return out
    return []


def route_matches_bbox(route: dict[str, Any], bbox: tuple[float, float, float, float] | None) -> bool:
    if bbox is None:
        return True
    min_lon, min_lat, max_lon, max_lat = bbox
    coords = _iter_coords(route.get("route_geojson"))
    if not coords:
        slat, slon = route.get("start_lat"), route.get("start_lon")
        if slat is not None and slon is not None:
            coords = [(float(slon), float(slat))]
    return any(min_lon <= lon <= max_lon and min_lat <= lat <= max_lat for lon, lat in coords)


def downsample_ticks(ticks: list[dict[str, Any]], max_ticks: int) -> list[dict[str, Any]]:
    if max_ticks <= 0:
        return []
    if len(ticks) <= max_ticks:
        return ticks
    if max_ticks == 1:
        return [ticks[0]]
    step = (len(ticks) - 1) / float(max_ticks - 1)
    sampled = [ticks[int(round(i * step))] for i in range(max_ticks - 1)]
    sampled.append(ticks[-1])
    return sampled


def _format_route_title(mode: str, started_dt: datetime.datetime | None, explicit_name: str | None = None, emoji: str | None = None) -> str:
    if explicit_name and explicit_name.strip():
        return explicit_name.strip()[:200]
    date_part = started_dt.strftime("%Y-%m-%d") if started_dt else ""
    if mode and mode != "unknown":
        mode_title = mode.replace("_", " ").title()
        prefix = f"{emoji} " if emoji else ""
        return f"{prefix}Dawarich {mode_title} ({date_part})" if date_part else f"{prefix}Dawarich {mode_title}"
    return f"Dawarich Track ({date_part})" if date_part else "Dawarich Track"


def fetch_dawarich_tracks(
    dawarich_url: str,
    api_key: str,
    since: str | None = None,
    until: str | None = None,
    mask_privacy_zones: bool = False,
    per_page: int = 100,
    max_pages: int = 500,
    http_json_fn=_http_json,
) -> list[dict[str, Any]]:
    base = dawarich_url.rstrip("/")
    routes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for page in range(1, max_pages + 1):
        params: dict[str, Any] = {
            "api_key": api_key,
            "page": page,
            "per_page": per_page,
        }
        if since:
            params["start_at"] = since
        if until:
            params["end_at"] = until
        if mask_privacy_zones:
            params["mask_privacy_zones"] = "true"
        qs = urllib.parse.urlencode(params)
        _, payload, _ = http_json_fn("GET", f"{base}/api/v1/tracks?{qs}", token=api_key)
        features = payload.get("features") if isinstance(payload, dict) else []
        if not isinstance(features, list) or not features:
            break

        new_on_page = 0
        for feature in features:
            if not isinstance(feature, dict):
                continue
            props = feature.get("properties") or {}
            geom = feature.get("geometry") or {}
            coords = _iter_coords(geom)
            if not coords:
                continue
            track_id = props.get("id")
            if track_id is None:
                continue
            ext_id = f"track:{track_id}"
            if ext_id in seen_ids:
                continue
            seen_ids.add(ext_id)
            new_on_page += 1

            started_dt = parse_timestamp(props.get("start_at"))
            ended_dt = parse_timestamp(props.get("end_at")) or started_dt
            if not started_dt:
                continue
            mode = normalize_mode(props.get("dominant_mode"))
            emoji = str(props.get("dominant_mode_emoji") or "").strip() or None

            distance_m = props.get("distance")
            if distance_m is None:
                distance_m = sum(
                    haversine_meters(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0])
                    for i in range(1, len(coords))
                )
            else:
                distance_m = max(0.0, float(distance_m))

            duration_s = props.get("duration")
            if duration_s is None and ended_dt:
                duration_s = max(0.0, (ended_dt - started_dt).total_seconds())
            else:
                duration_s = max(0.0, float(duration_s or 0.0))

            avg_speed_kmh = props.get("avg_speed")
            if avg_speed_kmh is not None:
                avg_speed_mps = max(0.0, float(avg_speed_kmh) / 3.6)
            elif duration_s > 0:
                avg_speed_mps = distance_m / duration_s
            else:
                avg_speed_mps = 0.0

            routes.append({
                "external_source": "dawarich",
                "external_id": ext_id,
                "_dawarich_track_id": track_id,
                "transport_mode": mode,
                "display_name": _format_route_title(mode, started_dt, emoji=emoji),
                "notes": f"Imported from Dawarich track #{track_id}" + (f" ({mode})" if mode != "unknown" else ""),
                "start_lat": coords[0][1],
                "start_lon": coords[0][0],
                "end_lat": coords[-1][1],
                "end_lon": coords[-1][0],
                "started_at": format_iso_utc(started_dt),
                "ended_at": format_iso_utc(ended_dt),
                "total_length_meters": round(distance_m, 2),
                "actual_distance_meters": round(distance_m, 2),
                "total_estimated_time_seconds": round(duration_s, 2),
                "actual_duration_seconds": round(duration_s, 2),
                "average_speed": round(avg_speed_mps, 4),
                "route_geojson": {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[lon, lat] for lon, lat in coords],
                    },
                    "properties": {},
                },
                "device_type": "import:dawarich",
                "external_metadata": {
                    "dawarich_kind": "track",
                    "dawarich_track_id": track_id,
                    "dominant_mode": props.get("dominant_mode"),
                    "dominant_mode_emoji": emoji,
                    "color": props.get("color"),
                },
            })

        if len(features) < per_page or new_on_page == 0:
            break

    return routes


def fetch_dawarich_track_points(
    dawarich_url: str,
    api_key: str,
    track_id: Any,
    mask_privacy_zones: bool = False,
    max_ticks: int = 250,
    per_page: int = 1000,
    max_pages: int = 50,
    http_json_fn=_http_json,
) -> list[dict[str, Any]]:
    if max_ticks <= 0:
        return []
    base = dawarich_url.rstrip("/")
    ticks: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        params: dict[str, Any] = {
            "api_key": api_key,
            "page": page,
            "per_page": per_page,
        }
        if mask_privacy_zones:
            params["mask_privacy_zones"] = "true"
        qs = urllib.parse.urlencode(params)
        _, items, _ = http_json_fn("GET", f"{base}/api/v1/tracks/{track_id}/points?{qs}", token=api_key)
        if not isinstance(items, list) or not items:
            break
        for pt in items:
            if not isinstance(pt, dict):
                continue
            lat = pt.get("latitude")
            lon = pt.get("longitude")
            dt = parse_timestamp(pt.get("timestamp"))
            if lat is None or lon is None or not dt:
                continue
            try:
                lat_f = float(lat)
                lon_f = float(lon)
            except (TypeError, ValueError):
                continue
            tick: dict[str, Any] = {
                "lat": round(lat_f, 6),
                "lon": round(lon_f, 6),
                "timestamp": format_iso_utc(dt),
            }
            vel = pt.get("velocity")
            if vel is not None:
                try:
                    tick["speed"] = round(max(0.0, float(vel) / 3.6), 4)
                except (TypeError, ValueError):
                    pass
            ticks.append(tick)
        if len(items) < per_page:
            break
    return downsample_ticks(ticks, max_ticks)


def fetch_dawarich_points(
    dawarich_url: str,
    api_key: str,
    since: str | None = None,
    until: str | None = None,
    mask_privacy_zones: bool = False,
    per_page: int = 1000,
    max_pages: int = 500,
    http_json_fn=_http_json,
) -> list[dict[str, Any]]:
    base = dawarich_url.rstrip("/")
    points: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        params: dict[str, Any] = {
            "api_key": api_key,
            "page": page,
            "per_page": per_page,
            "order": "asc",
        }
        if since:
            params["start_at"] = since
        if until:
            params["end_at"] = until
        if mask_privacy_zones:
            params["mask_privacy_zones"] = "true"
        qs = urllib.parse.urlencode(params)
        _, items, headers = http_json_fn("GET", f"{base}/api/v1/points?{qs}", token=api_key)
        if not isinstance(items, list) or not items:
            break
        points.extend(items)
        total_pages_raw = headers.get("x-total-pages")
        if total_pages_raw:
            try:
                if page >= int(total_pages_raw):
                    break
            except ValueError:
                pass
        if len(items) < per_page:
            break
    return points


def cluster_points_into_routes(
    raw_points: list[dict[str, Any]],
    covered_windows: list[tuple[datetime.datetime, datetime.datetime]] | None = None,
    gap_minutes: int = 30,
    max_ticks: int = 250,
    include_ticks: bool = True,
) -> list[dict[str, Any]]:
    """Group raw Dawarich points (outside covered track windows) into discrete routes."""
    windows = covered_windows or []
    normalized: list[tuple[datetime.datetime, dict[str, Any]]] = []
    for pt in raw_points:
        if not isinstance(pt, dict):
            continue
        lat = pt.get("latitude") if pt.get("latitude") is not None else pt.get("lat")
        lon = pt.get("longitude") if pt.get("longitude") is not None else pt.get("lon")
        dt = parse_timestamp(pt.get("timestamp"))
        if lat is None or lon is None or not dt:
            continue
        try:
            lat_f = float(lat)
            lon_f = float(lon)
        except (TypeError, ValueError):
            continue
        if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
            continue
        if any(w_start <= dt <= w_end for w_start, w_end in windows):
            continue
        tick: dict[str, Any] = {
            "lat": round(lat_f, 6),
            "lon": round(lon_f, 6),
            "timestamp": format_iso_utc(dt),
        }
        if pt.get("velocity") is not None:
            try:
                tick["speed"] = round(max(0.0, float(pt["velocity"]) / 3.6), 4)
            except (TypeError, ValueError):
                pass
        if pt.get("altitude") is not None:
            try:
                tick["altitude"] = float(pt["altitude"])
            except (TypeError, ValueError):
                pass
        if pt.get("horizontal_accuracy") is not None or pt.get("accuracy") is not None:
            try:
                tick["accuracy"] = float(
                    pt.get("horizontal_accuracy") if pt.get("horizontal_accuracy") is not None else pt.get("accuracy")
                )
            except (TypeError, ValueError):
                pass
        if pt.get("battery") is not None:
            try:
                tick["battery_level"] = float(pt["battery"])
            except (TypeError, ValueError):
                pass
        normalized.append((dt, tick))

    normalized.sort(key=lambda item: item[0])
    if len(normalized) < 2:
        return []

    gap_seconds = max(60, int(gap_minutes) * 60)
    clusters: list[list[tuple[datetime.datetime, dict[str, Any]]]] = [[normalized[0]]]
    for item in normalized[1:]:
        prev_dt = clusters[-1][-1][0]
        if (item[0] - prev_dt).total_seconds() > gap_seconds:
            clusters.append([item])
        else:
            clusters[-1].append(item)

    routes: list[dict[str, Any]] = []
    for cluster in clusters:
        if len(cluster) < 2:
            continue
        started_dt = cluster[0][0]
        ended_dt = cluster[-1][0]
        ticks = [item[1] for item in cluster]
        coords = [[t["lon"], t["lat"]] for t in ticks]
        distance_m = sum(
            haversine_meters(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0])
            for i in range(1, len(coords))
        )
        duration_s = max(0.0, (ended_dt - started_dt).total_seconds())
        avg_speed_mps = (distance_m / duration_s) if duration_s > 0 else 0.0
        ext_id = f"points:{started_dt.strftime('%Y%m%dT%H%M%SZ')}-{ended_dt.strftime('%Y%m%dT%H%M%SZ')}-{len(cluster)}"
        routes.append({
            "external_source": "dawarich",
            "external_id": ext_id,
            "transport_mode": "unknown",
            "display_name": _format_route_title("unknown", started_dt),
            "notes": f"Imported from Dawarich raw points ({len(cluster)} points)",
            "start_lat": coords[0][1],
            "start_lon": coords[0][0],
            "end_lat": coords[-1][1],
            "end_lon": coords[-1][0],
            "started_at": format_iso_utc(started_dt),
            "ended_at": format_iso_utc(ended_dt),
            "total_length_meters": round(distance_m, 2),
            "actual_distance_meters": round(distance_m, 2),
            "total_estimated_time_seconds": round(duration_s, 2),
            "actual_duration_seconds": round(duration_s, 2),
            "average_speed": round(avg_speed_mps, 4),
            "route_geojson": {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {},
            },
            "ticks": downsample_ticks(ticks, max_ticks) if include_ticks else [],
            "device_type": "import:dawarich",
            "external_metadata": {
                "dawarich_kind": "points_cluster",
                "raw_point_count": len(cluster),
            },
        })
    return routes


def load_routes_from_file(
    path: str | Path,
    gap_minutes: int = 30,
    max_ticks: int = 250,
    include_ticks: bool = True,
) -> list[dict[str, Any]]:
    file_path = Path(path)
    raw_text = file_path.read_text(encoding="utf-8")
    suffix = file_path.suffix.lower()

    if suffix == ".gpx" or raw_text.lstrip().startswith("<"):
        return _parse_gpx_routes(raw_text, file_path.stem, max_ticks=max_ticks, include_ticks=include_ticks)
    return _parse_geojson_routes(json.loads(raw_text), file_path.stem, gap_minutes=gap_minutes, max_ticks=max_ticks, include_ticks=include_ticks)


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_gpx_routes(
    xml_text: str,
    file_stem: str,
    max_ticks: int = 250,
    include_ticks: bool = True,
) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    routes: list[dict[str, Any]] = []
    trk_idx = 0
    for elem in root.iter():
        if _strip_ns(elem.tag) != "trk":
            continue
        trk_idx += 1
        name = None
        mode = "unknown"
        ticks: list[dict[str, Any]] = []
        coords: list[list[float]] = []
        for child in elem:
            ctag = _strip_ns(child.tag)
            if ctag == "name" and child.text:
                name = child.text.strip()
            elif ctag == "type" and child.text:
                mode = normalize_mode(child.text)
            elif ctag == "trkseg":
                for pt in child:
                    if _strip_ns(pt.tag) != "trkpt":
                        continue
                    try:
                        lat = float(pt.attrib["lat"])
                        lon = float(pt.attrib["lon"])
                    except (KeyError, ValueError):
                        continue
                    coords.append([round(lon, 6), round(lat, 6)])
                    ts = None
                    ele = None
                    for sub in pt:
                        stag = _strip_ns(sub.tag)
                        if stag == "time" and sub.text:
                            ts = parse_timestamp(sub.text)
                        elif stag == "ele" and sub.text:
                            try:
                                ele = float(sub.text)
                            except ValueError:
                                pass
                    if ts:
                        tick: dict[str, Any] = {
                            "lat": round(lat, 6),
                            "lon": round(lon, 6),
                            "timestamp": format_iso_utc(ts),
                        }
                        if ele is not None:
                            tick["altitude"] = ele
                        ticks.append(tick)

        if not coords:
            continue
        started_dt = parse_timestamp(ticks[0]["timestamp"]) if ticks else datetime.datetime.now(datetime.timezone.utc)
        ended_dt = parse_timestamp(ticks[-1]["timestamp"]) if ticks else started_dt
        distance_m = sum(
            haversine_meters(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0])
            for i in range(1, len(coords))
        )
        duration_s = max(0.0, (ended_dt - started_dt).total_seconds()) if (started_dt and ended_dt) else 0.0
        avg_speed_mps = (distance_m / duration_s) if duration_s > 0 else 0.0
        ext_id = f"gpx:{file_stem}:{trk_idx}:{started_dt.strftime('%Y%m%dT%H%M%SZ')}"
        routes.append({
            "external_source": "dawarich",
            "external_id": ext_id,
            "transport_mode": mode,
            "display_name": _format_route_title(mode, started_dt, explicit_name=name),
            "notes": f"Imported from GPX file {file_stem}.gpx",
            "start_lat": coords[0][1],
            "start_lon": coords[0][0],
            "end_lat": coords[-1][1],
            "end_lon": coords[-1][0],
            "started_at": format_iso_utc(started_dt),
            "ended_at": format_iso_utc(ended_dt),
            "total_length_meters": round(distance_m, 2),
            "actual_distance_meters": round(distance_m, 2),
            "total_estimated_time_seconds": round(duration_s, 2),
            "actual_duration_seconds": round(duration_s, 2),
            "average_speed": round(avg_speed_mps, 4),
            "route_geojson": {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {},
            },
            "ticks": downsample_ticks(ticks, max_ticks) if include_ticks else [],
            "device_type": "import:dawarich",
            "external_metadata": {"dawarich_kind": "gpx_file", "filename": f"{file_stem}.gpx"},
        })
    return routes


def _parse_geojson_routes(
    payload: Any,
    file_stem: str,
    gap_minutes: int = 30,
    max_ticks: int = 250,
    include_ticks: bool = True,
) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        # Dawarich raw JSON points export
        return cluster_points_into_routes(
            payload,
            gap_minutes=gap_minutes,
            max_ticks=max_ticks,
            include_ticks=include_ticks,
        )
    if not isinstance(payload, dict):
        return []
    features = payload.get("features") if payload.get("type") == "FeatureCollection" else [payload]
    routes: list[dict[str, Any]] = []
    point_features: list[dict[str, Any]] = []

    for idx, feat in enumerate(features or [], start=1):
        if not isinstance(feat, dict):
            continue
        geom = feat.get("geometry") or {}
        props = feat.get("properties") or {}
        gtype = geom.get("type")
        if gtype == "Point":
            c = geom.get("coordinates") or []
            if len(c) >= 2:
                point_features.append({**props, "longitude": c[0], "latitude": c[1]})
            continue
        coords = _iter_coords(geom)
        if not coords:
            continue
        started_dt = parse_timestamp(props.get("start_at") or props.get("started_at") or props.get("timestamp"))
        ended_dt = parse_timestamp(props.get("end_at") or props.get("ended_at")) or started_dt
        if not started_dt:
            started_dt = datetime.datetime.now(datetime.timezone.utc)
            ended_dt = started_dt
        mode = normalize_mode(props.get("dominant_mode") or props.get("transport_mode") or props.get("mode"))
        distance_m = float(props.get("distance")) if props.get("distance") is not None else sum(
            haversine_meters(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0])
            for i in range(1, len(coords))
        )
        duration_s = float(props.get("duration")) if props.get("duration") is not None else max(
            0.0, (ended_dt - started_dt).total_seconds()
        )
        avg_speed_mps = (
            float(props["avg_speed"]) / 3.6
            if props.get("avg_speed") is not None
            else (distance_m / duration_s if duration_s > 0 else 0.0)
        )
        ext_id = f"track:{props['id']}" if props.get("id") is not None else f"geojson:{file_stem}:{idx}:{started_dt.strftime('%Y%m%dT%H%M%SZ')}"
        routes.append({
            "external_source": "dawarich",
            "external_id": ext_id,
            "transport_mode": mode,
            "display_name": _format_route_title(mode, started_dt, explicit_name=props.get("name")),
            "notes": f"Imported from GeoJSON file {file_stem}",
            "start_lat": coords[0][1],
            "start_lon": coords[0][0],
            "end_lat": coords[-1][1],
            "end_lon": coords[-1][0],
            "started_at": format_iso_utc(started_dt),
            "ended_at": format_iso_utc(ended_dt),
            "total_length_meters": round(distance_m, 2),
            "actual_distance_meters": round(distance_m, 2),
            "total_estimated_time_seconds": round(duration_s, 2),
            "actual_duration_seconds": round(duration_s, 2),
            "average_speed": round(avg_speed_mps, 4),
            "route_geojson": {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[lon, lat] for lon, lat in coords]},
                "properties": {},
            },
            "device_type": "import:dawarich",
            "external_metadata": {"dawarich_kind": "geojson_file", "filename": file_stem},
        })

    if point_features:
        routes.extend(
            cluster_points_into_routes(
                point_features,
                gap_minutes=gap_minutes,
                max_ticks=max_ticks,
                include_ticks=include_ticks,
            )
        )
    return routes


def filter_routes(
    routes: list[dict[str, Any]],
    modes: str = "all",
    region: str = "all",
    bbox: str | None = None,
    since: str | None = None,
    until: str | None = None,
    min_distance_meters: float = 0.0,
) -> list[dict[str, Any]]:
    allowed_modes = expand_mode_filter(modes)
    resolved_bbox = resolve_bbox(region, bbox)
    since_dt = parse_timestamp(since) if since else None
    until_dt = parse_timestamp(until) if until else None
    min_dist = max(0.0, float(min_distance_meters or 0.0))

    kept: list[dict[str, Any]] = []
    for route in routes:
        mode = normalize_mode(route.get("transport_mode"))
        if allowed_modes is not None and mode not in allowed_modes:
            continue
        if not route_matches_bbox(route, resolved_bbox):
            continue
        started_dt = parse_timestamp(route.get("started_at"))
        if since_dt and started_dt and started_dt < since_dt:
            continue
        if until_dt and started_dt and started_dt > until_dt:
            continue
        dist = float(route.get("actual_distance_meters") or route.get("total_length_meters") or 0.0)
        if dist < min_dist:
            continue
        kept.append(route)
    kept.sort(key=lambda r: (r.get("started_at") or "", r.get("external_id") or ""))
    return kept


def run_import(
    *,
    dawarich_url: str = DEFAULT_DAWARICH_URL,
    dawarich_key: str | None = None,
    bike_map_url: str = DEFAULT_BIKE_MAP_URL,
    bike_map_token: str | None = None,
    file_path: str | None = None,
    source: str = "all",
    modes: str = "all",
    region: str = "all",
    bbox: str | None = None,
    since: str | None = None,
    until: str | None = None,
    min_distance_meters: float = 0.0,
    include_ticks: bool = True,
    max_ticks_per_route: int = 250,
    point_gap_minutes: int = 30,
    mask_privacy_zones: bool = False,
    batch_size: int = 25,
    max_imports: int = 0,
    force: bool = False,
    dry_run: bool = False,
    http_json_fn=_http_json,
) -> dict[str, Any]:
    source_norm = str(source or "all").strip().lower()
    if source_norm not in {"all", "tracks", "points"}:
        raise ValueError("source must be one of: all, tracks, points")

    if file_path:
        raw_routes = load_routes_from_file(
            file_path,
            gap_minutes=point_gap_minutes,
            max_ticks=max_ticks_per_route,
            include_ticks=include_ticks,
        )
    else:
        if not dawarich_key:
            raise ValueError("Dawarich API key is required (pass --dawarich-key or set DAWARICH_API_KEY)")
        raw_routes = []
        covered_windows: list[tuple[datetime.datetime, datetime.datetime]] = []
        if source_norm in {"all", "tracks"}:
            track_routes = fetch_dawarich_tracks(
                dawarich_url,
                dawarich_key,
                since=since,
                until=until,
                mask_privacy_zones=mask_privacy_zones,
                http_json_fn=http_json_fn,
            )
            raw_routes.extend(track_routes)
            for tr in track_routes:
                s_dt = parse_timestamp(tr.get("started_at"))
                e_dt = parse_timestamp(tr.get("ended_at")) or s_dt
                if s_dt and e_dt:
                    covered_windows.append((s_dt, e_dt))

        if source_norm in {"all", "points"}:
            raw_points = fetch_dawarich_points(
                dawarich_url,
                dawarich_key,
                since=since,
                until=until,
                mask_privacy_zones=mask_privacy_zones,
                http_json_fn=http_json_fn,
            )
            point_routes = cluster_points_into_routes(
                raw_points,
                covered_windows=covered_windows if source_norm == "all" else [],
                gap_minutes=point_gap_minutes,
                max_ticks=max_ticks_per_route,
                include_ticks=include_ticks,
            )
            raw_routes.extend(point_routes)

    matched = filter_routes(
        raw_routes,
        modes=modes,
        region=region,
        bbox=bbox,
        since=since,
        until=until,
        min_distance_meters=min_distance_meters,
    )

    existing_ids: set[str] = set()
    bike_base = bike_map_url.rstrip("/")
    if bike_map_token:
        _, status_payload, _ = http_json_fn(
            "GET",
            f"{bike_base}/api/navigation/import/status?source=dawarich",
            token=bike_map_token,
        )
        existing_ids = set(status_payload.get("external_ids") or [])
    elif not dry_run:
        raise ValueError("Colorado Bike Map token is required (pass --bike-token or set BIKE_MAP_TOKEN)")

    pending = [r for r in matched if force or r["external_id"] not in existing_ids]
    already_imported = len(matched) - len(pending)
    if max_imports and max_imports > 0:
        pending = pending[:max_imports]

    mode_counts = Counter(normalize_mode(r.get("transport_mode")) for r in matched)
    pending_mode_counts = Counter(normalize_mode(r.get("transport_mode")) for r in pending)

    if dry_run:
        return {
            "dry_run": True,
            "source": source_norm,
            "modes_filter": modes,
            "region_filter": bbox or region,
            "total_fetched": len(raw_routes),
            "matched_filters": len(matched),
            "already_imported": already_imported,
            "pending_count": len(pending),
            "matched_by_mode": dict(mode_counts),
            "pending_by_mode": dict(pending_mode_counts),
            "sample_pending": [
                {
                    "external_id": r["external_id"],
                    "started_at": r["started_at"],
                    "transport_mode": r.get("transport_mode"),
                    "distance_meters": r.get("actual_distance_meters"),
                    "display_name": r.get("display_name"),
                }
                for r in pending[:10]
            ],
        }

    imported = 0
    updated = 0
    skipped = already_imported
    failed = 0
    failures: list[dict[str, Any]] = []

    bounded_batch = max(1, min(100, int(batch_size or 25)))
    for i in range(0, len(pending), bounded_batch):
        batch = pending[i : i + bounded_batch]
        outbound: list[dict[str, Any]] = []
        for route in batch:
            entry = {k: v for k, v in route.items() if not k.startswith("_")}
            if (
                include_ticks
                and not file_path
                and dawarich_key
                and route.get("_dawarich_track_id") is not None
                and not entry.get("ticks")
            ):
                try:
                    entry["ticks"] = fetch_dawarich_track_points(
                        dawarich_url,
                        dawarich_key,
                        route["_dawarich_track_id"],
                        mask_privacy_zones=mask_privacy_zones,
                        max_ticks=max_ticks_per_route,
                        http_json_fn=http_json_fn,
                    )
                except Exception as exc:
                    entry["ticks"] = []
                    entry["notes"] = (entry.get("notes") or "") + f" (tick fetch skipped: {exc})"
            outbound.append(entry)

        _, resp_payload, _ = http_json_fn(
            "POST",
            f"{bike_base}/api/navigation/import",
            token=bike_map_token,
            payload={
                "source": "dawarich",
                "overwrite": bool(force),
                "max_ticks_per_route": max_ticks_per_route,
                "routes": outbound,
            },
            timeout=120,
        )
        imported += int(resp_payload.get("imported") or 0)
        updated += int(resp_payload.get("updated") or 0)
        skipped += int(resp_payload.get("skipped") or 0)
        failed += int(resp_payload.get("failed") or 0)
        for item in resp_payload.get("results") or []:
            if item.get("status") == "failed":
                failures.append(item)

    return {
        "dry_run": False,
        "source": source_norm,
        "modes_filter": modes,
        "region_filter": bbox or region,
        "total_fetched": len(raw_routes),
        "matched_filters": len(matched),
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "failed": failed,
        "matched_by_mode": dict(mode_counts),
        "failures": failures,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import Dawarich location history and tracks into Colorado Bike Map.",
    )
    parser.add_argument("--dawarich-url", default=os.environ.get("DAWARICH_URL", DEFAULT_DAWARICH_URL))
    parser.add_argument("--dawarich-key", default=os.environ.get("DAWARICH_API_KEY"))
    parser.add_argument("--bike-url", default=os.environ.get("BIKE_MAP_URL", DEFAULT_BIKE_MAP_URL))
    parser.add_argument("--bike-token", default=os.environ.get("BIKE_MAP_TOKEN"))
    parser.add_argument("--file", dest="file_path", help="Import from a local Dawarich GPX or GeoJSON export file instead of the API")
    parser.add_argument(
        "--source",
        choices=("all", "tracks", "points"),
        default="all",
        help="What Dawarich data to pull: tracks, raw points, or all (tracks + untracked point sessions). Default: all.",
    )
    parser.add_argument(
        "--modes",
        default="all",
        help="Transport modes to import: 'all' (default), presets ('cycling', 'active', 'driving', 'transit', 'flying'), or comma-separated modes.",
    )
    parser.add_argument(
        "--region",
        default="all",
        help="Geographic filter: 'all' (default), 'front-range', 'boulder', or 'broomfield'.",
    )
    parser.add_argument("--bbox", help="Custom bounding box filter: min_lon,min_lat,max_lon,max_lat (overrides --region)")
    parser.add_argument("--since", help="Only import tracks starting on/after this ISO-8601 date/time")
    parser.add_argument("--until", help="Only import tracks starting on/before this ISO-8601 date/time")
    parser.add_argument("--min-distance-meters", type=float, default=0.0, help="Skip tracks shorter than this distance in meters (default: 0)")
    parser.add_argument("--include-ticks", dest="include_ticks", action="store_true", default=True, help="Fetch and attach downsampled GPS ticks (default: on)")
    parser.add_argument("--no-ticks", dest="include_ticks", action="store_false", help="Skip fetching per-track GPS ticks (faster bulk import)")
    parser.add_argument("--max-ticks-per-route", type=int, default=250, help="Maximum GPS ticks stored per imported route (default: 250)")
    parser.add_argument("--point-gap-minutes", type=int, default=30, help="Idle gap (minutes) used to split raw points into sessions (default: 30)")
    parser.add_argument("--mask-privacy-zones", action="store_true", default=False, help="Ask Dawarich to mask privacy zones")
    parser.add_argument("--batch-size", type=int, default=25, help="Routes per POST /api/navigation/import batch (default: 25, max: 100)")
    parser.add_argument("--max-imports", type=int, default=0, help="Max pending routes to import in this run (0 = unlimited)")
    parser.add_argument("--force", action="store_true", default=False, help="Overwrite already-imported routes instead of skipping them")
    parser.add_argument("--dry-run", action="store_true", default=False, help="Preview what would be imported without writing anything")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        summary = run_import(
            dawarich_url=args.dawarich_url,
            dawarich_key=args.dawarich_key,
            bike_map_url=args.bike_url,
            bike_map_token=args.bike_token,
            file_path=args.file_path,
            source=args.source,
            modes=args.modes,
            region=args.region,
            bbox=args.bbox,
            since=args.since,
            until=args.until,
            min_distance_meters=args.min_distance_meters,
            include_ticks=args.include_ticks,
            max_ticks_per_route=args.max_ticks_per_route,
            point_gap_minutes=args.point_gap_minutes,
            mask_privacy_zones=args.mask_privacy_zones,
            batch_size=args.batch_size,
            max_imports=args.max_imports,
            force=args.force,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, indent=2))
    return 1 if summary.get("failed", 0) > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
