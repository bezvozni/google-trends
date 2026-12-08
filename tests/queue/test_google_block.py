"""Google's refusal that reaches us as a page (403/429) is not the query's fault (issue #68, ADR-0018)."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from trends.collector import graph_queue, weights
from trends.collector import queue_worker as q
from trends.google import gateway_client
from trends.google.gateway_client import GatewayError, HTTPStatusError, Page

SORRY = (
    '<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8"/>'
    '<title>Sorry...</title></head><body>Our systems have detected unusual traffic from your '
    'computer network. This page checks to see if it\'s really you sending the requests, '
    'and not a robot.</body></html>'
)


def refusal(status=403):
    """What check_response raises for Google's "Sorry..." page delivered by the gateway."""
    return HTTPStatusError(
        Page(
            {
                'status': status,
                'url': 'https://suggestqueries.google.com/complete/search',
                'text': SORRY,
                'route': 'tor-test',
            }
        )
    )


class BlockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(tmp.cleanup)
        self.db = q.connect(Path(tmp.name) / 'test.sqlite')
        self.addCleanup(self.db.close)
        patcher = patch.object(gateway_client, 'worker_key', gateway_client.StickyKey())
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.db:
            q.enqueue(self.db, ['ai video'])

    def until(self):
        return self.db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()[0]

    def test_only_googles_403_and_429_pages_count(self):
        self.assertTrue(gateway_client.google_blocked(refusal(403)))
        self.assertTrue(gateway_client.google_blocked(refusal(429)))
        for other in (refusal(404), refusal(500), GatewayError(503, 'rate_limited'), ValueError('bad json')):
            with self.subTest(other=repr(other)):
                self.assertFalse(gateway_client.google_blocked(other))

    def test_suggestions_keep_attempts_and_every_slot_waits(self):
        def blocked(term):
            raise refusal(403)

        with patch.object(q.time, 'time', return_value=1000):
            self.assertEqual(graph_queue.step(self.db, q, blocked), 'no_route')
            self.assertEqual(q.pause_reason(self.db), 'google blocked (HTTP 403)')
        self.assertEqual(
            tuple(self.db.execute("SELECT state,ready_at,attempts FROM discovery WHERE term='ai video'").fetchone()),
            ('pending', 0, 0),
        )
        self.assertEqual(self.until(), 1060)
        with patch.object(q.time, 'time', return_value=1059):
            self.assertFalse(q.gateway_ready(self.db))

    def test_refusals_in_a_row_wait_longer_until_a_saved_turn(self):
        waits = []
        for _ in range(8):
            with patch.object(q.time, 'time', return_value=1000):
                q.end_gateway_pause(self.db)
                kind, status, until = q.gateway_failure(self.db, refusal(429))
            self.assertEqual((kind, status), ('unavailable', 'google_blocked'))
            waits.append(until - 1000)
        self.assertEqual(waits, [60, 120, 240, 480, 960, 1800, 1800, 1800])
        q.clear_block(self.db)
        q.end_gateway_pause(self.db)
        with patch.object(q.time, 'time', return_value=1000):
            self.assertEqual(q.gateway_failure(self.db, refusal(403))[2], 1060)

    def test_refusal_rotates_the_workers_key(self):
        first = gateway_client.worker_key.session().key
        q.gateway_failure(self.db, refusal(403))
        self.assertNotEqual(gateway_client.worker_key.session().key, first)

    def test_comparison_keeps_attempts_and_its_place(self):
        with (
            patch('trends.google.trends_api.comparison_events', side_effect=refusal(429)),
            patch.object(weights.time, 'time', return_value=1000),
            patch.object(q.time, 'time', return_value=1000),
        ):
            phase = weights.step(self.db, q, session=SimpleNamespace(route='r'))
        self.assertEqual(phase, 'no_route')
        self.assertEqual(self.db.execute('SELECT count(*) FROM weight_retry').fetchone()[0], 0)
        self.assertEqual(
            self.db.execute("SELECT attempts,ready FROM related_job WHERE term='ai video'").fetchone()[0], 0
        )
        self.assertEqual(self.until(), 1060)

    def test_refusal_after_a_saved_timeline_charges_the_related_parent_nothing(self):
        frame = pd.DataFrame({'vpn': [50] * 5, 'ai video': [25] * 5, 'isPartial': [False] * 5})

        def events(*args, **kwargs):
            yield 'timeline', None, frame
            raise refusal(403)

        with (
            patch('trends.google.trends_api.comparison_events', side_effect=events),
            patch.object(weights.time, 'time', return_value=1000),
            patch.object(q.time, 'time', return_value=1000),
        ):
            phase = weights.step(self.db, q, session=SimpleNamespace(route='r'))
        self.assertEqual(phase, 'saved')
        self.assertEqual(self.db.execute("SELECT attempts FROM related_job WHERE term='ai video'").fetchone()[0], 0)
        self.assertEqual(self.until(), 1060)


class SavedTurnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        (self.state / 'seeds.txt').write_text('vpn\n', encoding='utf-8')
        for patcher in (
            patch.object(q, 'STATE', self.state),
            patch.object(gateway_client, 'worker_key', gateway_client.StickyKey()),
            patch.object(gateway_client, 'CASES', None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(q.use_slot, 0)
        self.addCleanup(self.close_log)

    def close_log(self):
        for handler in list(q._log.handlers):
            q._log.removeHandler(handler)
            handler.close()

    def streak(self, phase):
        db = q.connect(self.state / 'trends.sqlite')
        try:
            q.block_pause(db)
        finally:
            db.close()
        with (
            patch.object(weights, 'step', lambda *a, **k: phase),
            patch.object(graph_queue, 'step', lambda *a, **k: phase),
            patch('sys.argv', ['queue_worker', '--once']),
        ):
            q.main()
        db = q.connect(self.state / 'trends.sqlite')
        try:
            row = db.execute("SELECT value FROM setting WHERE key='google_block_streak'").fetchone()
            return None if row is None else tuple(row)
        finally:
            db.close()

    def test_a_saved_turn_clears_the_streak(self):
        self.assertIsNone(self.streak('saved'))

    def test_a_turn_without_a_google_answer_keeps_it(self):
        self.assertEqual(self.streak('no_route'), ('1',))


if __name__ == '__main__':
    unittest.main()
