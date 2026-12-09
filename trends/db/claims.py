"""Leases that keep two queue workers off the same task, and the write transaction helper.

A worker claims a task before it asks Google and releases the claim after it has
committed the result (issue #30, ADR-0006). Comparisons ('weight'), related queries
('related') and suggestions ('discovery') use the claim table; no current step marks
a query row 'running' (ADR-0016), only rows left by older versions are recovered.
"""

import time
from contextlib import contextmanager

# A live worker never holds a claim this long: the stall watchdog ends a turn after
# 20 min (queue_worker.STALL_SECONDS). An older claim belongs to a dead worker.
LEASE_SECONDS = 30 * 60
DEFAULT_OWNER = 'w0'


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
    return (
        f" NOT EXISTS (SELECT 1 FROM claim c WHERE c.kind='{kind}' AND c.term={column}"
        " AND c.lease_until>? AND c.owner<>?) "
    )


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
            cur = db.execute(
                '''INSERT INTO claim VALUES(?,?,?,?)
                ON CONFLICT(kind, term) DO UPDATE SET owner=excluded.owner,
                  lease_until=excluded.lease_until
                WHERE claim.lease_until<=? OR claim.owner=excluded.owner''',
                (kind, term, owner, now + LEASE_SECONDS, now),
            )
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
            db.executemany(
                'DELETE FROM claim WHERE kind=? AND term=? AND owner=?', [(kind, term, owner) for term in terms]
            )


def recover(db, owner):
    """At worker start: drop this owner's claims from a previous run and expired ones."""
    with write(db):
        db.execute('DELETE FROM claim WHERE owner=? OR lease_until<=?', (owner, time.time()))


def active(db, now=None):
    """{term: [(kind, owner), ...]} of live claims: the tasks workers run right now (#34).

    A claim lives from planning to saving one task, so the mark goes away with the
    turn's end by itself; a dead worker's claim stops counting when its lease ends."""
    out = {}
    rows = db.execute(
        'SELECT term,kind,owner FROM claim WHERE lease_until>? ORDER BY term,kind,owner',
        (time.time() if now is None else now,),
    )
    for term, kind, owner in rows:
        out.setdefault(term, []).append((kind, owner))
    return out


def working(db, now=None):
    """active() shaped for the panel: {term: [{'kind': ..., 'owner': ...}]}."""
    return {term: [dict(kind=k, owner=o) for k, o in items] for term, items in active(db, now).items()}
