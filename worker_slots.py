"""Worker slots: N queue workers on one database, each holding one slot lock (issue #31).

Slot 0 keeps the old lock file name ``worker.lock``, so a worker of the previous
version and a new one never run at the same time. Slot i > 0 locks
``worker-<i>.lock``. The number of slots N is the setting ``worker_slots``
(default 1, at most MAX_SLOTS). Each worker writes its row in the table
``worker`` on every turn: the panel, the branch policy and branch deletion read
every live worker from there.
"""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import sqlite3
import time

from file_lock import try_lock, unlock

MAX_SLOTS = 8          # the gateway's thread pool and Tor routes (#28 measurement)
DEFAULT_SLOTS = 1
LIVE_SECONDS = 120     # a worker without a heartbeat this long is not running


def lock_path(state, slot):
    return Path(state) / ('worker.lock' if slot == 0 else f'worker-{slot}.lock')


def owner(slot):
    """Claim owner id of a slot (claims.py, query.owner)."""
    return f'w{slot}'


def suffix(slot):
    """File name suffix for a slot's own log and stall dump; slot 0 keeps the old names."""
    return '' if slot == 0 else f'-{slot}'


def clamp(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SLOTS
    return max(1, min(MAX_SLOTS, value))


def configured(path):
    """N from the database without migrating it; 1 when the setting or file is missing."""
    path = Path(path)
    if not path.exists():
        return DEFAULT_SLOTS
    try:
        db = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=30)
        try:
            row = db.execute("SELECT value FROM setting WHERE key='worker_slots'").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return DEFAULT_SLOTS
    return clamp(row[0]) if row else DEFAULT_SLOTS


def slots(db):
    row = db.execute("SELECT value FROM setting WHERE key='worker_slots'").fetchone()
    return clamp(row[0]) if row else DEFAULT_SLOTS


def set_slots(db, count):
    count = int(count)
    if not 1 <= count <= MAX_SLOTS:
        raise ValueError(f'worker slots must be 1..{MAX_SLOTS}')
    with db:
        db.execute("INSERT OR REPLACE INTO setting VALUES('worker_slots',?)", (str(count),))
    return count


def _open(path):
    handle = path.open('a+b')
    if handle.tell() == 0:
        handle.write(b'0')
        handle.flush()
    return handle


@contextmanager
def hold(state, slot):
    """Hold one slot's lock; OSError when another process holds it."""
    Path(state).mkdir(parents=True, exist_ok=True)
    with _open(lock_path(state, slot)) as handle:
        try_lock(handle)
        try:
            yield slot
        finally:
            unlock(handle)


@contextmanager
def acquire(state, count, slot=None):
    """Hold the given slot, or the first free one of `count`; OSError when none is free."""
    with ExitStack() as stack:
        for candidate in ([slot] if slot is not None else range(count)):
            try:
                stack.enter_context(hold(state, candidate))
            except OSError:
                continue
            break
        else:
            raise OSError('no free worker slot')
        yield candidate


@contextmanager
def hold_all(state):
    """Yield True while holding every slot lock (no worker runs), else False."""
    with ExitStack() as stack:
        free = True
        for slot in range(MAX_SLOTS):
            try:
                stack.enter_context(hold(state, slot))
            except OSError:
                free = False
                break
        if not free:
            stack.close()  # let the running workers keep their slots
        yield free


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS worker(slot INTEGER PRIMARY KEY, pid INTEGER,
        version INTEGER, started REAL, seen REAL, phase TEXT)''')
    # One row per turn of every slot: the panel ties saved rows to the turn by its
    # terms, not by a time window, so parallel turns do not mix (issue #33).
    db.execute('''CREATE TABLE IF NOT EXISTS turn(id INTEGER PRIMARY KEY, slot INTEGER NOT NULL,
        number INTEGER, pid INTEGER, started REAL NOT NULL, ended REAL, phase TEXT, terms TEXT,
        wait REAL, reason TEXT)''')
    db.execute('CREATE INDEX IF NOT EXISTS turn_slot ON turn(slot, id)')
    # A turn whose task the gateway failed (502) says until when the task waits (ADR-0010).
    have = {row[1] for row in db.execute('PRAGMA table_info(turn)')}
    for column in ('deferred_until REAL', 'deferred_code TEXT'):
        if column.split()[0] not in have:
            db.execute('ALTER TABLE turn ADD COLUMN ' + column)


KEEP_TURNS = 2 * 86400   # turn rows older than this are pruned by the worker


def turn_start(db, slot, number):
    with db:
        return db.execute('INSERT INTO turn(slot,number,pid,started) VALUES(?,?,?,?)',
                          (slot, number, os.getpid(), time.time())).lastrowid


def turn_end(db, turn_id, phase, terms, deferred_until=None, deferred_code=None):
    import json
    with db:
        db.execute('UPDATE turn SET ended=?, phase=?, terms=?, deferred_until=?, deferred_code=? WHERE id=?',
                   (time.time(), phase, json.dumps(list(dict.fromkeys(terms))),
                    deferred_until, deferred_code, turn_id))


def turn_wait(db, turn_id, seconds, reason):
    with db:
        db.execute('UPDATE turn SET wait=?, reason=? WHERE id=?', (seconds, reason, turn_id))


def prune_turns(db, now=None):
    now = time.time() if now is None else now
    with db:
        db.execute('DELETE FROM turn WHERE started<?', (now - KEEP_TURNS,))


def heartbeat(db, slot, version, phase=None, started=None):
    with db:
        db.execute('''INSERT INTO worker(slot,pid,version,started,seen,phase) VALUES(?,?,?,?,?,?)
            ON CONFLICT(slot) DO UPDATE SET pid=excluded.pid, version=excluded.version,
              started=coalesce(excluded.started, worker.started), seen=excluded.seen,
              phase=coalesce(excluded.phase, worker.phase)''',
                   (slot, os.getpid(), version, started, time.time(), phase))


def workers(db, now=None):
    """Every worker row with `live` set; [] before the table exists."""
    now = time.time() if now is None else now
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker'").fetchone():
        return []
    return [dict(row, live=now - (row['seen'] or 0) < LIVE_SECONDS) for row in
            (dict(zip(('slot', 'pid', 'version', 'started', 'seen', 'phase'), r)) for r in
             db.execute('SELECT slot,pid,version,started,seen,phase FROM worker ORDER BY slot'))]


def advanced(before, after):
    """True when every worker that was live in `before` has a newer heartbeat in `after`,
    or has stopped beating (it is no longer live)."""
    now = {w['slot']: w for w in after}
    for worker in before:
        if not worker['live']:
            continue
        later = now.get(worker['slot'])
        if later is not None and later['live'] and (later['seen'] or 0) <= (worker['seen'] or 0):
            return False
    return True
