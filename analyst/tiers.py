"""Which tier the collector may expand (issue #48).

``analyst_state.open_tier`` (main = 1, lower = 2) is read by the collector
(``tiers.py`` in the repository root). It starts at 1. The analyst opens the next
tier when the open ones are exhausted: no node of an open tier (or of depth 0-1)
still has pending suggestions or related queries. It never closes a tier;
lowering it is a manual decision. Grey nodes never count as open.
"""
import json
import time

MAX_TIER = 2
RANK = "CASE v.tier WHEN 'main' THEN 1 WHEN 'lower' THEN 2 END"


def current(db):
    row = db.execute("SELECT value FROM analyst_state WHERE key='open_tier'").fetchone()
    try:
        return max(1, int(json.loads(row[0])))
    except (TypeError, ValueError):
        return 1


def open_tiers_exhausted(db, tier):
    tables = {n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    jobs = [f"EXISTS (SELECT 1 FROM {t} j WHERE j.term=q.term AND j.state='pending')"
            for t in ('discovery', 'related_job') if t in tables]
    if not jobs:
        return False  # the collector never ran here: nothing to judge exhaustion by
    open_node = f"(q.depth<=1 OR EXISTS (SELECT 1 FROM verdict v WHERE v.term=q.term AND {RANK}<=?))"
    row = db.execute(f"SELECT 1 FROM query q WHERE {open_node} AND ({' OR '.join(jobs)}) LIMIT 1", (tier,)).fetchone()
    return row is None


def advance(db, now=time.time):
    """Open the next tier when the open ones have nothing left to expand. Returns the open tier."""
    tier = current(db)
    if tier < MAX_TIER and open_tiers_exhausted(db, tier):
        db.execute('BEGIN IMMEDIATE')
        db.execute("INSERT OR REPLACE INTO analyst_state VALUES('open_tier', ?, ?)", (json.dumps(tier + 1), now()))
        db.commit()
        return tier + 1
    return tier
