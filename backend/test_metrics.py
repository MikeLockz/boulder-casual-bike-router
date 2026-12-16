import json
import os
import tempfile
import unittest
from unittest.mock import patch

import app as router


class MetricsTests(unittest.TestCase):
    def test_route_metric_labels_are_bounded_for_untrusted_region(self):
        client = router.app.test_client()
        response = client.post('/api/route', json={'region': 'untrusted-coordinate-or-token'})
        self.assertGreaterEqual(response.status_code, 400)
        metrics = client.get('/internal/metrics')
        self.assertEqual(metrics.status_code, 200)
        self.assertIn(b'colorado_bike_map_route_requests_total{region="invalid"', metrics.data)
        self.assertIn(b'colorado_bike_map_http_requests_total{endpoint="route",method="POST"', metrics.data)
        self.assertIn(b'colorado_bike_map_graph_ready{region="boulder"}', metrics.data)
        self.assertIn(b'colorado_bike_map_graph_ready{region="broomfield"}', metrics.data)
        self.assertNotIn(b'untrusted-coordinate-or-token', metrics.data)

    def test_analytics_metrics_bound_labels_and_strip_raw_queries(self):
        client = router.app.test_client()
        with patch.object(router, 'write_pocketbase_analytics', return_value=True):
            search_resp = client.post(
                '/api/analytics/place-search',
                json={
                    'query': '1234 Secret Home Address',
                    'target': 'untrusted-target-value',
                    'source': 'untrusted-client-name',
                    'result_count': 0,
                },
            )
            self.assertEqual(search_resp.status_code, 202)

            route_resp = client.post(
                '/api/analytics/route-event',
                json={
                    'event_type': 'official_route_selected',
                    'route_type': 'b180',
                    'source': 'iPhone',
                    'start_point_name': 'Sensitive Start',
                },
            )
            self.assertEqual(route_resp.status_code, 202)

            untrusted_route_resp = client.post(
                '/api/analytics/route-event',
                json={
                    'event_type': 'route_rendered',
                    'route_type': 'injected-route-type',
                    'source': 'web',
                },
            )
            self.assertEqual(untrusted_route_resp.status_code, 202)

            with router.app.test_request_context('/api/route', method='POST'):
                router.record_route_analytics_event(
                    'route_created',
                    {
                        'route_type': 'dynamic',
                        'region': 'boulder',
                        'total_length_meters': 4828.0,
                        'waypoint_count': 2,
                    },
                    source='web',
                )

        metrics = client.get('/internal/metrics')
        self.assertEqual(metrics.status_code, 200)
        self.assertIn(
            b'colorado_bike_map_place_searches_total{auth_mode="guest",outcome="empty",source="other",target="other"}',
            metrics.data,
        )
        self.assertIn(
            b'colorado_bike_map_analytics_events_total{auth_mode="guest",event_type="official_route_selected",route_type="b180",source="ios"}',
            metrics.data,
        )
        self.assertIn(
            b'colorado_bike_map_analytics_events_total{auth_mode="guest",event_type="route_rendered",route_type="other",source="web"}',
            metrics.data,
        )
        self.assertIn(
            b'colorado_bike_map_route_distance_meters_count{region="boulder",route_type="dynamic"}',
            metrics.data,
        )
        self.assertIn(
            b'colorado_bike_map_route_waypoints_count{region="boulder"}',
            metrics.data,
        )
        self.assertNotIn(b'1234 Secret Home Address', metrics.data)
        self.assertNotIn(b'Sensitive Start', metrics.data)
        self.assertNotIn(b'untrusted-target-value', metrics.data)
        self.assertNotIn(b'untrusted-client-name', metrics.data)
        self.assertNotIn(b'injected-route-type', metrics.data)

    def test_graph_build_pipeline_metrics_record_cache_hit_full_build_and_error(self):
        client = router.app.test_client()

        class FakeGraph:
            def number_of_nodes(self):
                return 1234

            def number_of_edges(self):
                return 5678

        # 1. Cache-hit build on front_range
        router.mark_graph_build_started('front_range')
        in_progress = client.get('/internal/metrics')
        self.assertEqual(in_progress.status_code, 200)
        self.assertIn(b'colorado_bike_map_graph_building{region="front_range"} 1.0', in_progress.data)

        with router.graph_build_lock:
            router.graph_build_statuses['front_range'].update({
                'source': 'cache',
                'cache_hit': True,
            })
        router.mark_graph_build_ready('front_range', FakeGraph())

        metrics_ready = client.get('/internal/metrics')
        self.assertEqual(metrics_ready.status_code, 200)
        self.assertIn(b'colorado_bike_map_graph_building{region="front_range"} 0.0', metrics_ready.data)
        self.assertIn(
            b'colorado_bike_map_graph_builds_total{engine="python",outcome="success",region="front_range",source="cache"}',
            metrics_ready.data,
        )
        self.assertIn(
            b'colorado_bike_map_graph_build_duration_seconds_count{engine="python",outcome="success",region="front_range",source="cache"}',
            metrics_ready.data,
        )
        self.assertIn(b'colorado_bike_map_graph_build_cache_hit{region="front_range"} 1.0', metrics_ready.data)
        self.assertIn(b'colorado_bike_map_graph_nodes{region="front_range"} 1234.0', metrics_ready.data)
        self.assertIn(b'colorado_bike_map_graph_edges{region="front_range"} 5678.0', metrics_ready.data)
        self.assertIn(b'colorado_bike_map_graph_last_build_duration_seconds{region="front_range"}', metrics_ready.data)
        self.assertIn(b'colorado_bike_map_graph_last_build_timestamp_seconds{region="front_range"}', metrics_ready.data)

        # 2. Failed build with untrusted region/engine/source gets bounded labels
        router.mark_graph_build_started('untrusted-region-xyz')
        router.mark_graph_build_error(
            'untrusted-region-xyz',
            RuntimeError('boom'),
            engine='untrusted-engine',
            source='untrusted-source',
        )
        metrics_err = client.get('/internal/metrics')
        self.assertEqual(metrics_err.status_code, 200)
        self.assertIn(
            b'colorado_bike_map_graph_builds_total{engine="unknown",outcome="error",region="other",source="unknown"}',
            metrics_err.data,
        )
        self.assertNotIn(b'untrusted-region-xyz', metrics_err.data)
        self.assertNotIn(b'untrusted-engine', metrics_err.data)
        self.assertNotIn(b'untrusted-source', metrics_err.data)


