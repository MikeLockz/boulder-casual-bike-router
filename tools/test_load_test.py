import http.server
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import load_test


class _MockRouterHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    fail_routes = False
    seen_session_ids: list[str] = []
    seen_paths: list[str] = []
    lock = threading.Lock()

    def log_message(self, format, *args):  # noqa: A002
        return

    def _send_json(self, code: int, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        with self.lock:
            self.seen_paths.append(self.path)
            sid = self.headers.get("X-Client-Session-Id")
            if sid:
                self.seen_session_ids.append(sid)

        if self.path == "/api/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "unified_routing": True,
                    "graph": {"engine": "rust", "nodes": 529648, "edges": 1143664, "ready": True},
                },
            )
            return
        if self.path.startswith("/api/autocomplete"):
            self._send_json(200, [{"id": "1", "name": "Chautauqua Park"}])
            return
        if self.path == "/api/config":
            self._send_json(200, {"regions": ["boulder", "broomfield"]})
            return
        if self.path.startswith("/api/playgrounds"):
            self._send_json(200, [])
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        with self.lock:
            self.seen_paths.append(self.path)
            sid = self.headers.get("X-Client-Session-Id")
            if sid:
                self.seen_session_ids.append(sid)

        if self.path == "/api/route":
            if self.fail_routes:
                self._send_json(503, {"error": "overloaded"})
                return
            req = json.loads(raw.decode("utf-8"))
            assert "start_lat" in req and "end_lat" in req
            self._send_json(
                200,
                {
                    "region": "front_range",
                    "segments": [{"coords": [[req["start_lat"], req["start_lon"]], [req["end_lat"], req["end_lon"]]], "length": 100.0}],
                    "total_length_meters": 100.0,
                },
            )
            return
        self._send_json(404, {"error": "not found"})


class LoadTestToolTests(unittest.TestCase):
    def setUp(self) -> None:
        _MockRouterHandler.fail_routes = False
        _MockRouterHandler.seen_session_ids = []
        _MockRouterHandler.seen_paths = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockRouterHandler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_percentile_and_parse_steps(self) -> None:
        self.assertEqual(load_test.parse_steps("1, 2,4, 8"), [1, 2, 4, 8])
        with self.assertRaises(ValueError):
            load_test.parse_steps("0,2")
        self.assertAlmostEqual(load_test.percentile([10.0, 20.0, 30.0, 40.0], 50), 25.0)
        self.assertAlmostEqual(load_test.percentile([10.0, 20.0, 30.0, 40.0], 95), 38.5)

    def test_preflight_and_stepped_run_with_json_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            report_path = os.path.join(tmpdir, "report.json")
            rc = load_test.main(
                [
                    "--base-url",
                    self.base_url,
                    "--profile",
                    "mixed",
                    "--steps",
                    "1,3",
                    "--requests-per-step",
                    "12",
                    "--cooldown",
                    "0",
                    "--session-id",
                    "loadtest-unit-check",
                    "--json-out",
                    report_path,
                ]
            )
            self.assertEqual(rc, 0)
            with open(report_path, encoding="utf-8") as fh:
                report = json.load(fh)

            self.assertEqual(report["session_id"], "loadtest-unit-check")
            self.assertEqual(report["health"]["engine"], "rust")
            self.assertFalse(report["aborted"])
            self.assertEqual(len(report["steps"]), 2)
            self.assertEqual(report["steps"][0]["total_requests"], 12)
            self.assertEqual(report["steps"][0]["error_requests"], 0)
            self.assertEqual(report["steps"][1]["concurrency"], 3)
            self.assertEqual(report["steps"][1]["ok_requests"], 12)
            self.assertTrue(all(sid == "loadtest-unit-check" for sid in _MockRouterHandler.seen_session_ids))
            self.assertIn("/api/route", _MockRouterHandler.seen_paths)

    def test_circuit_breaker_aborts_on_errors(self) -> None:
        _MockRouterHandler.fail_routes = True
        rc = load_test.main(
            [
                "--base-url",
                self.base_url,
                "--profile",
                "route-short",
                "--steps",
                "1,4,8",
                "--requests-per-step",
                "4",
                "--cooldown",
                "0",
                "--max-error-rate",
                "0.05",
            ]
        )
        self.assertEqual(rc, 1)
        # Should stop after step 1 (1 health + 4 failed routes), never reaching steps 4 or 8
        route_calls = [p for p in _MockRouterHandler.seen_paths if p == "/api/route"]
        self.assertEqual(len(route_calls), 4)

    def test_connect_to_pins_ip_while_preserving_host_header(self) -> None:
        # Use a synthetic hostname that does not resolve in DNS, pinned to 127.0.0.1
        pinned_url = f"http://bike.invalid:{self.port}"
        ok, info = load_test.preflight_health(pinned_url, timeout=5.0, connect_to="127.0.0.1")
        self.assertTrue(ok)
        self.assertEqual(info["engine"], "rust")

    def test_prod_cleanup_args_quote_safely(self) -> None:
        cmd = load_test.build_prod_cleanup_args("loadtest-20261215-abc123")
        remote = cmd[-1]
        self.assertIn("sudo -n python3 -c", remote)
        self.assertNotIn("\\'", remote)
        self.assertIn("loadtest-20261215-abc123", remote)


if __name__ == "__main__":
    unittest.main()
