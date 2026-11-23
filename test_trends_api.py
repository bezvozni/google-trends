import copy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

import requests
from trends_api import fetch_timeline, parse_timeline, protected_json


class TimelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.live = json.loads((Path(__file__).parent / 'recovery/api-live-response.json').read_text(encoding='utf-8'))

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
