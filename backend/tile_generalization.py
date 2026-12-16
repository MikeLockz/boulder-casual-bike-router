"""Multi-scale zoom-adaptive corridor generalization for bike-routes vector tiles.

At overview and mid zooms (z8-z14), arterials with parallel bike infrastructure
(e.g. a centerline on-street bike lane flanked by detached sidepaths 20-30 m on
each side, dual opposite-side paths 30-50 m apart, or curb-to-curb dual bike
lanes 5-10 m apart) collapse into unreadable double/triple tracks because their
ground separation is smaller than the rendered line widths.

Instead of deleting any geometry, this module assigns zoom-tiered `tippecanoe`
`minzoom` thresholds to redundant parallel sub-segments and orphaned corridor-
interior crosswalk stubs:

- z8-z11 (regional): parallel duplicates within ~85 m defer to z12+
- z12-z13 (city/corridor): parallel duplicates within ~52 m defer to z14+
- z14 (neighborhood): close parallel duplicates within ~28 m defer to z15+
- Orphaned short stubs/crosswalks (<= 48 m) completely inside a surviving
  corridor envelope (<= 36 m) with a dangling endpoint defer to z15+
- z15+ (street level): 100% of original geometry renders with full detail.

Collinear end-to-end segments along the same street/trail are never suppressed
because lateral adjacency requires BOTH tangent alignment and `|along| <= max_along_m`.
"""

import math
from collections import Counter, defaultdict

DEFAULT_TIER_MIN_ZOOM = {
    1: 8,
    2: 10,
    3: 12,
    4: 13,
    5: 15,
}

# Within the same bike_tier, prefer prominent / continuous road-centerline spines
# over fragmented curb-offset sidepaths and lower-hierarchy facilities.
_FACILITY_PROMINENCE_RANK = {
    ("featured", ""): 0,
    ("protected", ""): 1,
    ("paths", "paved"): 2,
    ("lanes", ""): 3,
    ("paths", "sidepath"): 4,
    ("paths", "soft"): 5,
    ("designated", ""): 6,
    ("connectors", "crosswalk"): 7,
}


def polyline_length_m(coords):
    """Approximate polyline length in meters using local equirectangular projection."""
    total = 0.0
    for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
        cos_lat = math.cos(math.radians((float(y1) + float(y2)) * 0.5))
        total += math.hypot(
            (float(x2) - float(x1)) * 111320.0 * cos_lat,
            (float(y2) - float(y1)) * 110540.0,
        )
    return total


