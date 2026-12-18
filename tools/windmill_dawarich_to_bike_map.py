"""Windmill scheduled script: sync Dawarich tracks & points into Colorado Bike Map.

Reads encrypted Windmill variables:
  - f/health/dawarich_api_key       (Dawarich user API key)
  - f/health/bike_map_import_token  (Scoped cbm_... import token from Colorado Bike Map Settings)

Defaults to importing everything (`source="all"`, `modes="all"`, `region="all"`,
no date/distance filters). Narrow any run or schedule via Windmill parameters.
Idempotent: reconciles against `GET /api/navigation/import/status?source=dawarich`
before fetching per-track GPS points or uploading batches.
"""
from __future__ import annotations

from collections import Counter
import datetime
import json
import math
import re
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
    import wmill
except ImportError:  # pragma: no cover - allows local unit testing without wmill SDK
    wmill = None

USER_AGENT = "lockdev-windmill-dawarich-bikemap/1"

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
    "driving": {"driving", "car", "automotive", "motorcycle", "motorcycling"},
    "transit": {"bus", "train", "subway", "tram", "ferry", "transit", "rail"},
    "flying": {"flying", "flight", "airplane", "plane"},
}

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
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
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


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _parse_ts(value: Any) -> datetime.datetime | None:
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
    text = str(value).strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _iso_utc(dt: datetime.datetime | None) -> str | None:
    return dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def _norm_mode(value: Any) -> str:
    if value is None:
        return "unknown"
    return re.sub(r"[^a-z0-9_-]+", "_", str(value).strip().lower()).strip("_") or "unknown"


def _expand_modes(modes_arg: str) -> set[str] | None:
    raw = str(modes_arg or "all").strip().lower()
    if not raw or raw in {"all", "*"}:
        return None
    allowed: set[str] = set()
    for part in raw.split(","):
        tok = _norm_mode(part)
        if tok == "all":
            return None
        if tok in MODE_PRESETS:
            allowed.update(MODE_PRESETS[tok])
        else:
            allowed.add(tok)
    return allowed


def _resolve_bbox(region_arg: str, bbox_arg: str) -> tuple[float, float, float, float] | None:
    if bbox_arg and bbox_arg.strip():
        parts = [float(p.strip()) for p in bbox_arg.split(",")]
        if len(parts) != 4 or parts[0] > parts[2] or parts[1] > parts[3]:
            raise ValueError("bbox must be min_lon,min_lat,max_lon,max_lat")
        return (parts[0], parts[1], parts[2], parts[3])
    region = str(region_arg or "all").strip().lower()
    if not region or region == "all":
        return None
    if region not in REGION_BBOXES:
        raise ValueError(f"Unknown region '{region}'")
    return REGION_BBOXES[region]


def _downsample(items: list[dict[str, Any]], max_items: int) -> list[dict[str, Any]]:
    if max_items <= 0:
        return []
    if len(items) <= max_items:
        return items
    if max_items == 1:
        return [items[0]]
    step = (len(items) - 1) / float(max_items - 1)
    sampled = [items[int(round(i * step))] for i in range(max_items - 1)]
    sampled.append(items[-1])
    return sampled


def _format_title(mode: str, started_dt: datetime.datetime, emoji: str | None = None) -> str:
    date_str = started_dt.strftime("%Y-%m-%d")
    if mode and mode != "unknown":
        prefix = f"{emoji} " if emoji else ""
        return f"{prefix}Dawarich {mode.replace('_', ' ').title()} ({date_str})"
    return f"Dawarich Track ({date_str})"


