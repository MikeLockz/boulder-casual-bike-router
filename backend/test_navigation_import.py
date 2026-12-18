import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend import app as app_module
from backend import navigation_import
from tools import import_dawarich
from tools import windmill_dawarich_to_bike_map


class FakePocketBase:
    """In-memory PocketBase REST double for token and navigation import tests."""

    def __init__(self):
        self.collections = {
            "user_api_tokens": [],
            "navigation_routes": [],
            "navigation_ticks": [],
            "places": [],
        }
        self._seq = 0

    def _next_id(self):
        self._seq += 1
        return f"rec{self._seq:012d}"

    def _resp(self, status_code, payload):
        r = Mock(status_code=status_code)
        r.json.return_value = payload
        r.text = json.dumps(payload)
        return r

    def _matches(self, rec, flt):
        if not flt:
            return True
        for clause in flt.split("&&"):
            c = clause.strip()
            if not c:
                continue
            if "!=" in c:
                field, val = c.split("!=", 1)
                val = val.strip().strip('"').strip("'")
                if str(rec.get(field.strip()) or "") == val:
                    return False
            elif "=" in c:
                field, val = c.split("=", 1)
                val = val.strip().strip('"').strip("'")
                if str(rec.get(field.strip()) or "") != val:
                    return False
        return True

    def get(self, url, params=None, headers=None, timeout=5):
        params = params or {}
        parts = url.split("/api/collections/")[1].split("/")
        coll = parts[0]
        records = self.collections.get(coll, [])
        if len(parts) >= 3 and parts[1] == "records" and parts[2]:
            rec_id = parts[2].split("?")[0]
            for rec in records:
                if rec["id"] == rec_id:
                    return self._resp(200, rec)
            return self._resp(404, {"message": "Not found"})

        flt = params.get("filter", "")
        matched = [r for r in records if self._matches(r, flt)]
        page = int(params.get("page") or 1)
        per_page = int(params.get("perPage") or params.get("limit") or 50)
        start = (page - 1) * per_page
        page_items = matched[start : start + per_page]
        total_pages = max(1, (len(matched) + per_page - 1) // per_page)
        return self._resp(
            200,
            {
                "page": page,
                "perPage": per_page,
                "totalItems": len(matched),
                "totalPages": total_pages,
                "items": page_items,
            },
        )

    def post(self, url, json=None, headers=None, timeout=5):
        if url.endswith("/auth-refresh"):
            auth = (headers or {}).get("Authorization", "")
            if auth == "Bearer valid-user-jwt":
                return self._resp(200, {"record": {"id": "user12345678901"}})
            return self._resp(401, {"message": "Unauthorized"})

        coll = url.split("/api/collections/")[1].split("/")[0]
        rec = {"id": self._next_id(), "created": "2026-12-17T00:00:00Z", **(json or {})}
        self.collections.setdefault(coll, []).append(rec)
        return self._resp(201, rec)

    def patch(self, url, json=None, headers=None, timeout=5):
        parts = url.split("/api/collections/")[1].split("/")
        coll, rec_id = parts[0], parts[2]
        for rec in self.collections.get(coll, []):
            if rec["id"] == rec_id:
                rec.update(json or {})
                return self._resp(200, rec)
        return self._resp(404, {"message": "Not found"})

    def delete(self, url, headers=None, timeout=5):
        parts = url.split("/api/collections/")[1].split("/")
        coll, rec_id = parts[0], parts[2]
        items = self.collections.get(coll, [])
        self.collections[coll] = [r for r in items if r["id"] != rec_id]
        return self._resp(204, {})


class NavigationImportApiTests(unittest.TestCase):
    def setUp(self):
        self.pb = FakePocketBase()
        self.client = app_module.app.test_client()

    def test_scoped_token_lifecycle_and_least_privilege(self):
        with patch.object(app_module, "requests", self.pb):
            # Unauthenticated cannot mint token
            r = self.client.post("/api/settings/api-tokens", json={"label": "Dawarich"})
            self.assertEqual(r.status_code, 401)

            # User JWT can create scoped import token
            r = self.client.post(
                "/api/settings/api-tokens",
                headers={"Authorization": "Bearer valid-user-jwt"},
                json={"label": "Dawarich Windmill"},
            )
            self.assertEqual(r.status_code, 201)
            body = r.get_json()
            self.assertTrue(body["token"].startswith("cbm_"))
            self.assertEqual(body["scope"], "navigation:import")
            self.assertNotIn("token_hash", body)
            raw_token = body["token"]
            token_id = body["id"]

            # Listing tokens never leaks raw token or token_hash
            r_list = self.client.get(
                "/api/settings/api-tokens",
                headers={"Authorization": "Bearer valid-user-jwt"},
            )
            self.assertEqual(r_list.status_code, 200)
            listed = r_list.get_json()["tokens"]
            self.assertEqual(len(listed), 1)
            self.assertNotIn("token", listed[0])
            self.assertNotIn("token_hash", listed[0])

            # Scoped token works on /api/navigation/import/status
            r_status = self.client.get(
                "/api/navigation/import/status?source=dawarich",
                headers={"Authorization": f"Bearer {raw_token}"},
            )
            self.assertEqual(r_status.status_code, 200)
            self.assertEqual(r_status.get_json()["count"], 0)

            # Scoped token CANNOT manage tokens or access settings/home
            r_denied_tokens = self.client.get(
                "/api/settings/api-tokens",
                headers={"Authorization": f"Bearer {raw_token}"},
            )
            self.assertEqual(r_denied_tokens.status_code, 401)

            r_denied_home = self.client.get(
                "/api/settings/home",
                headers={"Authorization": f"Bearer {raw_token}"},
            )
            self.assertEqual(r_denied_home.status_code, 401)

            # Revoking token immediately invalidates it
            r_rev = self.client.delete(
                f"/api/settings/api-tokens/{token_id}",
                headers={"Authorization": "Bearer valid-user-jwt"},
            )
            self.assertEqual(r_rev.status_code, 200)

            r_after = self.client.get(
                "/api/navigation/import/status?source=dawarich",
                headers={"Authorization": f"Bearer {raw_token}"},
            )
            self.assertEqual(r_after.status_code, 401)

    def test_idempotent_import_preserves_high_speed_metrics_and_pagination(self):
        with patch.object(app_module, "requests", self.pb):
            tok_resp = self.client.post(
                "/api/settings/api-tokens",
                headers={"Authorization": "Bearer valid-user-jwt"},
                json={"label": "CLI"},
            )
            token = tok_resp.get_json()["token"]
            headers = {"Authorization": f"Bearer {token}"}

            driving_route = {
                "external_source": "dawarich",
                "external_id": "track:9001",
                "transport_mode": "driving",
                "display_name": "Dawarich Driving (2026-06-01)",
                "started_at": "2026-06-01T14:00:00Z",
                "ended_at": "2026-06-01T14:30:00Z",
                "actual_distance_meters": 45000.0,
                "actual_duration_seconds": 1800.0,
                "average_speed": 25.0,
                "route_geojson": {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[-105.27, 40.015], [-104.99, 39.74]],
                    },
                    "properties": {},
                },
                "ticks": [
                    {"lat": 40.015, "lon": -105.27, "timestamp": "2026-06-01T14:00:00Z", "speed": 25.0},
                    {"lat": 39.74, "lon": -104.99, "timestamp": "2026-06-01T14:30:00Z", "speed": 25.0},
                ],
            }
            cycling_route = {
                "external_source": "dawarich",
                "external_id": "track:9002",
                "transport_mode": "cycling",
                "display_name": "Dawarich Cycling (2026-06-02)",
                "started_at": "2026-06-02T15:00:00Z",
                "ended_at": "2026-06-02T15:40:00Z",
                "actual_distance_meters": 12000.0,
                "actual_duration_seconds": 2400.0,
                "route_geojson": {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[-105.28, 40.01], [-105.22, 40.02]],
                    },
                    "properties": {},
                },
            }

            r1 = self.client.post(
                "/api/navigation/import",
                headers=headers,
                json={"source": "dawarich", "routes": [driving_route, cycling_route]},
            )
            self.assertEqual(r1.status_code, 200)
            d1 = r1.get_json()
            self.assertEqual(d1["imported"], 2)
            self.assertEqual(d1["skipped"], 0)
            self.assertEqual(d1["failed"], 0)

            # High-speed driving route keeps 45 km even when ticks are attached
            stored_driving = [r for r in self.pb.collections["navigation_routes"] if r["external_id"] == "track:9001"][0]
            enriched = app_module.route_with_display_metrics({**stored_driving, "ticks": driving_route["ticks"]})
            self.assertEqual(enriched["display_distance_meters"], 45000.0)
            self.assertEqual(enriched["display_duration_seconds"], 1800.0)

            # Re-importing same routes skips them idempotently
            r2 = self.client.post(
                "/api/navigation/import",
                headers=headers,
                json={"source": "dawarich", "routes": [driving_route, cycling_route]},
            )
            self.assertEqual(r2.status_code, 200)
            d2 = r2.get_json()
            self.assertEqual(d2["imported"], 0)
            self.assertEqual(d2["skipped"], 2)

            # Overwrite updates existing record cleanly
            driving_route_v2 = {**driving_route, "display_name": "Updated Drive"}
            r3 = self.client.post(
                "/api/navigation/import",
                headers=headers,
                json={"source": "dawarich", "overwrite": True, "routes": [driving_route_v2]},
            )
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.get_json()["updated"], 1)

            # History pagination headers + mode filter
            h_page1 = self.client.get("/api/navigation/history?page=1&per_page=1", headers=headers)
            self.assertEqual(h_page1.status_code, 200)
            self.assertEqual(len(h_page1.get_json()), 1)
            self.assertEqual(h_page1.headers.get("X-Total-Count"), "2")
            self.assertEqual(h_page1.headers.get("X-Total-Pages"), "2")

            h_cycling = self.client.get("/api/navigation/history?source=dawarich&mode=cycling", headers=headers)
            self.assertEqual(h_cycling.status_code, 200)
            cycling_items = h_cycling.get_json()
            self.assertEqual(len(cycling_items), 1)
            self.assertEqual(cycling_items[0]["external_id"], "track:9002")


