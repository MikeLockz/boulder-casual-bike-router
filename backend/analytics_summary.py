"""Locked-down internal product analytics aggregation for Grafana."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hmac
import math
import os
import statistics

import requests

METERS_PER_MILE = 1609.344
DEFAULT_WINDOW_HOURS = 168  # 7 days
MIN_WINDOW_HOURS = 1
MAX_WINDOW_HOURS = 2160  # 90 days
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
DEFAULT_TOP = 20
MAX_TOP = 100
MAX_RECORDS_PER_COLLECTION = 2500
PAGE_SIZE = 500
MIN_TOKEN_LENGTH = 16

ALLOWED_SECTIONS = {
    "window",
    "summary",
    "distance_buckets",
    "by_region",
    "by_route_type",
    "by_source",
    "top_start_points",
    "top_end_points",
    "top_od_pairs",
    "top_searches",
    "map_points",
    "recent_routes",
    "recent_navigations",
}

DISTANCE_BUCKETS_MILES = (
    ("0-1 mi", 0.0, 1.0),
    ("1-3 mi", 1.0, 3.0),
    ("3-5 mi", 3.0, 5.0),
    ("5-10 mi", 5.0, 10.0),
    ("10-20 mi", 10.0, 20.0),
    ("20-40 mi", 20.0, 40.0),
    ("40+ mi", 40.0, None),
)


def load_analytics_summary_token():
    """Load the shared bearer token from file or environment; return None if unconfigured."""
    token_file = (os.environ.get("ANALYTICS_SUMMARY_TOKEN_FILE") or "").strip()
    if token_file:
        try:
            with open(token_file, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
        except OSError:
            return None
        return token if len(token) >= MIN_TOKEN_LENGTH else None

    token = (os.environ.get("ANALYTICS_SUMMARY_TOKEN") or "").strip()
    return token if len(token) >= MIN_TOKEN_LENGTH else None


def verify_analytics_summary_auth(auth_header):
    """Fail-closed Bearer authentication check.

    Returns (ok: bool, status_code: int, error_code: str | None).
    """
    expected = load_analytics_summary_token()
    if not expected:
        return False, 503, "analytics_summary_disabled"

    if not auth_header or not isinstance(auth_header, str):
        return False, 401, "unauthorized"

    scheme, sep, provided = auth_header.partition(" ")
    if sep != " " or scheme != "Bearer":
        return False, 401, "unauthorized"

    provided = provided.strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return False, 401, "unauthorized"

    return True, 200, None


def parse_timestamp(value):
    """Parse ISO-8601, PocketBase UTC date strings, or epoch seconds/ms into aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric):
            return None
        if abs(numeric) > 1e11:
            numeric /= 1000.0
        try:
            return datetime.fromtimestamp(numeric, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None

    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None and math.isfinite(numeric):
        if abs(numeric) > 1e11:
            numeric /= 1000.0
        try:
            return datetime.fromtimestamp(numeric, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None

    normalized = text.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def resolve_time_window(args, now=None):
    """Resolve a bounded UTC (start_dt, end_dt) from Grafana or hours query parameters."""
    now = now or datetime.now(timezone.utc)
    raw_from = args.get("from")
    raw_to = args.get("to")
    if raw_from or raw_to:
        end_dt = parse_timestamp(raw_to) or now
        if end_dt > now + timedelta(minutes=5):
            end_dt = now
        start_dt = parse_timestamp(raw_from)
        if start_dt is None or start_dt >= end_dt:
            start_dt = end_dt - timedelta(hours=DEFAULT_WINDOW_HOURS)
        max_span = timedelta(hours=MAX_WINDOW_HOURS)
        if end_dt - start_dt > max_span:
            start_dt = end_dt - max_span
        return start_dt, end_dt

    try:
        hours = int(args.get("hours", DEFAULT_WINDOW_HOURS))
    except (TypeError, ValueError):
        hours = DEFAULT_WINDOW_HOURS
    hours = max(MIN_WINDOW_HOURS, min(MAX_WINDOW_HOURS, hours))
    return now - timedelta(hours=hours), now


def parse_bounded_int(value, default, minimum, maximum):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _pb_date_string(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000Z")


def _iso_utc(dt):
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _finite_float(value):
    try:
        if value is None or value == "":
            return None
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _clean_text(value, max_len=160):
    if value is None:
        return None
    text = str(value).strip()
    return text[:max_len] if text else None


def _percentile(sorted_values, pct):
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def _round_or_none(value, digits=2):
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def fetch_pocketbase_window_records(pb_url, collection, date_field, start_dt, end_dt, max_records=MAX_RECORDS_PER_COLLECTION, timeout=5):
    """Fetch records within [start_dt, end_dt] from PocketBase with bounded pagination."""
    items = []
    # Pad the PocketBase string filter slightly to tolerate ISO 'T' vs space formatting,
    # then filter accurately in Python with parsed datetimes.
    padded_start = start_dt - timedelta(days=1)
    pb_filter = f'{date_field} >= "{_pb_date_string(padded_start)}"'
    page = 1
    while len(items) < max_records:
        per_page = min(PAGE_SIZE, max_records - len(items))
        resp = requests.get(
            f"{pb_url}/api/collections/{collection}/records",
            params={
                "page": page,
                "perPage": per_page,
                "sort": f"-{date_field}",
                "filter": pb_filter,
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"PocketBase {collection} query failed ({resp.status_code})")
        payload = resp.json() if resp.content else {}
        batch = payload.get("items") or []
        if not batch:
            break
        stop_early = False
        for record in batch:
            ts = parse_timestamp(record.get(date_field) or record.get("created"))
            if ts is None:
                continue
            if ts > end_dt:
                continue
            if ts < start_dt:
                stop_early = True
                continue
            items.append(record)
        total_pages = int(payload.get("totalPages") or 1)
        if stop_early or page >= total_pages or len(batch) < per_page:
            break
        page += 1
    return items


def _extract_event_region(record):
    region = _clean_text(record.get("region"), 40)
    if region:
        return region.lower()
    metadata = record.get("metadata")
    if isinstance(metadata, dict):
        meta_region = _clean_text(metadata.get("region"), 40)
        if meta_region:
            return meta_region.lower()
    lat = _finite_float(record.get("start_lat"))
    lon = _finite_float(record.get("start_lon"))
    if lat is not None and lon is not None:
        if 39.88 <= lat <= 40.02 and -105.16 <= lon <= -104.98:
            return "broomfield"
        if 39.95 <= lat <= 40.10 and -105.33 <= lon <= -105.16:
            return "boulder"
        return "front_range"
    return "unknown"


def _point_key_and_label(name, lat, lon):
    cleaned_name = _clean_text(name, 120)
    if cleaned_name:
        return f"name:{cleaned_name.lower()}", cleaned_name
    if lat is not None and lon is not None:
        cell_lat = round(lat, 3)
        cell_lon = round(lon, 3)
        return f"geo:{cell_lat:.3f},{cell_lon:.3f}", f"{cell_lat:.3f}, {cell_lon:.3f}"
    return None, None


def _summarize_points(buckets, top_n):
    rows = []
    for data in buckets.values():
        count = data["count"]
        avg_lat = (data["lat_sum"] / data["coord_count"]) if data["coord_count"] else None
        avg_lon = (data["lon_sum"] / data["coord_count"]) if data["coord_count"] else None
        avg_dist_mi = (
            (data["dist_m_sum"] / data["dist_count"]) / METERS_PER_MILE
            if data["dist_count"]
            else None
        )
        rows.append({
            "name": data["label"],
            "lat": _round_or_none(avg_lat, 5),
            "lon": _round_or_none(avg_lon, 5),
            "count": count,
            "avg_distance_mi": _round_or_none(avg_dist_mi, 2),
        })
    rows.sort(key=lambda item: (-item["count"], item["name"] or ""))
    return rows[:top_n]


def build_analytics_summary(
    route_events,
    search_events,
    navigation_routes,
    start_dt,
    end_dt,
    limit=DEFAULT_LIMIT,
    top_n=DEFAULT_TOP,
    region_filter="all",
    source_filter="all",
    now=None,
):
    """Aggregate PocketBase analytics collections into a PII-free summary for Grafana."""
    now = now or datetime.now(timezone.utc)
    region_filter = (region_filter or "all").strip().lower()
    source_filter = (source_filter or "all").strip().lower()

    # Build lookup of point names from route_rendered / navigation events keyed by client_event_id
    # so backend route_created events inherit human-readable names when available.
    names_by_client_event = {}
    for ev in route_events:
        cid = _clean_text(ev.get("client_event_id"), 120)
        if not cid:
            continue
        start_name = _clean_text(ev.get("start_point_name"), 120)
        end_name = _clean_text(ev.get("end_point_name"), 120)
        if start_name or end_name:
            prev = names_by_client_event.get(cid, (None, None))
            names_by_client_event[cid] = (start_name or prev[0], end_name or prev[1])

    event_type_counts = Counter()
    by_source_routes = Counter()
    by_source_searches = Counter()
    by_region = defaultdict(lambda: {"routes": 0, "dist_m_sum": 0.0, "dist_count": 0})
    by_route_type = defaultdict(lambda: {"routes": 0, "dist_m_sum": 0.0, "dist_count": 0})
    start_point_buckets = {}
    end_point_buckets = {}
    od_pair_buckets = {}

    distances_m = []
    waypoint_counts = []
    segment_counts = []
    recent_routes = []

    def _accumulate_point(bucket_map, key, label, lat, lon, dist_m):
        if key not in bucket_map:
            bucket_map[key] = {
                "label": label,
                "count": 0,
                "lat_sum": 0.0,
                "lon_sum": 0.0,
                "coord_count": 0,
                "dist_m_sum": 0.0,
                "dist_count": 0,
            }
        entry = bucket_map[key]
        entry["count"] += 1
        if lat is not None and lon is not None:
            entry["lat_sum"] += lat
            entry["lon_sum"] += lon
            entry["coord_count"] += 1
        if dist_m is not None and dist_m >= 0:
            entry["dist_m_sum"] += dist_m
            entry["dist_count"] += 1

    # Primary metrics come from route_created (one per calculated route); if none exist yet
    # in a window, fall back gracefully to route_rendered for route-level breakdowns.
    filtered_route_events = []
    for ev in route_events:
        ev_region = _extract_event_region(ev)
        ev_source = (_clean_text(ev.get("source"), 40) or "unknown").lower()
        if region_filter != "all" and ev_region != region_filter:
            continue
        if source_filter != "all" and ev_source != source_filter:
            continue
        filtered_route_events.append((ev, ev_region, ev_source))

    has_route_created = any((ev.get("event_type") or "") == "route_created" for ev, _, _ in filtered_route_events)
    primary_event_type = "route_created" if has_route_created else "route_rendered"

    for ev, ev_region, ev_source in filtered_route_events:
        event_type = (_clean_text(ev.get("event_type"), 80) or "unknown").lower()
        event_type_counts[event_type] += 1

        if event_type != primary_event_type:
            continue

        route_type = (_clean_text(ev.get("route_type"), 80) or "dynamic").lower()
        dist_m = _finite_float(ev.get("total_length_meters"))
        waypoints = _finite_float(ev.get("waypoint_count"))
        segments = _finite_float(ev.get("segment_count"))
        start_lat = _finite_float(ev.get("start_lat"))
        start_lon = _finite_float(ev.get("start_lon"))
        end_lat = _finite_float(ev.get("end_lat"))
        end_lon = _finite_float(ev.get("end_lon"))

        cid = _clean_text(ev.get("client_event_id"), 120)
        enriched_start, enriched_end = names_by_client_event.get(cid, (None, None)) if cid else (None, None)
        start_name = _clean_text(ev.get("start_point_name"), 120) or enriched_start
        end_name = _clean_text(ev.get("end_point_name"), 120) or enriched_end

        by_source_routes[ev_source] += 1
        by_region[ev_region]["routes"] += 1
        by_route_type[route_type]["routes"] += 1

        if dist_m is not None and dist_m >= 0:
            distances_m.append(dist_m)
            by_region[ev_region]["dist_m_sum"] += dist_m
            by_region[ev_region]["dist_count"] += 1
            by_route_type[route_type]["dist_m_sum"] += dist_m
            by_route_type[route_type]["dist_count"] += 1
        if waypoints is not None and waypoints >= 0:
            waypoint_counts.append(waypoints)
        if segments is not None and segments >= 0:
            segment_counts.append(segments)

        s_key, s_label = _point_key_and_label(start_name, start_lat, start_lon)
        e_key, e_label = _point_key_and_label(end_name, end_lat, end_lon)
        if s_key:
            _accumulate_point(start_point_buckets, s_key, s_label, start_lat, start_lon, dist_m)
        if e_key:
            _accumulate_point(end_point_buckets, e_key, e_label, end_lat, end_lon, dist_m)
        if s_key and e_key:
            od_key = f"{s_key}->{e_key}"
            if od_key not in od_pair_buckets:
                od_pair_buckets[od_key] = {
                    "start_name": s_label,
                    "end_name": e_label,
                    "count": 0,
                    "start_lat_sum": 0.0,
                    "start_lon_sum": 0.0,
                    "start_coord_count": 0,
                    "end_lat_sum": 0.0,
                    "end_lon_sum": 0.0,
                    "end_coord_count": 0,
                    "dist_m_sum": 0.0,
                    "dist_count": 0,
                }
            od = od_pair_buckets[od_key]
            od["count"] += 1
            if start_lat is not None and start_lon is not None:
                od["start_lat_sum"] += start_lat
                od["start_lon_sum"] += start_lon
                od["start_coord_count"] += 1
            if end_lat is not None and end_lon is not None:
                od["end_lat_sum"] += end_lat
                od["end_lon_sum"] += end_lon
                od["end_coord_count"] += 1
            if dist_m is not None and dist_m >= 0:
                od["dist_m_sum"] += dist_m
                od["dist_count"] += 1

        if len(recent_routes) < limit:
            occurred_dt = parse_timestamp(ev.get("occurred_at") or ev.get("created"))
            recent_routes.append({
                "occurred_at": _iso_utc(occurred_dt),
                "event_type": event_type,
                "source": ev_source,
                "region": ev_region,
                "route_type": route_type,
                "start_name": s_label,
                "end_name": e_label,
                "start_lat": _round_or_none(start_lat, 5),
                "start_lon": _round_or_none(start_lon, 5),
                "end_lat": _round_or_none(end_lat, 5),
                "end_lon": _round_or_none(end_lon, 5),
                "distance_m": _round_or_none(dist_m, 1),
                "distance_mi": _round_or_none(dist_m / METERS_PER_MILE, 2) if dist_m is not None else None,
                "waypoints": int(waypoints) if waypoints is not None else 0,
                "segments": int(segments) if segments is not None else 0,
            })

    # Place searches
    search_buckets = {}
    place_searches_count = 0
    place_selections_count = 0
    for ev in search_events:
        ev_source = (_clean_text(ev.get("source"), 40) or "unknown").lower()
        if source_filter != "all" and ev_source != source_filter:
            continue
        place_searches_count += 1
        by_source_searches[ev_source] += 1
        norm_query = _clean_text(ev.get("normalized_query") or ev.get("query"), 120)
        if not norm_query:
            continue
        norm_key = norm_query.lower()
        if norm_key not in search_buckets:
            search_buckets[norm_key] = {
                "query": norm_key,
                "searches": 0,
                "selections": 0,
                "empty_count": 0,
                "selected_places": Counter(),
            }
        sb = search_buckets[norm_key]
        sb["searches"] += 1
        selected_name = _clean_text(ev.get("selected_place_name"), 120)
        selected_id = _clean_text(ev.get("selected_place_id"), 120)
        result_count = _finite_float(ev.get("result_count"))
        if selected_name or selected_id:
            sb["selections"] += 1
            place_selections_count += 1
            if selected_name:
                sb["selected_places"][selected_name] += 1
        elif result_count is not None and result_count <= 0:
            sb["empty_count"] += 1

    top_searches = []
    for sb in search_buckets.values():
        top_selected = sb["selected_places"].most_common(1)[0][0] if sb["selected_places"] else None
        top_searches.append({
            "query": sb["query"],
            "searches": sb["searches"],
            "selections": sb["selections"],
            "empty_count": sb["empty_count"],
            "top_selected_place": top_selected,
        })
    top_searches.sort(key=lambda item: (-item["searches"], item["query"]))
    top_searches = top_searches[:top_n]

    # Navigated routes summary (from navigation_routes)
    nav_count = 0
    nav_completed = 0
    nav_actual_m_sum = 0.0
    nav_display_m_sum = 0.0
    nav_durations_s = []
    recent_navigations = []

    for route in navigation_routes:
        r_region = (_clean_text(route.get("region"), 40) or "unknown").lower()
        if region_filter != "all" and r_region != region_filter:
            continue
        device = (_clean_text(route.get("device_type"), 40) or "unknown").lower()
        if source_filter != "all" and source_filter not in device:
            continue
        nav_count += 1
        status = (_clean_text(route.get("status"), 40) or "unknown").lower()
        if status == "completed":
            nav_completed += 1
        planned_m = _finite_float(route.get("total_length_meters"))
        actual_m = _finite_float(route.get("actual_distance_meters"))
        display_m = _finite_float(route.get("display_distance_meters"))
        if display_m is None:
            display_m = actual_m if actual_m is not None else planned_m
        duration_s = _finite_float(route.get("display_duration_seconds"))
        if duration_s is None:
            duration_s = _finite_float(route.get("actual_duration_seconds"))
        if actual_m is not None and actual_m >= 0:
            nav_actual_m_sum += actual_m
        if display_m is not None and display_m >= 0:
            nav_display_m_sum += display_m
        if duration_s is not None and duration_s > 0:
            nav_durations_s.append(duration_s)

        if len(recent_navigations) < limit:
            start_lat = _finite_float(route.get("start_lat"))
            start_lon = _finite_float(route.get("start_lon"))
            end_lat = _finite_float(route.get("end_lat"))
            end_lon = _finite_float(route.get("end_lon"))
            _, s_label = _point_key_and_label(route.get("start_point_name"), start_lat, start_lon)
            _, e_label = _point_key_and_label(route.get("end_point_name"), end_lat, end_lon)
            recent_navigations.append({
                "started_at": _iso_utc(parse_timestamp(route.get("started_at") or route.get("created"))),
                "ended_at": _iso_utc(parse_timestamp(route.get("ended_at"))),
                "status": status,
                "region": r_region,
                "device_type": device,
                "start_name": s_label,
                "end_name": e_label,
                "planned_mi": _round_or_none(planned_m / METERS_PER_MILE, 2) if planned_m is not None else None,
                "display_mi": _round_or_none(display_m / METERS_PER_MILE, 2) if display_m is not None else None,
                "duration_min": _round_or_none(duration_s / 60.0, 1) if duration_s is not None else None,
            })

    # Distance statistics & buckets
    distances_m.sort()
    dist_count = len(distances_m)
    dist_sum_m = sum(distances_m)
    dist_avg_m = (dist_sum_m / dist_count) if dist_count else None
    dist_p50_m = _percentile(distances_m, 50)
    dist_p90_m = _percentile(distances_m, 90)
    dist_p95_m = _percentile(distances_m, 95)
    dist_min_m = distances_m[0] if dist_count else None
    dist_max_m = distances_m[-1] if dist_count else None

    distance_buckets = []
    for label, min_mi, max_mi in DISTANCE_BUCKETS_MILES:
        count = 0
        for dm in distances_m:
            mi = dm / METERS_PER_MILE
            if mi >= min_mi and (max_mi is None or mi < max_mi):
                count += 1
        distance_buckets.append({
            "bucket": label,
            "min_mi": min_mi,
            "max_mi": max_mi,
            "count": count,
        })

    region_rows = [
        {
            "region": reg,
            "routes": stats["routes"],
            "avg_distance_mi": _round_or_none((stats["dist_m_sum"] / stats["dist_count"]) / METERS_PER_MILE, 2)
            if stats["dist_count"]
            else None,
            "total_distance_mi": _round_or_none(stats["dist_m_sum"] / METERS_PER_MILE, 2),
        }
        for reg, stats in sorted(by_region.items(), key=lambda kv: (-kv[1]["routes"], kv[0]))
    ]

    route_type_rows = [
        {
            "route_type": rtype,
            "routes": stats["routes"],
            "avg_distance_mi": _round_or_none((stats["dist_m_sum"] / stats["dist_count"]) / METERS_PER_MILE, 2)
            if stats["dist_count"]
            else None,
            "total_distance_mi": _round_or_none(stats["dist_m_sum"] / METERS_PER_MILE, 2),
        }
        for rtype, stats in sorted(by_route_type.items(), key=lambda kv: (-kv[1]["routes"], kv[0]))
    ]

    all_sources = sorted(set(by_source_routes.keys()) | set(by_source_searches.keys()))
    source_rows = [
        {
            "source": src,
            "routes": by_source_routes.get(src, 0),
            "searches": by_source_searches.get(src, 0),
        }
        for src in all_sources
    ]

    top_start_points = _summarize_points(start_point_buckets, top_n)
    top_end_points = _summarize_points(end_point_buckets, top_n)

    top_od_pairs = []
    for od in od_pair_buckets.values():
        avg_dist_mi = (
            (od["dist_m_sum"] / od["dist_count"]) / METERS_PER_MILE
            if od["dist_count"]
            else None
        )
        top_od_pairs.append({
            "start_name": od["start_name"],
            "end_name": od["end_name"],
            "start_lat": _round_or_none(od["start_lat_sum"] / od["start_coord_count"], 5) if od["start_coord_count"] else None,
            "start_lon": _round_or_none(od["start_lon_sum"] / od["start_coord_count"], 5) if od["start_coord_count"] else None,
            "end_lat": _round_or_none(od["end_lat_sum"] / od["end_coord_count"], 5) if od["end_coord_count"] else None,
            "end_lon": _round_or_none(od["end_lon_sum"] / od["end_coord_count"], 5) if od["end_coord_count"] else None,
            "count": od["count"],
            "avg_distance_mi": _round_or_none(avg_dist_mi, 2),
        })
    top_od_pairs.sort(key=lambda item: (-item["count"], item["start_name"] or "", item["end_name"] or ""))
    top_od_pairs = top_od_pairs[:top_n]

    # Flat Geomap array combining top start & end points with coordinates
    map_points = []
    for kind, points in (("start", top_start_points), ("end", top_end_points)):
        for pt in points:
            if pt["lat"] is None or pt["lon"] is None:
                continue
            map_points.append({
                "kind": kind,
                "name": pt["name"],
                "lat": pt["lat"],
                "lon": pt["lon"],
                "count": pt["count"],
                "avg_distance_mi": pt["avg_distance_mi"],
            })

    window_hours = round((end_dt - start_dt).total_seconds() / 3600.0, 2)

    return {
        "window": {
            "from": _iso_utc(start_dt),
            "to": _iso_utc(end_dt),
            "hours": window_hours,
            "generated_at": _iso_utc(now),
            "region": region_filter,
            "source": source_filter,
        },
        "summary": {
            "routes_created": event_type_counts.get("route_created", 0),
            "routes_rendered": event_type_counts.get("route_rendered", 0),
            "official_routes_selected": event_type_counts.get("official_route_selected", 0),
            "navigations_started": event_type_counts.get("navigation_started", 0),
            "navigations_ended": event_type_counts.get("navigation_ended", 0),
            "place_searches": place_searches_count,
            "place_selections": place_selections_count,
            "avg_waypoints": _round_or_none(statistics.fmean(waypoint_counts), 2) if waypoint_counts else 0.0,
            "avg_segments": _round_or_none(statistics.fmean(segment_counts), 1) if segment_counts else 0.0,
            "distance_meters": {
                "count": dist_count,
                "sum": _round_or_none(dist_sum_m, 1),
                "avg": _round_or_none(dist_avg_m, 1),
                "p50": _round_or_none(dist_p50_m, 1),
                "p90": _round_or_none(dist_p90_m, 1),
                "p95": _round_or_none(dist_p95_m, 1),
                "min": _round_or_none(dist_min_m, 1),
                "max": _round_or_none(dist_max_m, 1),
            },
            "distance_miles": {
                "sum": _round_or_none(dist_sum_m / METERS_PER_MILE, 2),
                "avg": _round_or_none(dist_avg_m / METERS_PER_MILE, 2) if dist_avg_m is not None else None,
                "p50": _round_or_none(dist_p50_m / METERS_PER_MILE, 2) if dist_p50_m is not None else None,
                "p95": _round_or_none(dist_p95_m / METERS_PER_MILE, 2) if dist_p95_m is not None else None,
            },
            "navigated_routes": {
                "count": nav_count,
                "completed_count": nav_completed,
                "actual_distance_miles_sum": _round_or_none(nav_actual_m_sum / METERS_PER_MILE, 2),
                "display_distance_miles_sum": _round_or_none(nav_display_m_sum / METERS_PER_MILE, 2),
                "avg_duration_minutes": _round_or_none(statistics.fmean(nav_durations_s) / 60.0, 1) if nav_durations_s else None,
            },
        },
        "distance_buckets": distance_buckets,
        "by_region": region_rows,
        "by_route_type": route_type_rows,
        "by_source": source_rows,
        "top_start_points": top_start_points,
        "top_end_points": top_end_points,
        "top_od_pairs": top_od_pairs,
        "top_searches": top_searches,
        "map_points": map_points,
        "recent_routes": recent_routes,
        "recent_navigations": recent_navigations,
    }
