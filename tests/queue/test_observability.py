"""OpenTelemetry of the worker (issue #78, ADR-0022): spans, attributes, outcomes and metrics.

Recorded in memory (tests/otel_memory.py); nothing is sent.
"""

import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from opentelemetry.trace import StatusCode

from tests.otel_memory import Recorded
from trends.collector import graph_queue, observability, weights
from trends.collector import queue_worker as q
from trends.google import gateway_client
from trends.google.gateway_client import GatewayError

# Issue #23: boundaries in seconds, not the SDK's defaults for milliseconds.
SECONDS = (0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128)


class TurnTests(unittest.TestCase):
    """One span per turn and one per wait, with the turn's kind, phase and outcome."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        (self.state / 'seeds.txt').write_text('vpn\n', encoding='utf-8')
        for patcher in (
            patch.object(q, 'STATE', self.state),
            patch.object(q, 'TURN_INTERVAL', 30),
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

    def run_main(self, phases, turns):
        phases, sleeps = list(phases), []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= turns:
                raise KeyboardInterrupt

        with (
            patch.object(weights, 'step', lambda *a, **k: phases.pop(0)),
            patch.object(graph_queue, 'step', lambda *a, **k: phases.pop(0)),
            patch.object(q.time, 'sleep', sleep),
            patch('sys.argv', ['queue_worker']),
        ):
            try:
                q.main()
            except KeyboardInterrupt:
                pass

    def test_turn_and_pace_wait_spans_and_metrics(self):
        seen = Recorded()
        self.run_main(['saved', 'error'], turns=2)
        turns = seen.spans('take turn')
        self.assertEqual(
            [
                (s.attributes['trends.turn.kind'], s.attributes['trends.turn.phase'], s.attributes['trends.outcome'])
                for s in turns
            ],
            [('weights', 'saved', 'done'), ('weights_related', 'error', 'failed')],
        )
        self.assertTrue(all(s.parent is None for s in turns))
        waits = seen.spans('wait pace')
        self.assertEqual(len(waits), 2)
        self.assertEqual(waits[0].attributes['trends.wait.reason'], 'pace')
        self.assertGreater(waits[0].attributes['trends.wait.seconds'], 25)
        self.assertEqual(
            seen.points('trends.turns'),
            {
                (('trends.outcome', 'done'), ('trends.turn.kind', 'weights')): 1,
                (('trends.outcome', 'failed'), ('trends.turn.kind', 'weights_related')): 1,
            },
        )
        self.assertEqual(seen.points('trends.waits'), {(('trends.wait.reason', 'pace'),): 2})

    def test_turn_duration_buckets_are_seconds(self):
        seen = Recorded()
        self.run_main(['saved'], turns=1)
        self.assertEqual(seen.bounds('trends.turn.duration'), {SECONDS})

    def test_only_notable_lines_are_marked_for_loki(self):
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        q._log.addHandler(handler)
        self.addCleanup(q._log.removeHandler, handler)
        self.run_main(['saved', 'error'], turns=2)
        notable = [r.getMessage() for r in records if getattr(r, 'notable', False)]
        # Start and exit only: turns and waits are spans, not log lines in Loki.
        self.assertEqual(len(notable), 2)
        self.assertTrue(notable[0].startswith('queue started (slot 0'))
        self.assertEqual(notable[1], 'queue exiting: KeyboardInterrupt()')
        self.assertTrue(any(r.getMessage().startswith('turn 1 saved') for r in records))

    def test_failed_setup_keeps_the_worker_going(self):
        def broken(*args):
            raise ImportError('no exporter')

        with patch.object(observability, 'setup', broken):
            self.run_main(['saved'], turns=1)
        log = (self.state / 'worker.log').read_text(encoding='utf-8')
        self.assertIn("OpenTelemetry is off: ImportError('no exporter')", log)
        self.assertIn('turn 1 saved', log)

    def test_crashed_step_is_an_error_span(self):
        seen = Recorded()

        def crash(*args, **kwargs):
            raise RuntimeError('boom')

        with (
            patch.object(weights, 'step', crash),
            patch.object(q.time, 'sleep', side_effect=KeyboardInterrupt),
            patch('sys.argv', ['queue_worker']),
        ):
            with self.assertRaises(KeyboardInterrupt):
                q.main()
        (turn,) = seen.spans('take turn')
        self.assertEqual(turn.status.status_code, StatusCode.ERROR)
        self.assertEqual(turn.attributes['error.type'], 'RuntimeError')
        self.assertEqual(turn.attributes['trends.outcome'], 'failed')
        self.assertEqual([event.name for event in turn.events], ['exception'])
        (crash_wait,) = seen.spans('wait crash_backoff')
        self.assertEqual(crash_wait.attributes['trends.wait.seconds'], 20)


class ComparisonTests(unittest.TestCase):
    """weights.step: span `compare terms` with its saves and the query metrics."""

    def setUp(self):
        self.db = q.connect(Path(':memory:'))
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            q.enqueue(self.db, ['one', 'two'])

    def run_batch(self, events=(), error=None):
        session = SimpleNamespace(route='tor')
        with patch('trends.google.trends_api.comparison_events', return_value=iter(events), side_effect=error):
            return weights.step(self.db, q, session=session)

    def test_saved_comparison(self):
        seen = Recorded()
        frame = pd.DataFrame({'vpn': [50] * 5, 'one': [25] * 5, 'two': [0] * 5, 'isPartial': [False] * 5})
        self.assertEqual(self.run_batch([('timeline', None, frame)]), 'saved')
        (compare,) = seen.spans('compare terms')
        (save,) = seen.spans('save timeline')
        self.assertEqual(save.parent.span_id, compare.context.span_id)
        self.assertEqual(compare.attributes['trends.anchor'], 'vpn')
        self.assertEqual(tuple(compare.attributes['trends.terms']), ('vpn', 'one', 'two'))
        self.assertEqual(compare.attributes['trends.provider'], 'tor')
        self.assertEqual(compare.attributes['trends.outcome'], 'done')
        self.assertEqual(compare.attributes['trends.weights.saved'], 1)
        self.assertEqual((save.attributes['trends.weights.saved'], save.attributes['trends.weights.retry']), (1, 1))
        self.assertNotEqual(compare.status.status_code, StatusCode.ERROR)
        self.assertEqual(
            seen.points('trends.queries'), {(('trends.outcome', 'done'), ('trends.query.kind', 'comparison')): 1}
        )
        self.assertEqual(seen.points('trends.records.saved'), {(('trends.record.kind', 'weight'),): 1})

    def test_query_duration_buckets_are_seconds(self):
        seen = Recorded()
        frame = pd.DataFrame({'vpn': [50] * 5, 'one': [25] * 5, 'two': [0] * 5, 'isPartial': [False] * 5})
        self.run_batch([('timeline', None, frame)])
        self.assertEqual(seen.bounds('trends.query.duration'), {SECONDS})

    def test_rate_limit_waits_without_error_status(self):
        seen = Recorded()
        problem = GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', 45)
        self.assertEqual(self.run_batch(error=problem), 'no_route')
        (compare,) = seen.spans('compare terms')
        self.assertEqual(compare.attributes['trends.outcome'], 'retry')
        self.assertEqual(compare.attributes['error.type'], 'rate_limited')
        self.assertNotEqual(compare.status.status_code, StatusCode.ERROR)
        self.assertEqual(
            seen.points('trends.queries'),
            {(('error.type', 'rate_limited'), ('trends.outcome', 'retry'), ('trends.query.kind', 'comparison')): 1},
        )

    def test_failed_comparison_is_an_error(self):
        seen = Recorded()
        self.assertEqual(self.run_batch(error=ValueError('bad page')), 'error')
        (compare,) = seen.spans('compare terms')
        self.assertEqual(compare.status.status_code, StatusCode.ERROR)
        self.assertEqual(compare.attributes['error.type'], 'error')
        self.assertEqual(compare.attributes['trends.outcome'], 'failed')
        self.assertEqual([event.name for event in compare.events], ['exception'])


class SuggestionTests(unittest.TestCase):
    def setUp(self):
        self.db = q.connect(Path(':memory:'))
        self.addCleanup(self.db.close)
        with self.db:
            q.enqueue(self.db, ['vpn'])

    def test_saved_suggestions(self):
        seen = Recorded()
        self.assertEqual(graph_queue.step(self.db, q, lambda term: ['vpn free', 'vpn app']), 'saved')
        (fetch,) = seen.spans('fetch suggestions')
        (save,) = seen.spans('save suggestions')
        self.assertEqual(save.parent.span_id, fetch.context.span_id)
        self.assertEqual((fetch.attributes['trends.term'], fetch.attributes['trends.depth']), ('vpn', 0))
        self.assertEqual(fetch.attributes['trends.suggestions'], 2)
        self.assertEqual(seen.points('trends.records.saved'), {(('trends.record.kind', 'suggestion'),): 2})

    def test_google_block_is_a_wait_not_an_error(self):
        seen = Recorded()
        blocked = gateway_client.HTTPStatusError(SimpleNamespace(status_code=429))

        def fetcher(term):
            raise blocked

        self.assertEqual(graph_queue.step(self.db, q, fetcher), 'no_route')
        (fetch,) = seen.spans('fetch suggestions')
        self.assertEqual(fetch.attributes['error.type'], 'google_blocked')
        self.assertEqual(fetch.attributes['trends.outcome'], 'retry')
        self.assertNotEqual(fetch.status.status_code, StatusCode.ERROR)


class NamesTests(unittest.TestCase):
    def test_wait_reasons_are_fixed_codes(self):
        cases = {
            'rate limited': 'rate_limited',
            'google blocked (HTTP 403)': 'google_blocked',
            'gateway pool busy': 'pool_busy',
            'gateway unavailable': 'gateway_unavailable',
            'gateway session_ended': 'gateway_unavailable',
            'maintenance pause': 'maintenance',
            'step crash': 'crash_backoff',
            'query retry': 'query_retry',
            'queue idle': 'queue_idle',
            'pace': 'pace',
            'something new': 'other',
        }
        for text, code in cases.items():
            self.assertEqual(observability.wait_reason(text), code, text)

    def test_error_type_keeps_the_code_only(self):
        self.assertEqual(observability.error_type('gateway_unreachable:ConnectionRefusedError'), 'gateway_unreachable')
        self.assertEqual(observability.error_type(None), 'error')

    def test_queue_sizes_read_only(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'trends.sqlite'
        db = q.connect(path)
        with db:
            # The first root becomes the reference weight (#70).
            q.enqueue(db, ['vpn', 'proxy'])
        db.close()
        sizes = observability.queue_sizes(path)
        self.assertIn(('query', 'pending', 2), sizes)
        self.assertIn(('discovery', 'pending', 2), sizes)
        self.assertIn(('weight', 'measured', 1), sizes)
        self.assertEqual(observability.queue_sizes(Path(tmp.name) / 'missing.sqlite'), [])
        self.assertFalse((Path(tmp.name) / 'missing.sqlite').exists())

    def test_disabled_sdk_installs_nothing(self):
        with patch.dict(q.os.environ, {'OTEL_SDK_DISABLED': 'true'}):
            self.assertFalse(observability.setup(0, q._log, ':memory:'))


if __name__ == '__main__':
    unittest.main()
