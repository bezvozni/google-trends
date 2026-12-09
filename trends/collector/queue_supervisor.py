"""Keep N queue workers running, one per worker slot (issue #31).

The 'Google Trends Queue' task runs this supervisor instead of a single worker.
N is the database setting ``worker_slots`` (default 1; ``queue_worker.py --slots N``
changes it), read again every few seconds. The supervisor starts
``queue_worker.py --slot i`` for each slot i < N that has no running child and
restarts a child that exited, waiting longer after quick repeated exits. A worker
whose slot is no longer below N ends itself between turns. Each worker keeps its
own stall watchdog; slot locks keep two processes off one slot.

Ending the supervisor ends its workers: "End" on the scheduled task, Stop-Process
or a crash. On Windows every worker is in a Job Object that kills its processes
when the supervisor's handle closes; on Linux the kernel sends SIGKILL to a worker
whose parent dies. A killed worker's claims and running query come back to the
queue when its slot starts again (own owner) or when their lease expires (ADR-0006).
"""

import logging
import os
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from trends import paths
from trends.collector import worker_slots
from trends.panel.branch_service import AlreadyRunning, instance_lock
from trends.paths import ROOT

STATE = paths.QUEUE
RESTART_DELAY = 10  # after a child exit; doubles on quick repeated exits
MAX_DELAY = 300
QUICK_EXIT = 60  # a child that lived less than this counts as a failed start
POLL = 5

log = logging.getLogger('trends.supervisor')


class KillOnClose:
    """Children die with this process: a Windows Job Object or Linux PR_SET_PDEATHSIG."""

    def __init__(self):
        self.handle = None
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
            kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
            kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

            class Basic(ctypes.Structure):
                _fields_ = [
                    ('PerProcessUserTimeLimit', ctypes.c_int64),
                    ('PerJobUserTimeLimit', ctypes.c_int64),
                    ('LimitFlags', wintypes.DWORD),
                    ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t),
                    ('ActiveProcessLimit', wintypes.DWORD),
                    ('Affinity', ctypes.c_size_t),
                    ('PriorityClass', wintypes.DWORD),
                    ('SchedulingClass', wintypes.DWORD),
                ]

            class Counters(ctypes.Structure):
                _fields_ = [
                    (name, ctypes.c_uint64)
                    for name in (
                        'ReadOperationCount',
                        'WriteOperationCount',
                        'OtherOperationCount',
                        'ReadTransferCount',
                        'WriteTransferCount',
                        'OtherTransferCount',
                    )
                ]

            class Extended(ctypes.Structure):
                _fields_ = [
                    ('BasicLimitInformation', Basic),
                    ('IoInfo', Counters),
                    ('ProcessMemoryLimit', ctypes.c_size_t),
                    ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryUsed', ctypes.c_size_t),
                    ('PeakJobMemoryUsed', ctypes.c_size_t),
                ]

            self.kernel = kernel
            self.handle = kernel.CreateJobObjectW(None, None)
            if not self.handle:
                raise OSError(ctypes.get_last_error(), 'CreateJobObject failed')
            info = Extended()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise OSError(ctypes.get_last_error(), 'SetInformationJobObject failed')

    def preexec(self):
        """Linux: runs in the child before exec."""
        import ctypes
        import signal

        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG

    def popen(self, command, **options):
        if os.name == 'nt':
            options['creationflags'] = options.get('creationflags', 0) | subprocess.CREATE_NO_WINDOW
        elif sys.platform.startswith('linux'):
            options['preexec_fn'] = self.preexec
        child = subprocess.Popen(command, **options)
        if self.handle and not self.kernel.AssignProcessToJobObject(self.handle, int(child._handle)):
            child.kill()
            raise OSError('cannot put the worker into the supervisor job')
        return child

    def close(self):
        """Kill every child now (Windows); the OS does the same when this process ends."""
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


_job = None


def spawn(slot):
    global _job
    if _job is None:
        _job = KillOnClose()
    env = dict(os.environ, TRENDS_WORKER_SLOT=str(slot))
    return _job.popen(
        [sys.executable, '-B', '-m', 'trends.collector.queue_worker', '--slot', str(slot)],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class Supervisor:
    def __init__(self, database, spawn=spawn, clock=time.monotonic):
        self.database, self.spawn, self.clock = Path(database), spawn, clock
        self.children = {}  # slot -> (process, started)
        self.next_start = {}  # slot -> earliest restart time
        self.failures = {}  # slot -> quick exits in a row

    def reap(self):
        now = self.clock()
        for slot, (child, started) in list(self.children.items()):
            code = child.poll()
            if code is None:
                continue
            del self.children[slot]
            quick = now - started < QUICK_EXIT
            self.failures[slot] = self.failures.get(slot, 0) + 1 if quick else 0
            delay = min(MAX_DELAY, RESTART_DELAY * 2 ** self.failures[slot])
            self.next_start[slot] = now + delay
            log.info('worker slot %d (pid %s) exited with %s; next start in %ds', slot, child.pid, code, delay)

    def tick(self):
        """Reap exited workers and start the missing ones below N; returns N."""
        self.reap()
        count = worker_slots.configured(self.database)
        now = self.clock()
        for slot in range(count):
            if slot in self.children or now < self.next_start.get(slot, 0):
                continue
            try:
                child = self.spawn(slot)
            except OSError as error:
                log.warning('cannot start worker slot %d: %s', slot, error)
                self.next_start[slot] = now + RESTART_DELAY
                continue
            self.children[slot] = (child, now)
            log.info('started worker slot %d (pid %s) of %d', slot, child.pid, count)
        return count


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(STATE / 'supervisor.log', maxBytes=1_000_000, backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(process)d %(message)s'))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with instance_lock(STATE / 'supervisor.lock'):
            supervisor = Supervisor(paths.database(STATE))
            log.info('supervisor started')
            while True:
                supervisor.tick()
                time.sleep(POLL)
    except AlreadyRunning:
        return


if __name__ == '__main__':
    main()
