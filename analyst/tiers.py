"""Which tier the collector may expand (issue #48).

``analyst_state.open_tier`` (main = 1, lower = 2) is read by the collector
(``trends/db/tiers.py``). It starts at 1. The analyst opens the next
tier when the open ones are exhausted and never closes one; lowering it is a
manual decision.

Exhausted means: no node the collector could still expand has unfinished work
(suggestions or related queries neither ``done`` nor ``failed``, so a maintenance
pause counts too)
while it is at depth 0-1, or has no final decision (no row yet, or ``grey``), or
belongs to an open tier. Nodes the collector skips (blocked, or cut off from
every root by a blocked node) do not count. The reachability condition repeats
the collector's ``branch_policy.REACHABLE`` over the same tables without
importing it.
"""

import json
import time

MAX_TIER = 2
RANK = "CASE v.tier WHEN 'main' THEN 1 WHEN 'lower' THEN 2 END"
# Same text as branch_policy.REACHABLE; tests/analyst/test_open_tier.py checks it.
REACHABLE = """WITH RECURSIVE reachable(term) AS (
    SELECT term FROM branch_root
    UNION
    SELECT e.child FROM edge e JOIN reachable r ON e.parent=r.term
    WHERE NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=e.parent AND p.blocked=1)
) """


def current(db):
    row = db.execute("SELECT value FROM analyst_state WHERE key='open_tier'").fetchone()
    try:
        return max(1, int(json.loads(row[0])))
    except (TypeError, ValueError):
        return 1


def open_tiers_exhausted(db, tier):
    tables = {n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # 'failed' is final too (issue #71): a task the collector gave up on holds no tier.
    jobs = [
        f"SELECT term FROM {t} WHERE state NOT IN ('done','failed')"
        for t in ('discovery', 'related_job')
        if t in tables
    ]
    if not jobs:
        return False  # the collector never ran here: nothing to judge exhaustion by
    # A node holds the open tier unless all its decisions are final and above that tier (#80: decision).
    holds = (
        f"(q.depth<=1"
        f" OR NOT EXISTS (SELECT 1 FROM decision v WHERE v.term=q.term AND {RANK}>?1)"
        f" OR EXISTS (SELECT 1 FROM decision v WHERE v.term=q.term AND ({RANK} IS NULL OR {RANK}<=?1)))"
    )
    blocked = ''
    if 'branch_policy' in tables:
        blocked = " AND NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=q.term AND p.blocked=1)"
    sql = (
        f"WITH busy(term) AS ({' UNION '.join(jobs)}) "
        f"SELECT q.term FROM busy b JOIN query q ON q.term=b.term WHERE {holds}{blocked}"
    )
    if not {'branch_policy', 'branch_root', 'edge'} <= tables:
        return db.execute(sql + ' LIMIT 1', (tier,)).fetchone() is None
    terms = {t for (t,) in db.execute(sql, (tier,))}
    if not terms:
        return True  # reachability is computed only when some node could hold the tier
    return not any(t in terms for (t,) in db.execute(REACHABLE + 'SELECT term FROM reachable'))


def advance(db, now=time.time):
    """Open the next tier when the open ones have nothing left to expand. Returns the open tier.

    The usual answer (not exhausted) needs no lock. When the tier looks exhausted
    the check is repeated inside the write transaction that opens the next one.
    """
    tier = current(db)
    if tier >= MAX_TIER or not open_tiers_exhausted(db, tier):
        return tier
    db.execute('BEGIN IMMEDIATE')
    try:
        tier = current(db)
        if tier < MAX_TIER and open_tiers_exhausted(db, tier):
            tier += 1
            db.execute("INSERT OR REPLACE INTO analyst_state VALUES('open_tier', ?, ?)", (json.dumps(tier), now()))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return tier