class _OrientedSpatialGrid:
    """Uniform lat/lon grid storing polyline samples with unit tangent vectors."""

    def __init__(self, cell_deg=0.0006):
        self.cell_deg = float(cell_deg)
        self.inv_cell = 1.0 / self.cell_deg
        self.cells = {}

    def add_line(self, coords, step_m=10.0, tag=""):
        if not coords or len(coords) < 2:
            return
        cos_lat = math.cos(math.radians(float(coords[0][1])))
        sx = 111320.0 * cos_lat
        inv = self.inv_cell
        cells = self.cells
        for a, b in zip(coords, coords[1:]):
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            dx = (bx - ax) * sx
            dy = (by - ay) * 110540.0
            dist = math.hypot(dx, dy)
            tx, ty = (dx / dist, dy / dist) if dist > 1e-6 else (0.0, 0.0)
            steps = max(1, int(math.ceil(dist / step_m)))
            for k in range(steps + 1):
                t = k / steps
                x = ax + (bx - ax) * t
                y = ay + (by - ay) * t
                key = (int(math.floor(x * inv)), int(math.floor(y * inv)))
                item = (x, y, tx, ty, tag)
                bucket = cells.get(key)
                if bucket is None:
                    cells[key] = [item]
                else:
                    bucket.append(item)

    def has_parallel_abreast(
        self,
        lon,
        lat,
        radius_m,
        cos_lat,
        tx,
        ty,
        min_alignment=0.84,
        max_along_m=10.0,
        require_tag=None,
    ):
        """Return True iff a grid sample lies directly abreast of (lon, lat) with a parallel tangent.

        Requiring `|along| <= max_along_m` along BOTH tangents prevents collinear end-to-end
        segments of the same street/trail from suppressing each other across shared endpoints.
        """
        if not self.cells or (tx == 0.0 and ty == 0.0):
            return False
        sx = 111320.0 * cos_lat
        search_r = math.hypot(radius_m, max_along_m)
        r_lat = search_r / 110540.0
        r_lon = search_r / sx if sx > 0 else r_lat
        inv = self.inv_cell
        cx0 = int(math.floor((lon - r_lon) * inv))
        cx1 = int(math.floor((lon + r_lon) * inv))
        cy0 = int(math.floor((lat - r_lat) * inv))
        cy1 = int(math.floor((lat + r_lat) * inv))
        cells = self.cells
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                pts = cells.get((cx, cy))
                if not pts:
                    continue
                for px, py, ptx, pty, ptag in pts:
                    if require_tag is not None and ptag != require_tag:
                        continue
                    if ptx == 0.0 and pty == 0.0:
                        continue
                    if abs(tx * ptx + ty * pty) < min_alignment:
                        continue
                    vx = (px - lon) * sx
                    vy = (py - lat) * 110540.0
                    if abs(vx * tx + vy * ty) > max_along_m:
                        continue
                    if abs(vx * ptx + vy * pty) > max_along_m:
                        continue
                    perp = abs(vx * (-ty) + vy * tx)
                    if perp <= radius_m:
                        return True
        return False

    def is_inside_corridor_envelope(self, lon, lat, radius_m, cos_lat, max_along_m=12.0):
        """Return True iff (lon, lat) lies abreast of an indexed corridor segment (any query angle)."""
        if not self.cells:
            return False
        sx = 111320.0 * cos_lat
        search_r = math.hypot(radius_m, max_along_m)
        r_lat = search_r / 110540.0
        r_lon = search_r / sx if sx > 0 else r_lat
        inv = self.inv_cell
        cx0 = int(math.floor((lon - r_lon) * inv))
        cx1 = int(math.floor((lon + r_lon) * inv))
        cy0 = int(math.floor((lat - r_lat) * inv))
        cy1 = int(math.floor((lat + r_lat) * inv))
        cells = self.cells
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                pts = cells.get((cx, cy))
                if not pts:
                    continue
                for px, py, ptx, pty, _ in pts:
                    if ptx == 0.0 and pty == 0.0:
                        continue
                    vx = (lon - px) * sx
                    vy = (lat - py) * 110540.0
                    if abs(vx * ptx + vy * pty) <= max_along_m:
                        perp = abs(vx * (-pty) + vy * ptx)
                        if perp <= radius_m:
                            return True
        return False


def _subdivide_line(coords, sample_step_m=10.0):
    cos_lat = math.cos(math.radians(float(coords[0][1])))
    sx = 111320.0 * cos_lat
    sub_pts = [[float(coords[0][0]), float(coords[0][1])]]
    seg_lens = []
    seg_dirs = []
    for a, b in zip(coords, coords[1:]):
        ax, ay = float(a[0]), float(a[1])
        bx, by = float(b[0]), float(b[1])
        dx = (bx - ax) * sx
        dy = (by - ay) * 110540.0
        dist = math.hypot(dx, dy)
        tx, ty = (dx / dist, dy / dist) if dist > 1e-6 else (0.0, 0.0)
        n = max(1, int(math.ceil(dist / sample_step_m)))
        step_len = dist / n
        for k in range(1, n + 1):
            t = k / n
            sub_pts.append([ax + (bx - ax) * t, ay + (by - ay) * t])
            seg_lens.append(step_len)
            seg_dirs.append((tx, ty))
    return sub_pts, seg_lens, seg_dirs, cos_lat