class DawarichCliAndWindmillTests(unittest.TestCase):
    def _mock_http(self, existing_ids=None):
        existing_ids = set(existing_ids or [])
        posted_batches = []

        def fake_http(method, url, token=None, payload=None, timeout=60):
            if "/api/v1/tracks?" in url:
                return 200, {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": {"type": "LineString", "coordinates": [[-105.27, 40.015], [-105.24, 40.025]]},
                            "properties": {
                                "id": 101,
                                "start_at": "2026-05-01T16:00:00Z",
                                "end_at": "2026-05-01T16:20:00Z",
                                "distance": 3200,
                                "duration": 1200,
                                "avg_speed": 9.6,
                                "dominant_mode": "cycling",
                                "dominant_mode_emoji": "🚴",
                            },
                        },
                        {
                            "type": "Feature",
                            "geometry": {"type": "LineString", "coordinates": [[-73.98, 40.75], [-73.95, 40.78]]},
                            "properties": {
                                "id": 102,
                                "start_at": "2026-05-02T10:00:00Z",
                                "end_at": "2026-05-02T10:30:00Z",
                                "distance": 5500,
                                "duration": 1800,
                                "avg_speed": 11.0,
                                "dominant_mode": "driving",
                            },
                        },
                    ],
                }, {}
            if "/api/v1/tracks/101/points?" in url:
                return 200, [
                    {"id": 1, "latitude": "40.015", "longitude": "-105.27", "timestamp": 1777651200, "velocity": 12.0},
                    {"id": 2, "latitude": "40.025", "longitude": "-105.24", "timestamp": 1777652400, "velocity": 14.0},
                ], {}
            if "/api/v1/tracks/102/points?" in url:
                return 200, [
                    {"id": 3, "latitude": "40.75", "longitude": "-73.98", "timestamp": 1777716000, "velocity": 30.0},
                    {"id": 4, "latitude": "40.78", "longitude": "-73.95", "timestamp": 1777717800, "velocity": 35.0},
                ], {}
            if "/api/v1/points?" in url:
                return 200, [
                    # Inside track 101 window -> should NOT create duplicate cluster in source=all
                    {"id": 1, "latitude": 40.015, "longitude": -105.27, "timestamp": 1777651200},
                    {"id": 2, "latitude": 40.025, "longitude": -105.24, "timestamp": 1777652400},
                    # Outside track windows -> should create 1 untracked point cluster
                    {"id": 10, "latitude": 40.010, "longitude": -105.26, "timestamp": 1777800000},
                    {"id": 11, "latitude": 40.014, "longitude": -105.25, "timestamp": 1777800600},
                ], {"x-total-pages": "1"}
            if "/api/navigation/import/status" in url:
                return 200, {"source": "dawarich", "count": len(existing_ids), "external_ids": sorted(existing_ids)}, {}
            if "/api/navigation/import" in url and method == "POST":
                posted_batches.append(payload)
                routes = payload.get("routes") or []
                return 200, {
                    "status": "success",
                    "imported": len(routes),
                    "updated": 0,
                    "skipped": 0,
                    "failed": 0,
                    "results": [{"external_id": r["external_id"], "status": "imported"} for r in routes],
                }, {}
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        return fake_http, posted_batches

    def test_cli_defaults_to_everything_and_supports_filter_flags(self):
        fake_http, posted = self._mock_http()
        # Default: source=all, modes=all, region=all -> imports both tracks + 1 untracked point session
        summary_all = import_dawarich.run_import(
            dawarich_key="daw-key",
            bike_map_token="cbm_testtoken12345678901234",
            http_json_fn=fake_http,
        )
        self.assertEqual(summary_all["total_fetched"], 3)
        self.assertEqual(summary_all["matched_filters"], 3)
        self.assertEqual(summary_all["imported"], 3)
        self.assertEqual(len(posted), 1)
        self.assertEqual(len(posted[0]["routes"]), 3)

        # Narrow with flags: cycling + front-range + tracks only -> only track 101
        fake_http2, posted2 = self._mock_http()
        summary_filtered = import_dawarich.run_import(
            dawarich_key="daw-key",
            bike_map_token="cbm_testtoken12345678901234",
            source="tracks",
            modes="cycling",
            region="front-range",
            http_json_fn=fake_http2,
        )
        self.assertEqual(summary_filtered["matched_filters"], 1)
        self.assertEqual(summary_filtered["imported"], 1)
        self.assertEqual(posted2[0]["routes"][0]["external_id"], "track:101")
        self.assertEqual(len(posted2[0]["routes"][0]["ticks"]), 2)

        # Idempotent skip when track:101 already exists
        fake_http3, posted3 = self._mock_http(existing_ids={"track:101"})
        summary_skip = import_dawarich.run_import(
            dawarich_key="daw-key",
            bike_map_token="cbm_testtoken12345678901234",
            source="tracks",
            modes="cycling",
            region="front-range",
            http_json_fn=fake_http3,
        )
        self.assertEqual(summary_skip["imported"], 0)
        self.assertEqual(summary_skip["skipped"], 1)
        self.assertEqual(len(posted3), 0)

    def test_gpx_and_geojson_file_import(self):
        gpx_xml = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <name>Boulder Creek Morning Ride</name>
    <type>cycling</type>
    <trkseg>
      <trkpt lat="40.015" lon="-105.27"><ele>1620</ele><time>2026-06-10T13:00:00Z</time></trkpt>
      <trkpt lat="40.019" lon="-105.25"><ele>1610</ele><time>2026-06-10T13:15:00Z</time></trkpt>
    </trkseg>
  </trk>
