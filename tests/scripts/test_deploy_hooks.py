"""The deploy hooks restart the queue tasks and count a restart only by new live workers."""

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

import deploy_hooks as hooks

T0 = 1_800_000_000.0


def queue_db(path, slots=1, workers=()):
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE setting(key TEXT PRIMARY KEY, value TEXT)')
    db.execute('CREATE TABLE worker(slot INTEGER PRIMARY KEY, pid, version, started, seen, phase)')
    db.execute("INSERT INTO setting VALUES('worker_slots', ?)", (str(slots),))
    for slot, started, seen in workers:
        db.execute('INSERT INTO worker VALUES(?,?,?,?,?,?)', (slot, 1, 'v', started, seen, 'turn'))
    db.commit()
    db.close()


class Hooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.db = self.data / 'queue' / 'trends.sqlite'
        self.db.parent.mkdir()
        self.ran = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_command(self, command, **_):
        self.ran.append(command)
        code = 1 if command[1] == '/End' else 0  # a task that was not running
        return subprocess.CompletedProcess(command, code, '', '')

    def test_restart_records_the_time_and_ends_then_runs_each_task(self):
        self.assertTrue(hooks.restart(self.data, ('A', 'B'), clock=lambda: T0, run=self.run_command))
        self.assertEqual(hooks.restarted_at(self.data), T0)
        self.assertEqual(
            [c[1:] for c in self.ran],
            [['/End', '/TN', 'A'], ['/Run', '/TN', 'A'], ['/End', '/TN', 'B'], ['/Run', '/TN', 'B']],
        )

    def test_restart_fails_when_a_task_does_not_run(self):
        def run(command, **_):
            return subprocess.CompletedProcess(command, 1, '', 'no such task')

        self.assertFalse(hooks.restart(self.data, ('A',), clock=lambda: T0, run=run))

    def test_healthy_when_every_slot_has_a_new_live_worker(self):
        queue_db(self.db, slots=2, workers=[(0, T0 + 5, T0 + 30), (1, T0 + 6, T0 + 31)])
        self.assertEqual(hooks.problems(self.db, T0, now=T0 + 40), [])

    def test_a_worker_from_before_the_restart_does_not_count(self):
        queue_db(self.db, workers=[(0, T0 - 100, T0 + 30)])
        self.assertEqual(hooks.problems(self.db, T0, now=T0 + 40), ['slot 0: worker started before the restart'])

    def test_a_missing_or_silent_slot_is_reported(self):
        queue_db(self.db, slots=2, workers=[(0, T0 + 5, T0 - 1000)])
        self.assertEqual(
            hooks.problems(self.db, T0, now=T0 + 40),
            ['slot 0: no live worker', 'slot 1: no live worker'],
        )

    def test_no_marker_or_database_is_unhealthy(self):
        self.assertTrue(hooks.problems(self.db, None))
        self.assertEqual(hooks.problems(self.db, T0), [f'no queue database at {self.db}'])

    def test_database_defaults_to_the_queue_of_data(self):
        self.assertEqual(hooks.database(self.data), self.db)
        self.assertEqual(hooks.database(self.data, 'x.sqlite'), Path('x.sqlite'))
