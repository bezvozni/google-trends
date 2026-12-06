"""Leases that keep two queue workers off the same task, and the write transaction helper.

A worker claims a task before it asks Google and releases the claim after it has
committed the result (issue #30, ADR-0004). Timeline queries keep their own
state='running' row with owner and lease_until; comparisons ('weight'), related
queries ('related') and suggestions ('discovery') use the claim table.
"""
from contextlib import contextmanager
import time

# A live worker never holds a claim this long: the stall watchdog ends a turn after
# 20 min (queue_worker.STALL_SECONDS). An older claim belongs to a dead worker.
LEASE_SECONDS = 30 * 60
DEFAULT_OWNER = 'w0'


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS claim(kind TEXT NOT NULL, term TEXT NOT NULL,
        owner TEXT NOT NULL, lease_until REAL NOT NULL, PRIMARY KEY(kind, term))''')


@contextmanager
def write(db):
    """One write transaction that takes the write lock first (BEGIN IMMEDIATE).

    A deferred transaction that reads and then writes fails at once with
    'database is locked' when another writer committed in between; an immediate
    one waits for the lock through busy_timeout instead.
    """
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        yield db


def free(kind, column):
    """SQL condition: no other worker holds a live claim; takes (now, owner) parameters."""
    return (f" NOT EXISTS (SELECT 1 FROM claim c WHERE c.kind='{kind}' AND c.term={column}"
            " AND c.lease_until>? AND c.owner<>?) ")


def take(db, kind, terms, owner, still_needed=None):
    """Claim terms of one kind; return the terms this owner now holds, in order.

    A term is granted when it has no claim, its claim expired or it is already the
    owner's. still_needed(term) runs inside the same transaction after the claim:
    a term another worker finished between planning and claiming is dropped.
    """
    now = time.time()
    granted = []
    with write(db):
        for term in dict.fromkeys(terms):
            cur = db.execute('''INSERT INTO claim VALUES(?,?,?,?)
                ON CONFLICT(kind, term) DO UPDATE SET owner=excluded.owner,
                  lease_until=excluded.lease_until
                WHERE claim.lease_until<=? OR claim.owner=excluded.owner''',
                (kind, term, owner, now + LEASE_SECONDS, now))
            if not cur.rowcount:
                continue
            if still_needed is not None and not still_needed(term):
                db.execute('DELETE FROM claim WHERE kind=? AND term=? AND owner=?', (kind, term, owner))
                continue
            granted.append(term)
    return granted


def release(db, owner, kind=None, terms=None):
    with write(db):
        if kind is None:
            db.execute('DELETE FROM claim WHERE owner=?', (owner,))
        else:
            db.executemany('DELETE FROM claim WHERE kind=? AND term=? AND owner=?',
                           [(kind, term, owner) for term in terms])


def recover(db, owner):
    """At worker start: drop this owner's claims from a previous run and expired ones."""
    with write(db):
        db.execute('DELETE FROM claim WHERE owner=? OR lease_until<=?', (owner, time.time()))
