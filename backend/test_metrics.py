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
        self.assertNotIn(b'1234 Secret Home Address', metrics.data)
        self.assertNotIn(b'Sensitive Start', metrics.data)
        self.assertNotIn(b'untrusted-target-value', metrics.data)
        self.assertNotIn(b'untrusted-client-name', metrics.data)
        self.assertNotIn(b'injected-route-type', metrics.data)


if __name__ == '__main__':
    unittest.main()