def _fetch_tracks(
    base: str,
    api_key: str,
    since: str,
    until: str,
    mask_privacy_zones: bool,
    http_json_fn=_http_json,
) -> list[dict[str, Any]]:
    routes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, 501):
        params: dict[str, Any] = {"api_key": api_key, "page": page, "per_page": 100}
        if since:
            params["start_at"] = since
        if until:
            params["end_at"] = until
        if mask_privacy_zones:
            params["mask_privacy_zones"] = "true"
        _, payload, _ = http_json_fn("GET", f"{base}/api/v1/tracks?{urllib.parse.urlencode(params)}", token=api_key)
        features = payload.get("features") if isinstance(payload, dict) else []
        if not isinstance(features, list) or not features:
            break
        added = 0
        for feat in features:
            props = (feat or {}).get("properties") or {}
            geom = (feat or {}).get("geometry") or {}
            coords = [
                (float(c[0]), float(c[1]))
                for c in (geom.get("coordinates") or [])
                if isinstance(c, (list, tuple)) and len(c) >= 2
            ]
            track_id = props.get("id")
            if not coords or track_id is None:
                continue
            ext_id = f"track:{track_id}"
            if ext_id in seen:
                continue
            seen.add(ext_id)
            added += 1
            started_dt = _parse_ts(props.get("start_at"))
            ended_dt = _parse_ts(props.get("end_at")) or started_dt
            if not started_dt:
                continue
            mode = _norm_mode(props.get("dominant_mode"))
            emoji = str(props.get("dominant_mode_emoji") or "").strip() or None
            distance_m = (
                max(0.0, float(props["distance"]))
                if props.get("distance") is not None
                else sum(_haversine_meters(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0]) for i in range(1, len(coords)))
            )
            duration_s = (
                max(0.0, float(props["duration"]))
                if props.get("duration") is not None
                else max(0.0, (ended_dt - started_dt).total_seconds())
            )
            avg_speed_mps = (
                max(0.0, float(props["avg_speed"]) / 3.6)
                if props.get("avg_speed") is not None
                else (distance_m / duration_s if duration_s > 0 else 0.0)
            )
            routes.append({
                "external_source": "dawarich",
                "external_id": ext_id,
                "_dawarich_track_id": track_id,
                "transport_mode": mode,
                "display_name": _format_title(mode, started_dt, emoji=emoji),
                "notes": f"Imported from Dawarich track #{track_id}" + (f" ({mode})" if mode != "unknown" else ""),
                "start_lat": coords[0][1],
                "start_lon": coords[0][0],
                "end_lat": coords[-1][1],
                "end_lon": coords[-1][0],
                "started_at": _iso_utc(started_dt),
                "ended_at": _iso_utc(ended_dt),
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
                "external_metadata": {
                    "dawarich_kind": "track",
                    "dawarich_track_id": track_id,
                    "dominant_mode": props.get("dominant_mode"),
                    "dominant_mode_emoji": emoji,
                    "color": props.get("color"),
                },
            })
        if len(features) < 100 or added == 0:
            break
    return routes


def _fetch_track_points(
    base: str,
    api_key: str,
    track_id: Any,
    mask_privacy_zones: bool,
    max_ticks: int,
    http_json_fn=_http_json,
) -> list[dict[str, Any]]:
    if max_ticks <= 0:
        return []
    ticks: list[dict[str, Any]] = []
    for page in range(1, 51):
        params: dict[str, Any] = {"api_key": api_key, "page": page, "per_page": 1000}
        if mask_privacy_zones:
            params["mask_privacy_zones"] = "true"
        _, items, _ = http_json_fn("GET", f"{base}/api/v1/tracks/{track_id}/points?{urllib.parse.urlencode(params)}", token=api_key)
        if not isinstance(items, list) or not items:
            break
        for pt in items:
            if not isinstance(pt, dict):
                continue
            dt = _parse_ts(pt.get("timestamp"))
            if pt.get("latitude") is None or pt.get("longitude") is None or not dt:
                continue
            try:
                lat_f = float(pt["latitude"])
                lon_f = float(pt["longitude"])
            except (TypeError, ValueError):
                continue
            tick: dict[str, Any] = {"lat": round(lat_f, 6), "lon": round(lon_f, 6), "timestamp": _iso_utc(dt)}
            if pt.get("velocity") is not None:
                try:
                    tick["speed"] = round(max(0.0, float(pt["velocity"]) / 3.6), 4)
                except (TypeError, ValueError):
                    pass
            ticks.append(tick)
        if len(items) < 1000:
            break
    return _downsample(ticks, max_ticks)


