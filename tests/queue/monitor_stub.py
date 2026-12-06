"""Offline stand-in for the PC-only web-monitors SDK (kit/track.py) and its intake.

The real SDK and event bus live outside this repository, so CI cannot load them.
This stub keeps the parts the queue relies on: the Reporter methods the worker
calls (step, event, failed, waiting, flush, close), JSON delivery that must fit
in 64 KiB, and a durable store whose per-worker snapshot survives a reopen.
"""
import json
import sqlite3
import threading
from contextlib import contextmanager

LIMIT = 65536


class Store:
    """Durable intake: every event, and the latest state of each worker."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS event(seq INTEGER PRIMARY KEY, payload TEXT)')
            self.db.execute('CREATE TABLE IF NOT EXISTS state(project TEXT, worker TEXT, payload TEXT,'
                            ' PRIMARY KEY(project, worker))')

    def add(self, raw):
        if len(raw) > LIMIT:
            raise ValueError('event over 64 KiB')
        event = json.loads(raw)
        data = event['data']
        with self.lock, self.db:
            self.db.execute('INSERT INTO event(payload) VALUES(?)', (raw,))
            row = self.db.execute('SELECT payload FROM state WHERE project=? AND worker=?',
                                  (data['project'], data['worker'])).fetchone()
            state = json.loads(row[0]) if row else {'worker': data['worker'], 'values': {}}
            # Like the real intake: steps and snapshots replace values; waiting keeps them.
            if 'values' in data and event['kind'] in ('step', 'resumed') or (
                    event['kind'] == 'event' and data.get('name') == 'state_snapshot'):
                state['values'] = data.get('values', state['values'])
            state['status'] = event['kind']
            self.db.execute('INSERT OR REPLACE INTO state VALUES(?,?,?)',
                            (data['project'], data['worker'], json.dumps(state)))

    def snapshot(self, project):
        rows = self.db.execute('SELECT payload FROM state WHERE project=?', (project,))
        return {'workers': [json.loads(row[0]) for row in rows]}

    def history(self, project, limit=100):
        rows = self.db.execute('SELECT payload FROM event ORDER BY seq DESC LIMIT ?', (limit,))
        return [event for event in (json.loads(row[0]) for row in rows)
                if event['data']['project'] == project]

    def close(self):
        self.db.close()


class Reporter:
    """The SDK surface the worker uses; delivery is synchronous into ``store``."""

    def __init__(self, project, store=None, endpoint=None, **_options):
        # Without a store the intake is unreachable, as with a dead endpoint:
        # every delivery is dropped and counted, never raised to the caller.
        self.project, self.store, self.endpoint = project, store, endpoint
        self.current, self.dropped = {}, 0

    def _emit(self, kind, worker, **fields):
        data = {'project': self.project, 'worker': worker, **fields}
        try:
            if self.store is None:
                raise ConnectionError(f'no intake at {self.endpoint}')
            self.store.add(json.dumps({'kind': kind, 'data': data}, ensure_ascii=False))
        except (TypeError, ValueError, ConnectionError):
            self.dropped += 1

    def step(self, name, done=None, total=None, worker=None, **values):
        self.current[worker] = {'step': str(name), 'values': values}
        self._emit('step', worker, step=str(name), values=values)

    def event(self, name, worker=None, **values):
        if name == 'state_snapshot':
            self.current.setdefault(worker, {})['values'] = values
        self._emit('event', worker, name=str(name), values=values)

    def failed(self, message, worker=None, **values):
        self._emit('failed', worker, name=str(message), values=values)

    @contextmanager
    def waiting(self, name, worker=None):
        previous = dict(self.current.get(worker, {}))
        self._emit('waiting', worker, step=str(name))
        try:
            yield
        finally:
            previous['values'] = self.current.get(worker, {}).get('values', previous.get('values', {}))
            self._emit('resumed', worker, **previous)

    def flush(self, timeout=2):
        return True

    def close(self, timeout=2):
        pass
