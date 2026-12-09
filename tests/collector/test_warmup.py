"""The warmup page is loaded once per sticky gateway key, not on every comparison (issue #69)."""

import json
import unittest
from unittest.mock import Mock, patch

from tests.paths import fixture
from trends.google import trends_api

WARMUP = 'https://trends.google.com/trends/'


class WarmupTests(unittest.TestCase):
    def setUp(self):
        metadata = json.loads(fixture('collector', 'explore-metadata.json').read_text(encoding='utf-8'))
        self.terms, self.window = metadata['terms'], metadata['window']
        self.explore = {'widgets': metadata['widgets']}
        self.timeline = {
            'default': {
                'timelineData': [
                    {'time': str(1763856000 + i * 604800), 'value': [50, 10, 20, 30, 40]} for i in range(5)
                ]
            }
        }
        patcher = patch.object(trends_api, 'WARMED', set())
        patcher.start()
        self.addCleanup(patcher.stop)

    def page(self, value, replaced=False):
        return Mock(text=")]}',\n" + json.dumps(value), replaced=replaced)

    def comparison(self, http, *pages):
        http.get.side_effect = list(pages)
        list(trends_api.comparison_events(http, self.terms, self.window, 'US', [], timeline=True))
        return [call.args[0] for call in http.get.call_args_list]

    def http(self, key):
        return Mock(key=key)

    def test_one_warmup_per_sticky_key(self):
        first = self.comparison(self.http('k1'), Mock(text=''), self.page(self.explore), self.page(self.timeline))
        self.assertEqual(first[0], WARMUP)
        second = self.comparison(self.http('k1'), self.page(self.explore), self.page(self.timeline))
        self.assertNotIn(WARMUP, second)
        self.assertEqual(len(second), 2)
        # A new key (rotated, or another slot) has a new session: it is warmed.
        third = self.comparison(self.http('k2'), Mock(text=''), self.page(self.explore), self.page(self.timeline))
        self.assertEqual(third[0], WARMUP)

    def test_request_without_a_key_is_always_warmed(self):
        for _ in range(2):
            urls = self.comparison(self.http(None), Mock(text=''), self.page(self.explore), self.page(self.timeline))
            self.assertEqual(urls[0], WARMUP)

    def test_replaced_session_is_warmed_again(self):
        self.comparison(self.http('k1'), Mock(text=''), self.page(self.explore), self.page(self.timeline))
        # The gateway moved k1 to another session at Explore: the chain restarts with the warmup.
        urls = self.comparison(
            self.http('k1'),
            self.page(self.explore, replaced=True),
            Mock(text=''),
            self.page(self.explore),
            self.page(self.timeline),
        )
        self.assertEqual(urls[1], WARMUP)
        self.assertEqual(urls.count(WARMUP), 1)
        # Warmed again, so the next comparison on k1 skips it.
        urls = self.comparison(self.http('k1'), self.page(self.explore), self.page(self.timeline))
        self.assertNotIn(WARMUP, urls)

    def test_failed_warmup_is_not_remembered(self):
        failing = Mock(text='', status_code=429)
        failing.raise_for_status.side_effect = RuntimeError('HTTP 429')
        with self.assertRaises(RuntimeError):
            self.comparison(self.http('k1'), failing)
        urls = self.comparison(self.http('k1'), Mock(text=''), self.page(self.explore), self.page(self.timeline))
        self.assertEqual(urls[0], WARMUP)


if __name__ == '__main__':
    unittest.main()
