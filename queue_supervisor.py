"""Keep N queue workers running, one per worker slot (issue #31).

The 'Google Trends Queue' task runs this supervisor instead of a single worker.
N is the database setting ``worker_slots`` (default 1; ``queue_worker.py --slots N``
changes it), read again every few seconds. The supervisor starts
``queue_worker.py --slot i`` for each slot i < N that has no running child and
restarts a child that exited, waiting longer after quick repeated exits. A worker
whose slot is no longer below N ends itself between turns. Each worker keeps its
own stall watchdog; slot locks keep two processes off one slot, so a worker left
running by an earlier supervisor is never doubled.
"""
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time

import worker_slots
from branch_service import AlreadyRunning, instance_lock

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'data' / 'queue'
RESTART_DELAY = 10      # after a child exit; doubles on quick repeated exits
MAX_DELAY = 300
QUICK_EXIT = 60         # a child that lived less than this counts as a failed start
POLL = 5

log = logging.getLogger('trends.supervisor')


def spawn(slot):
    env = dict(os.environ, TRENDS_WORKER_SLOT=str(slot))
    return subprocess.Popen(
        [sys.executable, '-B', str(ROOT / 'queue_worker.py'), '--slot', str(slot)],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


class Supervisor:
    def __init__(self, database, spawn=spawn, clock=time.monotonic):
        self.database, self.spawn, self.clock = Path(database), spawn, clock
        self.children = {}      # slot -> (process, started)
        self.next_start = {}    # slot -> earliest restart time
        self.failures = {}      # slot -> quick exits in a row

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
            log.info('worker slot %d (pid %s) exited with %s; next start in %ds',
                     slot, child.pid, code, delay)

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
    handler = RotatingFileHandler(STATE / 'supervisor.log', maxBytes=1_000_000, backupCount=3,
                                  encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(process)d %(message)s'))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with instance_lock(STATE / 'supervisor.lock'):
            supervisor = Supervisor(STATE / 'trends.sqlite')
            log.info('supervisor started')
            while True:
                supervisor.tick()
                time.sleep(POLL)
    except AlreadyRunning:
        return


if __name__ == '__main__':
    main()