class InternalAnalyticsSummaryTests(unittest.TestCase):
    VALID_TOKEN = 'test-grafana-analytics-summary-token-9876543210'

    def test_fails_closed_when_token_unconfigured_or_too_short(self):
        client = router.app.test_client()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ANALYTICS_SUMMARY_TOKEN', None)
            os.environ.pop('ANALYTICS_SUMMARY_TOKEN_FILE', None)
            resp = client.get('/internal/analytics-summary')
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.headers.get('Cache-Control'), 'no-store')
            self.assertEqual(resp.headers.get('X-Robots-Tag'), 'noindex')
            self.assertIsNone(resp.headers.get('Access-Control-Allow-Origin'))

        with patch.dict(os.environ, {'ANALYTICS_SUMMARY_TOKEN': 'too-short'}, clear=False):
            os.environ.pop('ANALYTICS_SUMMARY_TOKEN_FILE', None)
            resp = client.get(
                '/internal/analytics-summary',
                headers={'Authorization': 'Bearer too-short'},
            )
            self.assertEqual(resp.status_code, 503)

    def test_rejects_missing_wrong_non_bearer_and_query_string_tokens(self):
        client = router.app.test_client()
        with patch.dict(os.environ, {'ANALYTICS_SUMMARY_TOKEN': self.VALID_TOKEN}, clear=False):
            os.environ.pop('ANALYTICS_SUMMARY_TOKEN_FILE', None)

            r_missing = client.get('/internal/analytics-summary')
            self.assertEqual(r_missing.status_code, 401)
            self.assertEqual(r_missing.headers.get('WWW-Authenticate'), 'Bearer')

            r_wrong = client.get(
                '/internal/analytics-summary',
                headers={'Authorization': 'Bearer wrong-token-0000000000000000'},
            )
            self.assertEqual(r_wrong.status_code, 401)

            r_basic = client.get(
                '/internal/analytics-summary',
                headers={'Authorization': f'Basic {self.VALID_TOKEN}'},
            )
            self.assertEqual(r_basic.status_code, 401)

            # Query-string tokens must never be accepted.
            r_query = client.get(f'/internal/analytics-summary?token={self.VALID_TOKEN}')
            self.assertEqual(r_query.status_code, 401)

    def test_rejects_invalid_query_filters(self):
        client = router.app.test_client()
        headers = {'Authorization': f'Bearer {self.VALID_TOKEN}'}
        with patch.dict(os.environ, {'ANALYTICS_SUMMARY_TOKEN': self.VALID_TOKEN}, clear=False):
            os.environ.pop('ANALYTICS_SUMMARY_TOKEN_FILE', None)
            self.assertEqual(client.get('/internal/analytics-summary?region=mars', headers=headers).status_code, 400)
            self.assertEqual(client.get('/internal/analytics-summary?source=curl', headers=headers).status_code, 400)
            self.assertEqual(client.get('/internal/analytics-summary?section=users', headers=headers).status_code, 400)

    def test_loads_token_from_file_aggregates_product_data_and_strips_pii(self):
        client = router.app.test_client()
        sample_route_events = [
            {
                'id': 'ev1',
                'event_type': 'route_created',
                'route_type': 'dynamic',
                'source': 'web',
                'start_lat': 40.0150,
                'start_lon': -105.2705,
                'end_lat': 39.9985,
                'end_lon': -105.2815,
                'waypoint_count': 1,
                'total_length_meters': 4828.032,  # 3.0 mi
                'segment_count': 42,
                'metadata': {'region': 'boulder'},
                'occurred_at': '2026-12-15 18:00:00.000Z',
                'user': 'secret-user-id-123',
                'guest_owner_hash': 'secret-guest-hash-abc',
                'client_session_id': 'secret-session-xyz',
                'client_event_id': 'evt-join-1',
            },
            {
                'id': 'ev2',
                'event_type': 'route_rendered',
                'route_type': 'dynamic',
                'source': 'web',
                'start_point_name': 'Pearl Street Mall',
                'end_point_name': 'Chautauqua Park',
                'metadata': {'region': 'boulder'},
                'occurred_at': '2026-12-15 18:00:01.000Z',
                'client_event_id': 'evt-join-1',
            },
            {
                'id': 'ev3',
                'event_type': 'route_created',
                'route_type': 'b180',
                'source': 'ios',
                'start_lat': 39.9205,
                'start_lon': -105.0867,
                'end_lat': 39.9340,
                'end_lon': -105.0510,
                'start_point_name': 'Broomfield Commons',
                'end_point_name': 'Broomfield Commons',
                'waypoint_count': 0,
                'total_length_meters': 16093.44,  # 10.0 mi
                'segment_count': 110,
                'metadata': {'region': 'broomfield'},
                'occurred_at': '2026-12-15 17:00:00.000Z',
                'guest_owner_hash': 'another-secret-hash',
            },
        ]
        sample_search_events = [
            {
                'id': 's1',
                'source': 'web',
                'query': 'Chautauqua',
                'normalized_query': 'chautauqua',
                'result_count': 3,
                'selected_place_name': 'Chautauqua Park',
                'occurred_at': '2026-12-15 17:55:00.000Z',
                'user': 'secret-user-id-123',
            },
            {
                'id': 's2',
                'source': 'ios',
                'query': 'Nonexistent Trail',
                'normalized_query': 'nonexistent trail',
                'result_count': 0,
                'occurred_at': '2026-12-15 17:50:00.000Z',
            },
        ]
        sample_nav_routes = [
            {
                'id': 'nav1',
                'status': 'completed',
                'region': 'boulder',
                'device_type': 'ios',
                'start_lat': 40.0150,
                'start_lon': -105.2705,
                'end_lat': 39.9985,
                'end_lon': -105.2815,
                'start_point_name': 'Pearl Street Mall',
                'end_point_name': 'Chautauqua Park',
                'total_length_meters': 4828.032,
                'actual_distance_meters': 5000.0,
                'display_distance_meters': 5000.0,
                'display_duration_seconds': 1200.0,
                'started_at': '2026-12-15 18:05:00.000Z',
                'ended_at': '2026-12-15 18:25:00.000Z',
                'user': 'secret-user-id-123',
                'route_geojson': {'type': 'FeatureCollection', 'features': []},
            }
        ]

        def fake_fetch(_pb_url, collection, _date_field, _start_dt, _end_dt):
            if collection == 'route_analytics_events':
                return sample_route_events
            if collection == 'place_search_events':
                return sample_search_events
            if collection == 'navigation_routes':
                return sample_nav_routes
            return []

        with tempfile.NamedTemporaryFile('w', delete=False, encoding='utf-8') as token_file:
            token_file.write(self.VALID_TOKEN + '\n')
            token_path = token_file.name

        try:
            with patch.dict(os.environ, {'ANALYTICS_SUMMARY_TOKEN_FILE': token_path}, clear=False):
                os.environ.pop('ANALYTICS_SUMMARY_TOKEN', None)
                with patch.object(router, 'fetch_pocketbase_window_records', side_effect=fake_fetch):
                    resp = client.get(
                        '/internal/analytics-summary?hours=24',
                        headers={'Authorization': f'Bearer {self.VALID_TOKEN}'},
                    )
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.headers.get('Cache-Control'), 'no-store')
                    data = resp.get_json()

                    # Core product aggregates
                    self.assertEqual(data['summary']['routes_created'], 2)
                    self.assertEqual(data['summary']['routes_rendered'], 1)
                    self.assertEqual(data['summary']['place_searches'], 2)
                    self.assertEqual(data['summary']['place_selections'], 1)
                    self.assertEqual(data['summary']['distance_miles']['sum'], 13.0)
                    self.assertEqual(data['summary']['distance_miles']['avg'], 6.5)
                    self.assertEqual(data['summary']['navigated_routes']['completed_count'], 1)

                    # Name enrichment via client_event_id works without double counting
                    od_starts = {row['start_name'] for row in data['top_od_pairs']}
                    self.assertIn('Pearl Street Mall', od_starts)
                    self.assertIn('Broomfield Commons', od_starts)
                    self.assertEqual(len(data['recent_routes']), 2)
                    self.assertTrue(len(data['map_points']) >= 4)

                    # Section projection works cleanly for Grafana panels
                    sec_resp = client.get(
                        '/internal/analytics-summary?hours=24&section=top_searches',
                        headers={'Authorization': f'Bearer {self.VALID_TOKEN}'},
                    )
                    self.assertEqual(sec_resp.status_code, 200)
                    self.assertEqual(len(sec_resp.get_json()), 2)

                    # Zero PII or secrets anywhere in serialized payload
                    raw_text = json.dumps(data)
                    for forbidden in (
                        'secret-user-id-123',
                        'secret-guest-hash-abc',
                        'another-secret-hash',
                        'secret-session-xyz',
                        'evt-join-1',
                        self.VALID_TOKEN,
                        'route_geojson',
                    ):
                        self.assertNotIn(forbidden, raw_text)
        finally:
            os.unlink(token_path)


if __name__ == '__main__':
    unittest.main()
