import copy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import requests
from google_response import GoogleResponseError
from trends_api import fetch_related_queries, fetch_timeline, parse_timeline, protected_json
from tests.paths import fixture


class TimelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.live = json.loads(fixture('collector', 'api-live-response.json').read_text(encoding='utf-8'))

    def test_real_proxy_response(self):
        frame = parse_timeline(self.live, ['vpn', 'proxy'])
        self.assertEqual(len(frame), 53)
        self.assertEqual(len(frame.loc[~frame.isPartial]), 52)
        self.assertTrue(frame[['vpn', 'proxy']].ge(0).all().all())
        self.assertTrue(frame[['vpn', 'proxy']].le(100).all().all())

    def test_mismatched_query_count(self):
        with self.assertRaises(ValueError):
            parse_timeline(self.live, ['vpn'])

    def test_corrupt_indices_fail(self):
        bad = copy.deepcopy(self.live)
        bad['default']['timelineData'][0]['value'][0] = 101
        with self.assertRaises(ValueError):
            parse_timeline(bad, ['vpn', 'proxy'])

    def test_xssi_prefix(self):
        response = Mock(text=")]}'\n" + json.dumps(self.live))
        self.assertEqual(protected_json(response), self.live)

    def test_trendspy_uses_only_supplied_session_for_timeline(self):
        with patch('trendspy.client.requests.session') as native:
            http = Mock()
            widget_request = {'time': 'today 12-m'}
            widget = {'type': 'fe_line_chart', 'request': widget_request, 'token': 'fixture'}
            embed = f"<script>JSON.parse('{json.dumps(widget)}')</script>"
            http.get.side_effect = [Mock(text=''), Mock(text=embed),
                                    Mock(status_code=200, text=")]}',\n"+json.dumps(self.live, indent=2)+'\n')]
            frame = fetch_timeline(http, ['vpn', 'proxy'], '2025-11-22 2026-11-22', 'US')
            self.assertEqual(len(frame), 53)
            native.assert_not_called()
            warm, explore_call, result_call = http.get.call_args_list
            self.assertEqual(warm.args[0], 'https://trends.google.com/trends/')
            self.assertTrue(explore_call.args[0].endswith('/embed/explore/TIMESERIES'))
            self.assertEqual(json.loads(explore_call.kwargs['params']['req'])['comparisonItem'], [
                {'keyword': term, 'time': '2025-11-22 2026-11-22', 'geo': 'US'}
                for term in ['vpn', 'proxy']
            ])
            self.assertTrue(result_call.args[0].endswith('/widgetdata/multiline'))
            self.assertEqual(result_call.kwargs['params']['token'], 'fixture')
            self.assertEqual(json.loads(result_call.kwargs['params']['req']), widget_request)

    def test_related_uses_site_explore_widget_and_same_session(self):
        related = {'default': {'rankedList': [{}, {}]}}
        widget_request = {'restriction': {'geo': 'US'}, 'userConfig': {'userType': 'USER_TYPE_LEGIT_USER'}}
        widgets = {'widgets': [
            {'id': 'RELATED_TOPICS', 'request': {}, 'token': 'wrong'},
            {'id': 'RELATED_QUERIES_0', 'request': widget_request, 'token': 'fixture'},
        ]}
        http = Mock()
        http.get.side_effect = [
            Mock(text=''), Mock(text=")]}',\n"+json.dumps(widgets)),
            Mock(text=")]}',\n"+json.dumps(related)),
        ]
        self.assertEqual(fetch_related_queries(http, 'vpn', 'today 12-m', 'US'), related)
        warm, explore, result = http.get.call_args_list
        self.assertTrue(warm.args[0].endswith('/trends/'))
        self.assertTrue(explore.args[0].endswith('/api/explore'))
        self.assertEqual(json.loads(explore.kwargs['params']['req'])['comparisonItem'], [
            {'keyword': 'vpn', 'time': 'today 12-m', 'geo': 'US'}
        ])
        self.assertTrue(result.args[0].endswith('/widgetdata/relatedsearches'))
        self.assertEqual(result.kwargs['params']['token'], 'fixture')
        self.assertEqual(json.loads(result.kwargs['params']['req']), widget_request)

    def test_related_quota_or_missing_widget_stops_before_widgetdata(self):
        valid = {'id': 'RELATED_QUERIES', 'token': 'fixture'}
        for widgets, reason in [
            ([], 'invalid_related_widget'),
            ([{**valid, 'request': {'userConfig': {'userType': 'USER_TYPE_EMBED_OVER_QUOTA'}}}], 'embed_quota'),
            ([{'id': 'RELATED_QUERIES', 'request': {}}], 'invalid_related_widget'),
        ]:
            with self.subTest(reason=reason):
                http = Mock()
                http.get.side_effect = [Mock(text=''), Mock(text=json.dumps({'widgets': widgets}))]
                with self.assertRaisesRegex(GoogleResponseError, reason):
                    fetch_related_queries(http, 'vpn', 'today 12-m', 'US')
                self.assertEqual(http.get.call_count, 2)

    def test_related_explore_429_stops_without_alternate_path(self):
        response = requests.Response()
        response.status_code = 429
        response._content = b'rate limited'
        http = Mock()
        http.get.side_effect = [Mock(text=''), response]
        with self.assertRaises(requests.HTTPError):
            fetch_related_queries(http, 'vpn', 'today 12-m', 'US')
        self.assertEqual(http.get.call_count, 2)

    def test_rate_limit_stops_sequence(self):
        response = requests.Response()
        response.status_code = 429
        response._content = b'rate limited'
        http = Mock()
        http.get.return_value = response
        with self.assertRaises(requests.HTTPError):
            fetch_timeline(http, ['vpn'], 'today 12-m', '')
        self.assertEqual(http.get.call_count, 1)


if __name__ == '__main__':
    unittest.main()
