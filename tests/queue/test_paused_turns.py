"""#100: a paused turn plans and writes nothing; a database failure charges no attempt."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from trends.collector import graph_queue, weights
from trends.collector import queue_worker as q
from trends.google import gateway_client


def must_not_run(*args, **kwargs):
    raise AssertionError('a paused turn must not call a step')


class PausedTurnTests(unittest.TestCase):
    def setUp(self):
        self.db = q.connect(Path(':memory:'))
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            q.enqueue(self.db, ['vpn', 'vpn price'])
        for patcher in (patch.object(weights, 'step', must_not_run), patch.object(graph_queue, 'step', must_not_run)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_maintenance_pause_runs_no_step_and_writes_nothing(self):
        q.set_paused(self.db, True)
        before = self.db.total_changes
        for turn in (1, 2, 3):
            self.assertEqual(q.take_turn(self.db, turn), ('paused', 'maintenance'))
        self.assertEqual(self.db.total_changes, before)

    def test_gateway_pause_runs_no_step_and_writes_nothing(self):
        with patch.object(q.time, 'time', return_value=1000.0):
            q.pause_gateway(self.db, 300, 'rate limited')
            before = self.db.total_changes
            for turn in (1, 2, 3):
                self.assertEqual(q.take_turn(self.db, turn), ('paused', 'no_route'))
            self.assertEqual(self.db.total_changes, before)
            self.assertEqual(self.db.execute('SELECT count(*) FROM related_job').fetchone()[0], 0)

    def test_the_worker_sleeps_until_the_pause_ends_a_minute_at_most(self):
        with patch.object(q.time, 'time', return_value=1000.0):
            q.pause_gateway(self.db, 300, 'rate limited')
            self.assertEqual(q.wait_after(self.db, 'no_route', 0), (60, 'rate limited'))
        with patch.object(q.time, 'time', return_value=1275.5):
            self.assertEqual(q.wait_after(self.db, 'no_route', 0), (25, 'rate limited'))
        with patch.object(q.time, 'time', return_value=2000.0):
            # No stored pause (a step saw the gateway unavailable): look again in 10 s.
            self.assertEqual(q.wait_after(self.db, 'no_route', 0), (10, 'gateway unavailable'))


class RotationTests(unittest.TestCase):
    """A pause between turns does not shift weights / related first / suggestions."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(tmp.cleanup)
        for patcher in (
            patch.object(q, 'STATE', Path(tmp.name)),
            patch.object(q, 'TURN_INTERVAL', 0),
            patch.object(gateway_client, 'worker_key', gateway_client.StickyKey()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.db = q.connect(Path(tmp.name) / 'trends.sqlite')
        self.addCleanup(self.db.close)

    def test_paused_turns_keep_the_order(self):
        calls, sleeps = [], []

        def weights_step(db, queue, related_first=False):
            calls.append('related' if related_first else 'weights')
            if len(calls) == 4:
                raise KeyboardInterrupt
            if len(calls) == 1:
                q.pause_gateway(db, 30, 'rate limited')  # turns 2 and 3 are paused
            return 'saved'

        def graph_step(db, queue):
            calls.append('graph')
            return 'saved'

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                q.end_gateway_pause(self.db)

        with (
            patch.object(weights, 'step', weights_step),
            patch.object(graph_queue, 'step', graph_step),
            patch.object(q.time, 'sleep', sleep),
            patch.object(q.worker_slots, 'slots', return_value=1),
        ):
            with self.assertRaises(KeyboardInterrupt):
                q.run_worker(self.db)
        self.assertEqual(calls, ['weights', 'related', 'graph', 'weights'])
        self.assertEqual(len(sleeps), 2)  # two paused turns, then no wait between saved ones
        self.assertLessEqual(sleeps[0], 30)


class DatabaseFailureTests(unittest.TestCase):
    def setUp(self):
        self.db = q.connect(Path(':memory:'))
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            q.enqueue(self.db, ['vpn', 'one'])

    def test_locked_database_while_saving_suggestions_charges_nothing(self):
        locked = sqlite3.OperationalError('database is locked')
        with patch.object(q, 'enqueue', side_effect=locked):
            with self.assertRaises(sqlite3.OperationalError):
                graph_queue.step(self.db, q, lambda term: ['vpn free'])
        rows = self.db.execute('SELECT state, attempts, ready_at FROM discovery').fetchall()
        self.assertEqual({tuple(r) for r in rows}, {('pending', 0, 0)})
        self.assertEqual(self.db.execute('SELECT count(*) FROM claim').fetchone()[0], 0)

    def test_locked_database_while_saving_a_comparison_charges_nothing(self):
        frame = pd.DataFrame({'vpn': [50] * 5, 'one': [25] * 5})

        def events(*args, **kwargs):
            yield 'timeline', None, frame

        locked = sqlite3.OperationalError('database is locked')
        with (
            patch('trends.google.trends_api.comparison_events', side_effect=events),
            patch.object(weights, 'save_batch', side_effect=locked),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                weights.step(self.db, q, session=SimpleNamespace(route='test'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM weight_retry').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT max(attempts) FROM related_job').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM claim').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