def _fetch_untracked_point_routes(
    base: str,
    api_key: str,
    since: str,
    until: str,
    mask_privacy_zones: bool,
    covered_windows: list[tuple[datetime.datetime, datetime.datetime]],
    gap_minutes: int,
    include_ticks: bool,
    max_ticks: int,
    http_json_fn=_http_json,
) -> list[dict[str, Any]]:
    raw_points: list[dict[str, Any]] = []
    for page in range(1, 501):
        params: dict[str, Any] = {"api_key": api_key, "page": page, "per_page": 1000, "order": "asc"}
        if since:
            params["start_at"] = since
        if until:
            params["end_at"] = until
        if mask_privacy_zones:
            params["mask_privacy_zones"] = "true"
        _, items, headers = http_json_fn("GET", f"{base}/api/v1/points?{urllib.parse.urlencode(params)}", token=api_key)
        if not isinstance(items, list) or not items:
            break
        raw_points.extend(items)
        tp = headers.get("x-total-pages")
        if tp and tp.isdigit() and page >= int(tp):
            break
        if len(items) < 1000:
            break

    normalized: list[tuple[datetime.datetime, dict[str, Any]]] = []
    for pt in raw_points:
        dt = _parse_ts(pt.get("timestamp"))
        lat = pt.get("latitude")
        lon = pt.get("longitude")
        if not dt or lat is None or lon is None:
            continue
        try:
            lat_f, lon_f = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if any(s <= dt <= e for s, e in covered_windows):
            continue
        tick: dict[str, Any] = {"lat": round(lat_f, 6), "lon": round(lon_f, 6), "timestamp": _iso_utc(dt)}
        if pt.get("velocity") is not None:
            try:
                tick["speed"] = round(max(0.0, float(pt["velocity"]) / 3.6), 4)
            except (TypeError, ValueError):
                pass
        normalized.append((dt, tick))

    normalized.sort(key=lambda item: item[0])
    if len(normalized) < 2:
        return []
    gap_s = max(60, int(gap_minutes) * 60)
    clusters: list[list[tuple[datetime.datetime, dict[str, Any]]]] = [[normalized[0]]]
    for item in normalized[1:]:
        if (item[0] - clusters[-1][-1][0]).total_seconds() > gap_s:
            clusters.append([item])
        else:
            clusters[-1].append(item)

    routes: list[dict[str, Any]] = []
    for cluster in clusters:
        if len(cluster) < 2:
            continue
        s_dt, e_dt = cluster[0][0], cluster[-1][0]
        ticks = [item[1] for item in cluster]
        coords = [[t["lon"], t["lat"]] for t in ticks]
        dist_m = sum(_haversine_meters(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0]) for i in range(1, len(coords)))
        dur_s = max(0.0, (e_dt - s_dt).total_seconds())
        avg_mps = (dist_m / dur_s) if dur_s > 0 else 0.0
        ext_id = f"points:{s_dt.strftime('%Y%m%dT%H%M%SZ')}-{e_dt.strftime('%Y%m%dT%H%M%SZ')}-{len(cluster)}"
        routes.append({
            "external_source": "dawarich",
            "external_id": ext_id,
            "transport_mode": "unknown",
            "display_name": _format_title("unknown", s_dt),
            "notes": f"Imported from Dawarich raw points ({len(cluster)} points)",
            "start_lat": coords[0][1],
            "start_lon": coords[0][0],
            "end_lat": coords[-1][1],
            "end_lon": coords[-1][0],
            "started_at": _iso_utc(s_dt),
            "ended_at": _iso_utc(e_dt),
            "total_length_meters": round(dist_m, 2),
            "actual_distance_meters": round(dist_m, 2),
            "total_estimated_time_seconds": round(dur_s, 2),
            "actual_duration_seconds": round(dur_s, 2),
            "average_speed": round(avg_mps, 4),
            "route_geojson": {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}, "properties": {}},
            "ticks": _downsample(ticks, max_ticks) if include_ticks else [],
            "device_type": "import:dawarich",
            "external_metadata": {"dawarich_kind": "points_cluster", "raw_point_count": len(cluster)},
        })
    return routes