</gpx>"""
        with tempfile.TemporaryDirectory() as tmpdir:
            gpx_path = Path(tmpdir) / "export.gpx"
            gpx_path.write_text(gpx_xml, encoding="utf-8")
            routes = import_dawarich.load_routes_from_file(gpx_path)
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0]["display_name"], "Boulder Creek Morning Ride")
            self.assertEqual(routes[0]["transport_mode"], "cycling")
            self.assertEqual(len(routes[0]["ticks"]), 2)

            geojson_path = Path(tmpdir) / "export.geojson"
            geojson_path.write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [-105.27, 40.015]},
                            "properties": {"timestamp": "2026-06-11T10:00:00Z"},
                        },
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [-105.26, 40.018]},
                            "properties": {"timestamp": "2026-06-11T10:05:00Z"},
                        },
                    ],
                }),
                encoding="utf-8",
            )
            geo_routes = import_dawarich.load_routes_from_file(geojson_path)
            self.assertEqual(len(geo_routes), 1)
            self.assertTrue(geo_routes[0]["external_id"].startswith("points:"))

    def test_windmill_flow_default_and_filtered(self):
        fake_wmill = Mock()
        fake_wmill.get_variable.side_effect = lambda name: (
            "daw-secret" if "dawarich" in name else "cbm_windmill_secret_1234567890"
        )
        fake_http, posted = self._mock_http()
        with patch.object(windmill_dawarich_to_bike_map, "wmill", fake_wmill):
            res_all = windmill_dawarich_to_bike_map.main(_http_json_fn=fake_http)
            self.assertEqual(res_all["imported"], 3)
            self.assertEqual(res_all["modes_filter"], "all")
            self.assertEqual(res_all["region_filter"], "all")

            res_dry = windmill_dawarich_to_bike_map.main(
                source="tracks",
                modes="cycling",
                region="front-range",
                dry_run=True,
                _http_json_fn=fake_http,
            )
            self.assertTrue(res_dry["dry_run"])
            self.assertEqual(res_dry["matched_filters"], 1)
            self.assertEqual(res_dry["pending_count"], 1)


if __name__ == "__main__":
    unittest.main()