def _smooth_zoom_labels(
    labels,
    seg_lens,
    base_z,
    min_promote_m=28.0,
    min_defer_m=28.0,
    max_end_trim_m=12.0,
):
    """Smooth tiny flickers in per-segment minzoom arrays without discarding geometry."""
    n = len(labels)
    if n == 0:
        return labels
    out = list(labels)

    # Pass 1: Promote tiny deferred blips (< min_defer_m) surrounded by lower zoom
    i = 0
    while i < n:
        z = out[i]
        j = i + 1
        run_len = seg_lens[i]
        while j < n and out[j] == z:
            run_len += seg_lens[j]
            j += 1
        if z > base_z and run_len < min_defer_m:
            left_z = out[i - 1] if i > 0 else base_z
            right_z = out[j] if j < n else base_z
            if left_z < z and right_z < z:
                fill_z = max(left_z, right_z)
                for k in range(i, j):
                    out[k] = fill_z
        i = j

    # Pass 2: Absorb tiny low-zoom islands sandwiched between deferred runs (or tiny end nubs)
    i = 0
    while i < n:
        z = out[i]
        j = i + 1
        run_len = seg_lens[i]
        while j < n and out[j] == z:
            run_len += seg_lens[j]
            j += 1
        if run_len < min_promote_m:
            left_z = out[i - 1] if i > 0 else None
            right_z = out[j] if j < n else None
            if left_z is not None and right_z is not None and left_z > z and right_z > z:
                fill_z = min(left_z, right_z)
                for k in range(i, j):
                    out[k] = fill_z
            elif left_z is None and right_z is not None and right_z > z and run_len < max_end_trim_m:
                for k in range(i, j):
                    out[k] = right_z
            elif right_z is None and left_z is not None and left_z > z and run_len < max_end_trim_m:
                for k in range(i, j):
                    out[k] = left_z
        i = j

    return out