def main(
    dawarich_url: str = "https://dawarich.lockdev.com",
    bike_map_url: str = "https://bike.lockdev.com",
    source: str = "all",
    modes: str = "all",
    region: str = "all",
    bbox: str = "",
    since: str = "",
    until: str = "",
    min_distance_meters: float = 0.0,
    include_ticks: bool = True,
    max_ticks_per_route: int = 250,
    point_gap_minutes: int = 30,
    mask_privacy_zones: bool = False,
    batch_size: int = 25,
    max_imports: int = 0,
    force: bool = False,
    dry_run: bool = False,
    dawarich_api_key_var: str = "f/health/dawarich_api_key",
    bike_map_token_var: str = "f/health/bike_map_import_token",
    _http_json_fn=_http_json,
) -> dict[str, Any]:
    if wmill is None:
        raise RuntimeError("wmill SDK is required inside Windmill")
    source_norm = str(source or "all").strip().lower()
    if source_norm not in {"all", "tracks", "points"}:
        raise ValueError("source must be one of: all, tracks, points")

    dawarich_key = wmill.get_variable(dawarich_api_key_var).strip()
    bike_token = wmill.get_variable(bike_map_token_var).strip()
    dawarich_base = dawarich_url.rstrip("/")
    bike_base = bike_map_url.rstrip("/")

    raw_routes: list[dict[str, Any]] = []
    covered: list[tuple[datetime.datetime, datetime.datetime]] = []
    if source_norm in {"all", "tracks"}:
        tracks = _fetch_tracks(dawarich_base, dawarich_key, since, until, mask_privacy_zones, http_json_fn=_http_json_fn)
        raw_routes.extend(tracks)
        for tr in tracks:
            s_dt = _parse_ts(tr.get("started_at"))
            e_dt = _parse_ts(tr.get("ended_at")) or s_dt
            if s_dt and e_dt:
                covered.append((s_dt, e_dt))

    if source_norm in {"all", "points"}:
        raw_routes.extend(
            _fetch_untracked_point_routes(
                dawarich_base,
                dawarich_key,
                since,
                until,
                mask_privacy_zones,
                covered if source_norm == "all" else [],
                point_gap_minutes,
                include_ticks,
                max_ticks_per_route,
                http_json_fn=_http_json_fn,
            )
        )

    allowed_modes = _expand_modes(modes)
    resolved_bbox = _resolve_bbox(region, bbox)
    since_dt = _parse_ts(since) if since else None
    until_dt = _parse_ts(until) if until else None
    min_dist = max(0.0, float(min_distance_meters or 0.0))

    matched: list[dict[str, Any]] = []
    for route in raw_routes:
        if allowed_modes is not None and _norm_mode(route.get("transport_mode")) not in allowed_modes:
            continue
        if resolved_bbox is not None:
            min_lon, min_lat, max_lon, max_lat = resolved_bbox
            coords = route.get("route_geojson", {}).get("geometry", {}).get("coordinates") or []
            if not any(min_lon <= float(c[0]) <= max_lon and min_lat <= float(c[1]) <= max_lat for c in coords):
                continue
        s_dt = _parse_ts(route.get("started_at"))
        if since_dt and s_dt and s_dt < since_dt:
            continue
        if until_dt and s_dt and s_dt > until_dt:
            continue
        if float(route.get("actual_distance_meters") or 0.0) < min_dist:
            continue
        matched.append(route)
    matched.sort(key=lambda r: (r.get("started_at") or "", r.get("external_id") or ""))

    _, status_payload, _ = _http_json_fn(
        "GET",
        f"{bike_base}/api/navigation/import/status?source=dawarich",
        token=bike_token,
    )
    existing_ids = set(status_payload.get("external_ids") or [])
    pending = [r for r in matched if force or r["external_id"] not in existing_ids]
    already_imported = len(matched) - len(pending)
    if max_imports > 0:
        pending = pending[:max_imports]

    mode_counts = Counter(_norm_mode(r.get("transport_mode")) for r in matched)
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
            if include_ticks and route.get("_dawarich_track_id") is not None and not entry.get("ticks"):
                try:
                    entry["ticks"] = _fetch_track_points(
                        dawarich_base,
                        dawarich_key,
                        route["_dawarich_track_id"],
                        mask_privacy_zones,
                        max_ticks_per_route,
                        http_json_fn=_http_json_fn,
                    )
                except Exception as exc:
                    entry["ticks"] = []
                    entry["notes"] = (entry.get("notes") or "") + f" (tick fetch skipped: {exc})"
            outbound.append(entry)

        _, resp, _ = _http_json_fn(
            "POST",
            f"{bike_base}/api/navigation/import",
            token=bike_token,
            payload={
                "source": "dawarich",
                "overwrite": bool(force),
                "max_ticks_per_route": max_ticks_per_route,
                "routes": outbound,
            },
            timeout=120,
        )
        imported += int(resp.get("imported") or 0)
        updated += int(resp.get("updated") or 0)
        skipped += int(resp.get("skipped") or 0)
        failed += int(resp.get("failed") or 0)
        for item in resp.get("results") or []:
            if item.get("status") == "failed":
                failures.append(item)

    summary = {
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
    if failed > 0:
        raise RuntimeError(f"Failed importing {failed} route(s): {json.dumps(failures[:10])}")
    return summary
