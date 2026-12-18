"""Scoped API token auth and idempotent external route import helpers."""

from __future__ import annotations

import datetime
import hashlib
import math
import re
import secrets
from typing import Any, Callable

import requests

API_TOKEN_PREFIX = "cbm_"
DEFAULT_API_TOKEN_SCOPE = "navigation:import"
SUPPORTED_API_TOKEN_SCOPES = {DEFAULT_API_TOKEN_SCOPE}
MIN_API_TOKEN_LENGTH = 24
MAX_IMPORT_BATCH_SIZE = 100
DEFAULT_MAX_TICKS_PER_ROUTE = 250
MAX_TICKS_PER_ROUTE_LIMIT = 1000
MAX_ROUTE_COORDINATES = 4000
POCKETBASE_PAGE_SIZE = 500


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def escape_pb_filter(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def extract_bearer_token(auth_header: str | None) -> str | None:
    if not auth_header or not isinstance(auth_header, str):
        return None
    raw = auth_header.strip()
    if not raw:
        return None
    scheme, sep, token = raw.partition(" ")
    if sep == " " and scheme.lower() == "bearer":
        token = token.strip()
        return token or None
    return raw


def is_scoped_api_token(auth_header: str | None) -> bool:
    token = extract_bearer_token(auth_header)
    return bool(token and token.startswith(API_TOKEN_PREFIX))


def hash_api_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_api_token() -> tuple[str, str, str]:
    raw_token = f"{API_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return raw_token, hash_api_token(raw_token), raw_token[:14]


def sanitize_token_record(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record.get("id"),
        "label": record.get("label") or "",
        "scope": record.get("scope") or DEFAULT_API_TOKEN_SCOPE,
        "token_prefix": record.get("token_prefix") or "",
        "created": record.get("created"),
        "last_used_at": record.get("last_used_at") or None,
        "revoked_at": record.get("revoked_at") or None,
    }


def authenticate_scoped_api_token(
    pb_url: str,
    auth_header: str | None,
    required_scope: str = DEFAULT_API_TOKEN_SCOPE,
    requests_mod: Any = requests,
) -> tuple[str | None, dict[str, Any] | None]:
    token = extract_bearer_token(auth_header)
    if not token or not token.startswith(API_TOKEN_PREFIX) or len(token) < MIN_API_TOKEN_LENGTH:
        return None, None
    token_hash = hash_api_token(token)
    try:
        resp = requests_mod.get(
            f"{pb_url}/api/collections/user_api_tokens/records",
            params={
                "filter": f'token_hash="{escape_pb_filter(token_hash)}"',
                "perPage": 1,
            },
            timeout=3,
        )
        if resp.status_code != 200:
            return None, None
        items = resp.json().get("items") or []
        if not items:
            return None, None
        record = items[0]
        if record.get("revoked_at"):
            return None, None
        if record.get("scope") != required_scope:
            return None, None
        user_id = record.get("user")
        if not user_id:
            return None, None

        # Best-effort last_used_at update; do not fail auth if the touch times out.
        try:
            requests_mod.patch(
                f"{pb_url}/api/collections/user_api_tokens/records/{record['id']}",
                json={"last_used_at": utc_now_iso()},
                timeout=2,
            )
        except Exception:
            pass
        return user_id, record
    except Exception:
        return None, None


def list_user_api_tokens(
    pb_url: str,
    user_id: str,
    requests_mod: Any = requests,
) -> tuple[list[dict[str, Any]] | None, str | None, int]:
    try:
        resp = requests_mod.get(
            f"{pb_url}/api/collections/user_api_tokens/records",
            params={
                "filter": f'user="{escape_pb_filter(user_id)}" && revoked_at=""',
                "sort": "-created",
                "perPage": 100,
            },
            timeout=5,
        )
        if resp.status_code != 200:
            return None, f"PocketBase returned {resp.status_code}: {resp.text}", resp.status_code
        items = [sanitize_token_record(item) for item in (resp.json().get("items") or [])]
        return items, None, 200
    except Exception as exc:
        return None, str(exc), 500


def create_user_api_token(
    pb_url: str,
    user_id: str,
    label: str,
    scope: str = DEFAULT_API_TOKEN_SCOPE,
    requests_mod: Any = requests,
) -> tuple[dict[str, Any] | None, str | None, int]:
    cleaned_label = re.sub(r"\s+", " ", str(label or "").strip())[:120]
    if not cleaned_label:
        cleaned_label = "Dawarich Import"
    cleaned_scope = str(scope or DEFAULT_API_TOKEN_SCOPE).strip()
    if cleaned_scope not in SUPPORTED_API_TOKEN_SCOPES:
        return None, f"Unsupported token scope: {cleaned_scope}", 400

    raw_token, token_hash, token_prefix = generate_api_token()
    payload = {
        "user": user_id,
        "label": cleaned_label,
        "scope": cleaned_scope,
        "token_hash": token_hash,
        "token_prefix": token_prefix,
    }
    try:
        resp = requests_mod.post(
            f"{pb_url}/api/collections/user_api_tokens/records",
            json=payload,
            timeout=5,
        )
        if resp.status_code not in (200, 201):
            return None, f"PocketBase returned {resp.status_code}: {resp.text}", resp.status_code
        result = sanitize_token_record(resp.json())
        result["token"] = raw_token
        return result, None, 201
    except Exception as exc:
        return None, str(exc), 500


def revoke_user_api_token(
    pb_url: str,
    user_id: str,
    token_id: str,
    requests_mod: Any = requests,
) -> tuple[bool, str | None, int]:
    if not re.fullmatch(r"[A-Za-z0-9]{15}", str(token_id or "")):
        return False, "Invalid token id", 400
    try:
        existing = requests_mod.get(
            f"{pb_url}/api/collections/user_api_tokens/records/{token_id}",
            timeout=5,
        )
        if existing.status_code == 404:
            return False, "Token not found", 404
        if existing.status_code != 200:
            return False, f"PocketBase returned {existing.status_code}: {existing.text}", existing.status_code
        if existing.json().get("user") != user_id:
            return False, "Forbidden", 403
        resp = requests_mod.patch(
            f"{pb_url}/api/collections/user_api_tokens/records/{token_id}",
            json={"revoked_at": utc_now_iso()},
            timeout=5,
        )
        if resp.status_code != 200:
            return False, f"PocketBase returned {resp.status_code}: {resp.text}", resp.status_code
        return True, None, 200
    except Exception as exc:
        return False, str(exc), 500


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def parse_iso_utc(value: Any) -> datetime.datetime | None:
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
        if "." in normalized:
            try:
                dt = datetime.datetime.fromisoformat(normalized.split(".")[0] + "+00:00")
            except ValueError:
                return None
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def format_iso_utc(dt: datetime.datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_external_source(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"[^a-z0-9_-]+", "", str(value).strip().lower())[:64]
    return cleaned or None


def normalize_external_id(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()[:255]
    return cleaned or None


def normalize_transport_mode(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", str(value).strip().lower()).strip("_")[:64]
    return cleaned or None


def _valid_lon_lat(pair: Any) -> list[float] | None:
    if not isinstance(pair, (list, tuple)) or len(pair) < 2:
        return None
    try:
        lon = float(pair[0])
        lat = float(pair[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lon) and math.isfinite(lat)):
        return None
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        return None
    return [round(lon, 6), round(lat, 6)]


def _downsample_coords(coords: list[list[float]], max_points: int = MAX_ROUTE_COORDINATES) -> list[list[float]]:
    if len(coords) <= max_points:
        return coords
    if max_points < 2:
        return coords[:max_points]
    step = (len(coords) - 1) / float(max_points - 1)
    sampled = [coords[int(round(i * step))] for i in range(max_points - 1)]
    sampled.append(coords[-1])
    return sampled


def normalize_imported_ticks(
    ticks: Any,
    max_ticks: int = DEFAULT_MAX_TICKS_PER_ROUTE,
) -> list[dict[str, Any]]:
    if not isinstance(ticks, list) or not ticks:
        return []
    cleaned: list[tuple[datetime.datetime, dict[str, Any]]] = []
    for raw in ticks:
        if not isinstance(raw, dict):
            continue
        try:
            lat = float(raw.get("lat") if raw.get("lat") is not None else raw.get("latitude"))
            lon = float(raw.get("lon") if raw.get("lon") is not None else raw.get("longitude"))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        ts = parse_iso_utc(raw.get("timestamp"))
        if not ts:
            continue
        tick_doc: dict[str, Any] = {
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "timestamp": format_iso_utc(ts),
        }
        for key in ("speed", "direction", "accuracy", "altitude", "battery_level"):
            val = raw.get(key)
            if val is not None and val != "":
                try:
                    num = float(val)
                    if math.isfinite(num):
                        tick_doc[key] = num
                except (TypeError, ValueError):
                    pass
        cleaned.append((ts, tick_doc))

    cleaned.sort(key=lambda item: item[0])
    ordered = [item[1] for item in cleaned]
    bounded_max = max(0, min(int(max_ticks), MAX_TICKS_PER_ROUTE_LIMIT))
    if bounded_max == 0:
        return []
    if len(ordered) <= bounded_max:
        return ordered
    if bounded_max == 1:
        return [ordered[0]]
    step = (len(ordered) - 1) / float(bounded_max - 1)
    sampled = [ordered[int(round(i * step))] for i in range(bounded_max - 1)]
    sampled.append(ordered[-1])
    return sampled


def _extract_linestrings(geojson: Any) -> list[list[list[float]]]:
    if not isinstance(geojson, dict):
        return []
    gtype = geojson.get("type")
    if gtype == "Feature":
        return _extract_linestrings(geojson.get("geometry"))
    if gtype == "FeatureCollection":
        lines: list[list[list[float]]] = []
        for feature in geojson.get("features") or []:
            lines.extend(_extract_linestrings(feature))
        return lines
    if gtype == "LineString":
        pts = [pt for pt in (_valid_lon_lat(c) for c in (geojson.get("coordinates") or [])) if pt]
        return [pts] if pts else []
    if gtype == "MultiLineString":
        lines = []
        for seg in geojson.get("coordinates") or []:
            pts = [pt for pt in (_valid_lon_lat(c) for c in (seg or [])) if pt]
            if pts:
                lines.append(pts)
        return lines
    if gtype == "Point":
        pt = _valid_lon_lat(geojson.get("coordinates"))
        return [[pt, pt]] if pt else []
    return []


def normalize_imported_geometry(
    route_geojson: Any,
    ticks: list[dict[str, Any]] | None = None,
    start_lat: float | None = None,
    start_lon: float | None = None,
    end_lat: float | None = None,
    end_lon: float | None = None,
) -> tuple[dict[str, Any] | None, tuple[float, float, float, float] | None, float]:
    lines = _extract_linestrings(route_geojson)
    if not lines and ticks:
        pts = [[t["lon"], t["lat"]] for t in ticks]
        if len(pts) == 1:
            pts = [pts[0], pts[0]]
        if pts:
            lines = [pts]
    if not lines and None not in (start_lat, start_lon, end_lat, end_lon):
        p1 = _valid_lon_lat([start_lon, start_lat])
        p2 = _valid_lon_lat([end_lon, end_lat])
        if p1 and p2:
            lines = [[p1, p2]]

    if not lines:
        return None, None, 0.0

    # Flatten into a single LineString when single segment, or MultiLineString if multiple.
    total_distance = 0.0
    for seg in lines:
        for i in range(1, len(seg)):
            total_distance += haversine_meters(seg[i - 1][1], seg[i - 1][0], seg[i][1], seg[i][0])

    first_pt = lines[0][0]
    last_pt = lines[-1][-1]
    endpoints = (first_pt[1], first_pt[0], last_pt[1], last_pt[0])

    if len(lines) == 1:
        coords = _downsample_coords(lines[0])
        if len(coords) == 1:
            coords = [coords[0], coords[0]]
        feature = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": coords},
            "properties": {},
        }
    else:
        per_seg_budget = max(2, MAX_ROUTE_COORDINATES // len(lines))
        sampled_lines = [_downsample_coords(seg, per_seg_budget) for seg in lines]
        feature = {
            "type": "Feature",
            "geometry": {"type": "MultiLineString", "coordinates": sampled_lines},
            "properties": {},
        }

    return feature, endpoints, total_distance


def _optional_nonneg_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _optional_coord(value: Any, min_val: float, max_val: float) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not (min_val <= num <= max_val):
        return None
    return num


def build_imported_route_payload(
    raw_route: dict[str, Any],
    user_id: str,
    normalize_region_fn: Callable[[Any], str],
    find_region_fn: Callable[[Any, Any], Any],
    default_source: str | None = None,
    max_ticks_per_route: int = DEFAULT_MAX_TICKS_PER_ROUTE,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    if not isinstance(raw_route, dict):
        return None, [], "Route entry must be a JSON object"

    external_source = normalize_external_source(raw_route.get("external_source") or default_source)
    external_id = normalize_external_id(raw_route.get("external_id"))
    if not external_source:
        return None, [], "external_source is required"
    if not external_id:
        return None, [], "external_id is required"

    ticks = normalize_imported_ticks(raw_route.get("ticks"), max_ticks=max_ticks_per_route)

    req_start_lat = _optional_coord(raw_route.get("start_lat"), -90.0, 90.0)
    req_start_lon = _optional_coord(raw_route.get("start_lon"), -180.0, 180.0)
    req_end_lat = _optional_coord(raw_route.get("end_lat"), -90.0, 90.0)
    req_end_lon = _optional_coord(raw_route.get("end_lon"), -180.0, 180.0)

    feature, endpoints, geom_distance = normalize_imported_geometry(
        raw_route.get("route_geojson"),
        ticks=ticks,
        start_lat=req_start_lat,
        start_lon=req_start_lon,
        end_lat=req_end_lat,
        end_lon=req_end_lon,
    )
    if not feature or not endpoints:
        return None, [], f"Route {external_id} has no valid coordinates"

    start_lat = req_start_lat if req_start_lat is not None else endpoints[0]
    start_lon = req_start_lon if req_start_lon is not None else endpoints[1]
    end_lat = req_end_lat if req_end_lat is not None else endpoints[2]
    end_lon = req_end_lon if req_end_lon is not None else endpoints[3]

    started_dt = parse_iso_utc(raw_route.get("started_at"))
    ended_dt = parse_iso_utc(raw_route.get("ended_at"))
    if not started_dt and ticks:
        started_dt = parse_iso_utc(ticks[0].get("timestamp"))
    if not ended_dt and ticks:
        ended_dt = parse_iso_utc(ticks[-1].get("timestamp"))
    if not started_dt:
        return None, [], f"Route {external_id} is missing a valid started_at timestamp"
    if ended_dt and ended_dt < started_dt:
        ended_dt = started_dt

    distance_meters = _optional_nonneg_float(
        raw_route.get("actual_distance_meters")
        if raw_route.get("actual_distance_meters") is not None
        else raw_route.get("distance_meters")
    )
    if distance_meters is None:
        distance_meters = _optional_nonneg_float(raw_route.get("total_length_meters"))
    if distance_meters is None:
        distance_meters = geom_distance
    total_length_meters = _optional_nonneg_float(raw_route.get("total_length_meters"))
    if total_length_meters is None:
        total_length_meters = distance_meters

    duration_seconds = _optional_nonneg_float(
        raw_route.get("actual_duration_seconds")
        if raw_route.get("actual_duration_seconds") is not None
        else raw_route.get("duration_seconds")
    )
    if duration_seconds is None and ended_dt:
        duration_seconds = max(0.0, (ended_dt - started_dt).total_seconds())
    if duration_seconds is None:
        duration_seconds = 0.0

    total_estimated_time = _optional_nonneg_float(raw_route.get("total_estimated_time_seconds"))
    if total_estimated_time is None:
        total_estimated_time = duration_seconds

    avg_speed_mps = _optional_nonneg_float(raw_route.get("average_speed"))
    if avg_speed_mps is None:
        avg_speed_mps = (distance_meters / duration_seconds) if duration_seconds > 0 else 0.0

    transport_mode = normalize_transport_mode(raw_route.get("transport_mode"))
    display_name = str(raw_route.get("display_name") or "").strip()[:200] or None
    notes = str(raw_route.get("notes") or "").strip()[:2000] or None
    start_point_name = str(raw_route.get("start_point_name") or "").strip()[:200] or "Start Point"
    end_point_name = str(raw_route.get("end_point_name") or "").strip()[:200] or "Destination"

    detected_region = raw_route.get("region")
    if not detected_region:
        try:
            detected_region = find_region_fn(start_lat, start_lon)
        except Exception:
            detected_region = None
    persisted_region = normalize_region_fn(detected_region)

    metadata = raw_route.get("external_metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    pb_payload = {
        "user": user_id,
        "guest_owner_hash": None,
        "region": persisted_region,
        "external_source": external_source,
        "external_id": external_id,
        "transport_mode": transport_mode,
        "external_metadata": metadata,
        "display_name": display_name,
        "notes": notes,
        "start_lat": round(start_lat, 6),
        "start_lon": round(start_lon, 6),
        "end_lat": round(end_lat, 6),
        "end_lon": round(end_lon, 6),
        "start_point_name": start_point_name,
        "end_point_name": end_point_name,
        "start_near_name": str(raw_route.get("start_near_name") or "").strip()[:300] or None,
        "end_near_name": str(raw_route.get("end_near_name") or "").strip()[:300] or None,
        "route_geojson": feature,
        "total_length_meters": round(total_length_meters, 2),
        "total_estimated_time_seconds": round(total_estimated_time, 2),
        "actual_distance_meters": round(distance_meters, 2),
        "actual_duration_seconds": round(duration_seconds, 2),
        "average_speed": round(avg_speed_mps, 4),
        "display_distance_meters": round(distance_meters, 2),
        "display_duration_seconds": round(duration_seconds, 2),
        "display_average_speed": round(avg_speed_mps, 4),
        "status": str(raw_route.get("status") or "completed").strip()[:32] or "completed",
        "started_at": format_iso_utc(started_dt),
        "ended_at": format_iso_utc(ended_dt or started_dt),
        "ended_lat": round(end_lat, 6),
        "ended_lon": round(end_lon, 6),
        "device_type": str(raw_route.get("device_type") or f"import:{external_source}").strip()[:64],
        "weights": raw_route.get("weights") if isinstance(raw_route.get("weights"), dict) else {},
    }
    return pb_payload, ticks, None


def fetch_existing_external_routes(
    pb_url: str,
    user_id: str,
    external_source: str | None = None,
    requests_mod: Any = requests,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Return {(external_source, external_id): summary_record} for the user."""
    filters = [f'user="{escape_pb_filter(user_id)}"', 'external_id!=""']
    norm_source = normalize_external_source(external_source) if external_source else None
    if norm_source:
        filters.append(f'external_source="{escape_pb_filter(norm_source)}"')
    else:
        filters.append('external_source!=""')
    filter_expr = " && ".join(filters)

    existing: dict[tuple[str, str], dict[str, Any]] = {}
    page = 1
    while True:
        resp = requests_mod.get(
            f"{pb_url}/api/collections/navigation_routes/records",
            params={
                "filter": filter_expr,
                "page": page,
                "perPage": POCKETBASE_PAGE_SIZE,
                "fields": "id,external_source,external_id,started_at,transport_mode",
            },
            timeout=10,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"PocketBase returned {resp.status_code}: {resp.text[:300]}")
        payload = resp.json()
        items = payload.get("items") or []
        for item in items:
            src = normalize_external_source(item.get("external_source"))
            ext_id = normalize_external_id(item.get("external_id"))
            if src and ext_id:
                existing[(src, ext_id)] = item
        total_pages = int(payload.get("totalPages") or 1)
        if page >= total_pages or not items:
            break
        page += 1
    return existing