def apply_multiscale_corridor_generalization(
    geojson,
    layer_name="bike_routes",
    min_zoom=8,
    max_zoom=15,
    z11_radius_m=85.0,
    z13_radius_m=52.0,
    z14_radius_m=28.0,
    min_alignment=0.84,
    stub_max_len_m=48.0,
    stub_radius_m=36.0,
    return_stats=False,
):
    """Assign zoom-tiered `tippecanoe.minzoom` to redundant parallel bike corridors and stubs.

    Returns a new FeatureCollection preserving original draw order and 100% of street-level
    geometry (at `max_zoom`), with parallel corridor duplicates deferred to higher zooms.
    """
    features = geojson.get("features") or []
    floor_z = int(min_zoom)
    ceil_z = int(max_zoom)

    def clamp_z(z):
        return max(floor_z, min(ceil_z, int(z)))

    passthrough = []
    items = []
    for orig_idx, feat in enumerate(features):
        props = feat.get("properties") or {}
        geom = feat.get("geometry")
        if not geom or geom.get("type") != "LineString":
            passthrough.append((orig_idx, 0, feat))
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            passthrough.append((orig_idx, 0, feat))
            continue

        try:
            tier = int(props.get("bike_tier") or 4)
        except (TypeError, ValueError):
            tier = 4
        raw_base_z = (feat.get("tippecanoe") or {}).get("minzoom")
        if raw_base_z is None:
            raw_base_z = DEFAULT_TIER_MIN_ZOOM.get(tier, 13)
        base_z = clamp_z(raw_base_z)

        cat = str(props.get("route_category") or "")
        sub = str(props.get("path_subtype") or "")
        featured_slug = str(props.get("featured_route") or "")
        length_m = polyline_length_m(coords)
        fac_rank = _FACILITY_PROMINENCE_RANK.get((cat, sub), 6)
        has_name = 0 if str(props.get("label_name") or "").strip() else 1

        avg_lon = sum(float(p[0]) for p in coords) / len(coords)
        avg_lat = sum(float(p[1]) for p in coords) / len(coords)

        # Only distinguish long continuous arterial corridors (>= 600 m) from block-level segments
        # so continuous road centerlines win over fragmented sidepaths while block-by-block dual
        # lanes/sidepaths stay consistently on one lateral side (west/north) without flip-flopping.
        len_bucket = 0 if length_m >= 600.0 else 1
        dx_span = abs(float(coords[-1][0]) - float(coords[0][0])) * math.cos(math.radians(avg_lat))
        dy_span = abs(float(coords[-1][1]) - float(coords[0][1]))
        side_key = round(avg_lon, 5) if dy_span >= dx_span else -round(avg_lat, 5)

        priority_key = (
            0 if featured_slug else 1,
            tier,
            fac_rank,
            len_bucket,
            has_name,
            side_key,
            -length_m,
            orig_idx,
        )
        items.append((priority_key, orig_idx, feat, coords, base_z, featured_slug, cat))

    items.sort(key=lambda entry: entry[0])

    grid_z11 = _OrientedSpatialGrid(cell_deg=0.0010)
    grid_z13 = _OrientedSpatialGrid(cell_deg=0.0006)
    grid_z14 = _OrientedSpatialGrid(cell_deg=0.0004)

    emitted = []  # list of (orig_idx, run_idx, feature_dict)
    stats = Counter()

    for _, orig_idx, feat, coords, base_z, featured_slug, cat in items:
        base_tip = dict(feat.get("tippecanoe") or {})
        base_tip["layer"] = base_tip.get("layer") or layer_name

        if cat == "connectors" or base_z >= ceil_z:
            f_out = {
                **feat,
                "tippecanoe": {**base_tip, "minzoom": base_z},
            }
            emitted.append((orig_idx, 0, f_out))
            stats[f"unchanged_z{base_z}"] += 1
            continue

        # Distinct featured routes never suppress each other; same-slug parallel tracks can collapse.
        req_tag = featured_slug if featured_slug else None

        sub_pts, seg_lens, seg_dirs, cos_lat = _subdivide_line(coords, sample_step_m=10.0)
        seg_minzooms = []
        for a, b, (tx, ty) in zip(sub_pts, sub_pts[1:], seg_dirs):
            mx = 0.5 * (a[0] + b[0])
            my = 0.5 * (a[1] + b[1])
            z_eff = base_z
            if grid_z14.cells and grid_z14.has_parallel_abreast(
                mx,
                my,
                z14_radius_m,
                cos_lat,
                tx,
                ty,
                min_alignment=min_alignment,
                max_along_m=8.0,
                require_tag=req_tag,
            ):
                z_eff = max(z_eff, clamp_z(15))
            elif (
                z_eff <= 13
                and grid_z13.cells
                and grid_z13.has_parallel_abreast(
                    mx,
                    my,
                    z13_radius_m,
                    cos_lat,
                    tx,
                    ty,
                    min_alignment=min_alignment,
                    max_along_m=9.0,
                    require_tag=req_tag,
                )
            ):
                z_eff = max(z_eff, clamp_z(14))
            elif (
                z_eff <= 11
                and grid_z11.cells
                and grid_z11.has_parallel_abreast(
                    mx,
                    my,
                    z11_radius_m,
                    cos_lat,
                    tx,
                    ty,
                    min_alignment=min_alignment,
                    max_along_m=10.0,
                    require_tag=req_tag,
                )
            ):
                z_eff = max(z_eff, clamp_z(12))
            seg_minzooms.append(z_eff)

        seg_minzooms = _smooth_zoom_labels(seg_minzooms, seg_lens, base_z)

        runs = []
        if len(set(seg_minzooms)) == 1:
            runs.append((seg_minzooms[0], coords))
        else:
            cur_z = seg_minzooms[0]
            cur_pts = [sub_pts[0], sub_pts[1]]
            for si in range(1, len(seg_minzooms)):
                if seg_minzooms[si] == cur_z:
                    cur_pts.append(sub_pts[si + 1])
                else:
                    runs.append((cur_z, cur_pts))
                    cur_z = seg_minzooms[si]
                    cur_pts = [sub_pts[si], sub_pts[si + 1]]
            runs.append((cur_z, cur_pts))

        if len(runs) > 1:
            stats["split_features"] += 1

        for run_idx, (run_z, run_coords) in enumerate(runs):
            if run_z == base_z:
                stats[f"kept_z{run_z}"] += 1
            else:
                stats[f"deferred_z{base_z}_to_z{run_z}"] += 1

            f_out = {
                "type": "Feature",
                "properties": dict(feat.get("properties") or {}),
                "geometry": {"type": "LineString", "coordinates": run_coords},
                "tippecanoe": {**base_tip, "minzoom": run_z},
            }
            emitted.append((orig_idx, run_idx, f_out))

            if run_z <= 11:
                grid_z11.add_line(run_coords, step_m=15.0, tag=featured_slug)
            if run_z <= 13:
                grid_z13.add_line(run_coords, step_m=12.0, tag=featured_slug)
            if run_z <= 14:
                grid_z14.add_line(run_coords, step_m=10.0, tag=featured_slug)

    # Pass 2: Topological dangling corridor-stub cleanup.
    # Defer short (<= stub_max_len_m) non-featured, non-arterial-lane features at z<=13
    # ONLY when at least one endpoint is dangling (doesn't touch another surviving z<=13
    # segment within 12 m) AND every sample point lies inside the corridor envelope
    # (<= stub_radius_m) of longer surviving z<=13 corridors.
    ep_cell_deg = 0.00025
    ep_inv = 1.0 / ep_cell_deg
    ep_grid = defaultdict(list)
    surviving_z13 = []
    for e_idx, (_, _, f_out) in enumerate(emitted):
        mz = int((f_out.get("tippecanoe") or {}).get("minzoom") or 13)
        if mz > 13:
            continue
        surviving_z13.append(e_idx)
        coords = f_out["geometry"]["coordinates"]
        for pt in (coords[0], coords[-1]):
            key = (int(math.floor(float(pt[0]) * ep_inv)), int(math.floor(float(pt[1]) * ep_inv)))
            ep_grid[key].append((float(pt[0]), float(pt[1]), e_idx))

    def _endpoint_connected(pt, self_idx, snap_m=12.0):
        lon, lat = float(pt[0]), float(pt[1])
        cos_lat = math.cos(math.radians(lat))
        sx = 111320.0 * cos_lat
        r2 = snap_m * snap_m
        cx, cy = int(math.floor(lon * ep_inv)), int(math.floor(lat * ep_inv))
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for px, py, oidx in ep_grid.get((cx + dcx, cy + dcy), ()):
                    if oidx == self_idx:
                        continue
                    dx = (px - lon) * sx
                    dy = (py - lat) * 110540.0
                    if dx * dx + dy * dy <= r2:
                        return True
        return False

    backbone_grid = _OrientedSpatialGrid(cell_deg=0.0006)
    for e_idx in surviving_z13:
        coords = emitted[e_idx][2]["geometry"]["coordinates"]
        if polyline_length_m(coords) > stub_max_len_m:
            backbone_grid.add_line(coords, step_m=10.0)

    if backbone_grid.cells:
        stub_target_z = clamp_z(15)
        for e_idx in surviving_z13:
            f_out = emitted[e_idx][2]
            props = f_out.get("properties") or {}
            if props.get("featured_route") or props.get("route_category") in (
                "featured",
                "lanes",
                "protected",
            ):
                continue
            coords = f_out["geometry"]["coordinates"]
            if polyline_length_m(coords) > stub_max_len_m:
                continue
            if _endpoint_connected(coords[0], e_idx) and _endpoint_connected(coords[-1], e_idx):
                continue
            sub_pts_stub, _, _, cos_lat_stub = _subdivide_line(coords, sample_step_m=8.0)
            if all(
                backbone_grid.is_inside_corridor_envelope(
                    pt[0], pt[1], stub_radius_m, cos_lat_stub, max_along_m=12.0
                )
                for pt in sub_pts_stub
            ):
                f_out["tippecanoe"]["minzoom"] = max(int(f_out["tippecanoe"]["minzoom"]), stub_target_z)
                stats["stub_deferred_z15"] += 1

    # Restore original draw order so layer stacking (e.g. loops above trails) stays deterministic.
    combined = emitted + passthrough
    combined.sort(key=lambda entry: (entry[0], entry[1]))
    result = {
        "type": "FeatureCollection",
        "features": [entry[2] for entry in combined],
    }
    if return_stats:
        return result, dict(stats)
    return result
