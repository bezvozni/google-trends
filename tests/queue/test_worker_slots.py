"""Worker slots, the worker table and the supervisor for N queue workers (issue #31)."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from trends.collector import queue_supervisor, worker_slots
from trends.collector import queue_worker as q
from trends.db import branch_policy
from trends.panel import branch_delete


class Slots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.db = q.connect(self.state / 'trends.sqlite')
        self.addCleanup(self.db.close)

    def test_slot_zero_keeps_the_old_lock_name(self):
        self.assertEqual(worker_slots.lock_path(self.state, 0).name, 'worker.lock')
        self.assertEqual(worker_slots.lock_path(self.state, 2).name, 'worker-2.lock')
        self.assertEqual((worker_slots.owner(0), worker_slots.owner(3)), ('w0', 'w3'))
        self.assertEqual((worker_slots.suffix(0), worker_slots.suffix(3)), ('', '-3'))

    def test_each_process_takes_the_first_free_slot_of_n(self):
        with worker_slots.acquire(self.state, 3) as first, worker_slots.acquire(self.state, 3) as second:
            self.assertEqual((first, second), (0, 1))
            with worker_slots.acquire(self.state, 3, slot=2) as third:
                self.assertEqual(third, 2)
                with self.assertRaises(OSError):
                    with worker_slots.acquire(self.state, 3):
                        pass
            with self.assertRaises(OSError):
                with worker_slots.acquire(self.state, 3, slot=1):
                    pass
        # With N=1 the only slot is the old worker.lock: one worker, as before.
        with worker_slots.acquire(self.state, 1) as only:
            self.assertEqual(only, 0)
            with self.assertRaises(OSError):
                with worker_slots.acquire(self.state, 1):
                    pass

    def test_an_error_inside_the_slot_is_not_taken_for_a_busy_lock(self):
        with self.assertRaises(OSError) as raised:
            with worker_slots.acquire(self.state, 2):
                raise OSError('disk full')
        self.assertEqual(str(raised.exception), 'disk full')

    def test_n_comes_from_the_setting_within_limits(self):
        path = self.state / 'trends.sqlite'
        self.assertEqual(worker_slots.configured(path), 1)
        self.assertEqual(worker_slots.configured(self.state / 'missing.sqlite'), 1)
        worker_slots.set_slots(self.db, 3)
        self.assertEqual((worker_slots.configured(path), worker_slots.slots(self.db)), (3, 3))
        for bad in (0, worker_slots.MAX_SLOTS + 1):
            with self.assertRaises(ValueError):
                worker_slots.set_slots(self.db, bad)
        with self.db:
            self.db.execute("UPDATE setting SET value='99' WHERE key='worker_slots'")
        self.assertEqual(worker_slots.configured(path), worker_slots.MAX_SLOTS)

    def test_branch_deletion_is_offline_only_when_no_slot_is_held(self):
        with branch_delete.worker_slot(self.db) as offline:
            self.assertTrue(offline)
        for slot in (0, 1, worker_slots.MAX_SLOTS - 1):
            with self.subTest(slot=slot), worker_slots.hold(self.state, slot):
                with branch_delete.worker_slot(self.db) as offline:
                    self.assertFalse(offline)
                # A failed check leaves the running worker's lock in place.
                with self.assertRaises(OSError):
                    with worker_slots.hold(self.state, slot):
                        pass

    def test_policy_is_ready_only_when_every_live_worker_runs_this_version(self):
        branch_policy.heartbeat(self.db)
        worker_slots.heartbeat(self.db, 0, branch_policy.VERSION, 'saved')
        self.assertTrue(branch_policy.runtime(self.db)['ready'])
        worker_slots.heartbeat(self.db, 1, branch_policy.VERSION - 1, 'saved')
        self.assertFalse(branch_policy.runtime(self.db)['ready'])
        with self.db:  # slot 1 stopped long ago: it no longer counts
            self.db.execute('UPDATE worker SET seen=? WHERE slot=1', (time.time() - 3600,))
        runtime = branch_policy.runtime(self.db)
        self.assertTrue(runtime['ready'])
        self.assertEqual([(w['slot'], w['live']) for w in runtime['workers']], [(0, True), (1, False)])

    def test_deletion_waits_for_every_live_worker_to_finish_its_turn(self):
        now = time.time()
        before = [
            dict(slot=0, seen=now - 5, live=True),
            dict(slot=1, seen=now - 50, live=True),
            dict(slot=2, seen=now - 999, live=False),
        ]
        one = [dict(slot=0, seen=now, live=True), dict(slot=1, seen=now - 50, live=True)]
        self.assertFalse(worker_slots.advanced(before, one))
        both = [dict(slot=0, seen=now, live=True), dict(slot=1, seen=now, live=True)]
        self.assertTrue(worker_slots.advanced(before, both))
        # A worker that stopped beating (exited) is not waited for.
        gone = [dict(slot=0, seen=now, live=True)]
        self.assertTrue(worker_slots.advanced(before, gone))
        self.assertTrue(worker_slots.advanced([], []))

    def test_worker_heartbeat_keeps_start_and_phase(self):
        worker_slots.heartbeat(self.db, 2, 1, 'start', 100.0)
        worker_slots.heartbeat(self.db, 2, 1, None, None)
        row = worker_slots.workers(self.db)[0]
        self.assertEqual((row['slot'], row['started'], row['phase'], row['live']), (2, 100.0, 'start', True))

    def test_slot_names_the_owner_and_files(self):
        self.addCleanup(q.use_slot, 0)
        q.use_slot(3)
        self.assertEqual((q.SLOT, q.OWNER), (3, 'w3'))
        self.assertEqual(q.os.environ['TRENDS_WORKER_SLOT'], '3')
        # The gateway key and the slot pause follow --slot, not the slot seen at import.
        from trends.google import gateway_client

        self.assertEqual(q.slot_key(), 'gateway:w3')
        self.assertIn('-w3-', gateway_client.worker_key.session().key)
        with patch.object(q, 'STATE', self.state):
            watchdog = q.Watchdog()
            watchdog.dump.close()
        self.assertTrue((self.state / 'stall-dump-3.txt').exists())
        q.use_slot(0)
        self.assertEqual(q.OWNER, 'w0')

    def test_worker_lock_uses_n_from_the_database(self):
        worker_slots.set_slots(self.db, 2)
        self.addCleanup(q.use_slot, 0)
        with patch.object(q, 'STATE', self.state):
            with q.worker_lock() as first:
                with worker_slots.acquire(self.state, 2) as other:
                    self.assertEqual((first, other, q.OWNER), (0, 1, 'w0'))
                    with self.assertRaises(OSError):
                        with q.worker_lock():
                            pass


class FakeChild:
    pids = iter(range(100, 1000))

    def __init__(self):
        self.pid, self.code = next(self.pids), None

    def poll(self):
        return self.code


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'trends.sqlite'
        db = q.connect(self.path)
        db.close()
        self.clock = [0.0]
        self.started = []

        def spawn(slot):
            child = FakeChild()
            self.started.append((slot, child))
            return child

        self.supervisor = queue_supervisor.Supervisor(self.path, spawn, lambda: self.clock[0])

    def set_slots(self, count):
        with closing(sqlite3.connect(self.path)) as db:
            worker_slots.set_slots(db, count)

    def test_keeps_n_workers_and_follows_the_setting(self):
        self.assertEqual(self.supervisor.tick(), 1)
        self.assertEqual([slot for slot, _ in self.started], [0])
        self.supervisor.tick()
        self.assertEqual(len(self.started), 1)  # running: not doubled
        self.set_slots(3)
        self.assertEqual(self.supervisor.tick(), 3)
        self.assertEqual([slot for slot, _ in self.started], [0, 1, 2])
        # N lowered: slot 2 ends itself between turns and is not started again.
        self.set_slots(2)
        self.started[2][1].code = 0
        self.clock[0] += 3600
        self.supervisor.tick()
        self.assertEqual(len(self.started), 3)
        self.assertEqual(sorted(self.supervisor.children), [0, 1])

    def test_restarts_an_exited_worker_after_a_growing_delay(self):
        self.supervisor.tick()
        child = self.started[0][1]
        child.code = 4  # the stall watchdog ended it at once
        self.clock[0] = 1
        self.supervisor.tick()
        self.assertEqual(len(self.started), 1)
        self.clock[0] = 1 + queue_supervisor.RESTART_DELAY * 2
        self.supervisor.tick()
        self.assertEqual(len(self.started), 2)
        self.started[1][1].code = 1  # quick exit again: wait longer
        self.clock[0] += 1
        self.supervisor.tick()
        self.assertEqual(self.supervisor.next_start[0] - self.clock[0], queue_supervisor.RESTART_DELAY * 4)
        # A worker that ran a long time is restarted after the base delay.
        self.clock[0] += 1000
        self.supervisor.tick()
        self.started[2][1].code = 4
        self.clock[0] += queue_supervisor.QUICK_EXIT + 1
        self.supervisor.tick()
        self.assertEqual(self.supervisor.next_start[0] - self.clock[0], queue_supervisor.RESTART_DELAY)

    def test_spawn_passes_slot_to_the_worker(self):
        with patch.object(queue_supervisor, '_job') as job:
            queue_supervisor.spawn(2)
        args, kwargs = job.popen.call_args
        self.assertEqual(args[0][-2:], ['--slot', '2'])
        self.assertEqual(args[0][-3], 'trends.collector.queue_worker')
        self.assertEqual(kwargs['env']['TRENDS_WORKER_SLOT'], '2')


class KillOnCloseTest(unittest.TestCase):
    """Ending the supervisor ends its workers (review of PR #37)."""

    def test_closing_the_job_kills_the_child(self):
        if os.name != 'nt':
            self.skipTest('Windows Job Object')
        job = queue_supervisor.KillOnClose()
        child = job.popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        try:
            self.assertIsNone(child.poll())
            job.close()
            child.wait(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()

    def test_killing_the_supervisor_kills_its_worker(self):
        # A real parent process starts a child through KillOnClose and is then killed.
        if os.name != 'nt' and not sys.platform.startswith('linux'):
            self.skipTest('Job Object or PR_SET_PDEATHSIG')
        code = (
            'import sys, time; sys.path.insert(0, sys.argv[1]); from trends.collector import queue_supervisor as s; '
            'c = s.KillOnClose().popen([sys.executable, "-c", "import time; time.sleep(60)"]); '
            'print(c.pid, flush=True); time.sleep(60)'
        )
        parent = subprocess.Popen(
            [sys.executable, '-c', code, str(queue_supervisor.ROOT)], stdout=subprocess.PIPE, text=True
        )
        try:
            pid = int(parent.stdout.readline())
            self.assertTrue(alive(pid))
            parent.kill()
            parent.wait(timeout=10)
            deadline = time.monotonic() + 10
            while alive(pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(alive(pid))
        finally:
            parent.kill()
            parent.stdout.close()


def alive(pid):
    if os.name == 'nt':
        import ctypes

        kernel = ctypes.WinDLL('kernel32')
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie is dead but not reaped yet
        return Path(f'/proc/{pid}/stat').read_text().split()[2] != 'Z'
    except OSError:
        return True


if __name__ == '__main__':
    unittest.main()
