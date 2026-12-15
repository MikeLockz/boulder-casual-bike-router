import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app as router
import graph_cache


def _write_json(path, payload):
    with open(path, "w") as f:
        json.dump(payload, f)


@unittest.skipUnless(
    router._rust_routing is not None,
    "bike_routing_core PyO3 extension is not installed in this Python environment",
)
class RustRoutingEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.osm_path = os.path.join(self.tmpdir.name, "sample_osm.json")
        self.stress_path = os.path.join(self.tmpdir.name, "sample_stress.json")
        self.offstreet_path = os.path.join(self.tmpdir.name, "sample_offstreet.json")

        # Small synthetic Boulder corridor:
        # Node 1 -> 2 -> 3 along a separated cycleway, plus a signalized crossing node at 2
        _write_json(
            self.osm_path,
            {
                "elements": [
                    {"type": "node", "id": 1, "lat": 40.0150, "lon": -105.2700},
                    {
                        "type": "node",
                        "id": 2,
                        "lat": 40.0150,
                        "lon": -105.2650,
                        "tags": {"highway": "traffic_signals"},
                    },
                    {"type": "node", "id": 3, "lat": 40.0150, "lon": -105.2600},
                    {
                        "type": "way",
                        "id": 100,
                        "nodes": [1, 2, 3],
                        "tags": {
                            "highway": "cycleway",
                            "name": "Boulder Creek Path",
                        },
                    },
                ]
            },
        )
        _write_json(self.stress_path, {"type": "FeatureCollection", "features": []})
        _write_json(
            self.offstreet_path,
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[-105.2700, 40.0150], [-105.2600, 40.0150]],
                        },
                        "properties": {
                            "FACILITYTYPE": "Multi-Use Path",
                            "BICYCLES": "Yes",
                            "EBIKE": "Yes",
                            "SOURCE_PRIORITY": 10,
                        },
                    }
                ],
            },
        )

        self.rust_graph = router._rust_routing.RustRoutingGraph.build_from_files(
            [self.osm_path],
            [self.stress_path],
            [self.offstreet_path],
            dict(graph_cache.DEFAULT_WEIGHTS),
        )

        self.original_graphs = dict(router.graphs_by_region)
        self.original_statuses = dict(router.graph_build_statuses)
        router.graphs_by_region.clear()
        for r in (router.UNIFIED_GRAPH_ID, *router.REGIONS.keys()):
            router.graphs_by_region[r] = self.rust_graph
        self.client = router.app.test_client()

    def tearDown(self):
        router.graphs_by_region.clear()
        router.graphs_by_region.update(self.original_graphs)
        router.graph_build_statuses.clear()
        router.graph_build_statuses.update(self.original_statuses)
        self.tmpdir.cleanup()

    def test_graph_counts_and_route_endpoint(self):
        self.assertEqual(self.rust_graph.number_of_nodes(), 3)
        self.assertEqual(self.rust_graph.number_of_edges(), 4)

        resp = self.client.post(
            "/api/route",
            json={
                "start_lat": 40.0150,
                "start_lon": -105.2700,
                "end_lat": 40.0150,
                "end_lon": -105.2600,
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(len(data["segments"]), 2)
        self.assertEqual(data["segments"][0]["name"], "Boulder Creek Path")
        self.assertEqual(data["segments"][0]["type"], "separated_path")
        self.assertEqual(data["segments"][0]["offstreet_type"], "Multi-Use Path")
        self.assertGreater(data["total_length_meters"], 800.0)

    def test_snap_too_far_rejected(self):
        # Broomfield point is >1500m from our 3-node Boulder test graph
        resp = self.client.post(
            "/api/route",
            json={
                "start_lat": 39.9270,
                "start_lon": -105.0800,
                "end_lat": 40.0150,
                "end_lon": -105.2600,
            },
        )
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data["error"]["code"], "unsupported_coordinate")

    def test_inspect_edge_and_crossings_endpoints(self):
        resp = self.client.get("/api/inspect-edge?lat=40.0150&lon=-105.2675")
        self.assertEqual(resp.status_code, 200)
        edge = resp.get_json()
        self.assertEqual(edge["name"], "Boulder Creek Path")
        self.assertEqual(edge["way_id"], 100)
        self.assertEqual(edge["tags"].get("highway"), "cycleway")

        c_resp = self.client.get("/api/crossings")
        self.assertEqual(c_resp.status_code, 200)
        crossings = c_resp.get_json()
        self.assertEqual(len(crossings), 1)
        self.assertEqual(crossings[0]["id"], 2)
        self.assertEqual(crossings[0]["crossing_type"], "stop_light")

    def test_binary_cache_round_trip_and_invalidation(self):
        cache_path = os.path.join(self.tmpdir.name, "test.graph-cache.bin")
        self.rust_graph.save_cache(
            cache_path,
            graph_cache.GRAPH_BUILD_VERSION,
            "boulder",
            "2026-12-15T20:00:00Z",
            "fp123",
            '{"osm":"abc"}',
            '{"type":"FeatureCollection","features":[]}',
        )
        loaded, created_at, routes_json, status = router._rust_routing.RustRoutingGraph.load_cache(
            cache_path,
            graph_cache.GRAPH_BUILD_VERSION,
            "boulder",
            "fp123",
            '{"osm":"abc"}',
        )
        self.assertEqual(status, "hit")
        self.assertIsNotNone(loaded)
        self.assertEqual(created_at, "2026-12-15T20:00:00Z")
        self.assertEqual(routes_json, '{"type":"FeatureCollection","features":[]}')
        self.assertEqual(loaded.number_of_nodes(), 3)
        self.assertEqual(loaded.number_of_edges(), 4)

        # Mismatched source hash causes fast cache miss
        miss_g, _, _, miss_reason = router._rust_routing.RustRoutingGraph.load_cache(
            cache_path,
            graph_cache.GRAPH_BUILD_VERSION,
            "boulder",
            "fp123",
            '{"osm":"changed"}',
        )
        self.assertIsNone(miss_g)
        self.assertEqual(miss_reason, "source_hashes_mismatch")

        # invalidate_graph_cache removes .graph-cache.bin
        old_dir = os.environ.get("GRAPH_CACHE_DIR")
        os.environ["GRAPH_CACHE_DIR"] = self.tmpdir.name
        try:
            bin_path = graph_cache.get_rust_cache_path("sample_region")
            with open(bin_path, "wb") as f:
                f.write(b"dummy")
            ok, reason = graph_cache.invalidate_graph_cache("sample_region")
            self.assertTrue(ok)
            self.assertEqual(reason, "invalidated")
            self.assertFalse(os.path.exists(bin_path))
        finally:
            if old_dir is None:
                os.environ.pop("GRAPH_CACHE_DIR", None)
            else:
                os.environ["GRAPH_CACHE_DIR"] = old_dir


if __name__ == "__main__":
    unittest.main()
