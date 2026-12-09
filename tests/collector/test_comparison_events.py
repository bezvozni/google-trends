"""Joint Explore parsing against sanitized live widget metadata."""

import copy
import json
import unittest
from unittest.mock import Mock

import requests

from tests.paths import fixture
from trends.google.google_response import GoogleResponseError
from trends.google.trends_api import comparison_events


class ComparisonEventsTests(unittest.TestCase):
    def setUp(self):
        self.metadata = json.loads(fixture('collector', 'explore-metadata.json').read_text(encoding='utf-8'))
        self.terms = self.metadata['terms']
        self.window = self.metadata['window']
        self.explore = {'widgets': self.metadata['widgets']}
        self.timeline = {
            'default': {
                'timelineData': [
                    {'time': str(1763856000 + i * 604800), 'value': [50, 10, 20, 30, 40]} for i in range(5)
                ]
            }
        }

    def response(self, value):
        return Mock(text=")]}',\n" + json.dumps(value))

    def events(self, http, parents=None):
        return comparison_events(http, self.terms, self.window, 'US', self.terms if parents is None else parents)

    def test_live_metadata_maps_shuffled_widgets_to_all_five_exact_parents(self):
        self.explore['widgets'].reverse()
        http = Mock()
        replies = [{'default': {'rankedList': [{'rankedKeyword': [{'query': term}]}, {}]}} for term in self.terms]
        http.get.side_effect = [
            Mock(text=''),
            self.response(self.explore),
            self.response(self.timeline),
            *(self.response(p) for p in replies),
        ]
        data = list(self.events(http))
        self.assertEqual(data[0][0], 'timeline')
        self.assertEqual(list(data[0][2].columns), [*self.terms, 'isPartial'])
        self.assertEqual([parent for kind, parent, payload in data[1:]], self.terms)
        self.assertEqual(http.get.call_count, 8)
        calls = http.get.call_args_list
        self.assertTrue(calls[1].args[0].endswith('/api/explore'))
        for term, call in zip(self.terms, calls[3:], strict=False):
            request = json.loads(call.kwargs['params']['req'])
            self.assertEqual(request['restriction']['complexKeywordsRestriction']['keyword'][0]['value'], term)
        self.assertTrue(calls[2].args[0].endswith('/widgetdata/multiline'))

    def test_skips_cached_parent_and_stops_at_429_after_yielding_timeline(self):
        failure = requests.Response()
        failure.status_code = 429
        failure._content = b'rate limited'
        http = Mock()
        http.get.side_effect = [Mock(text=''), self.response(self.explore), self.response(self.timeline), failure]
        stream = self.events(http, self.terms[1:])
        self.assertEqual(next(stream)[0], 'timeline')
        with self.assertRaises(requests.HTTPError):
            next(stream)
        self.assertEqual(http.get.call_count, 4)
        request = json.loads(http.get.call_args.kwargs['params']['req'])
        self.assertEqual(request['restriction']['complexKeywordsRestriction']['keyword'][0]['value'], self.terms[1])

    def test_ambiguous_parent_is_rejected_without_assigning_by_widget_order(self):
        self.explore['widgets'].append(copy.deepcopy(self.explore['widgets'][1]))
        http = Mock()
        http.get.side_effect = [Mock(text=''), self.response(self.explore), self.response(self.timeline)]
        stream = self.events(http)
        next(stream)
        with self.assertRaisesRegex(GoogleResponseError, 'ambiguous_related_parent'):
            next(stream)
        self.assertEqual(http.get.call_count, 3)

    def test_related_quota_or_missing_widget_stops_before_widgetdata(self):
        def related_widget(widgets, term):
            return next(
                w
                for w in widgets
                if str(w.get('id', '')).startswith('RELATED_QUERIES')
                and w['request']
                .get('restriction', {})
                .get('complexKeywordsRestriction', {})
                .get('keyword', [{}])[0]
                .get('value')
                == term
            )

        parent = self.terms[0]
        missing = copy.deepcopy(self.explore)
        missing['widgets'].remove(related_widget(missing['widgets'], parent))
        quota = copy.deepcopy(self.explore)
        related_widget(quota['widgets'], parent)['request']['userConfig'] = {'userType': 'USER_TYPE_EMBED_OVER_QUOTA'}
        tokenless = copy.deepcopy(self.explore)
        del related_widget(tokenless['widgets'], parent)['token']
        for explore, reason in (
            (missing, 'invalid_comparison_widget'),
            (quota, 'embed_quota'),
            (tokenless, 'invalid_comparison_widget'),
        ):
            with self.subTest(reason=reason):
                http = Mock()
                http.get.side_effect = [Mock(text=''), self.response(explore), self.response(self.timeline)]
                stream = self.events(http, [parent])
                self.assertEqual(next(stream)[0], 'timeline')
                with self.assertRaisesRegex(GoogleResponseError, reason):
                    next(stream)
                self.assertEqual(http.get.call_count, 3)

    def test_explore_429_stops_before_any_widget(self):
        failure = requests.Response()
        failure.status_code = 429
        failure._content = b'rate limited'
        http = Mock()
        http.get.side_effect = [Mock(text=''), failure]
        with self.assertRaises(requests.HTTPError):
            next(self.events(http))
        self.assertEqual(http.get.call_count, 2)


if __name__ == '__main__':
    unittest.main()
