"""Expansion gate by the analyst's decisions (issue #48, ADR-0013, ADR-0021).

The collector expands a node (asks its suggestions and related queries) only
when its tier is open:

- depth 0-1 always pass;
- deeper nodes pass when ``decision`` gives them a tier no higher than
  ``analyst_state.open_tier`` (main = 1, lower = 2; default 1);
- a deeper node without a decision, or still ``grey`` (waiting for the judge),
  waits;
- without a ``decision`` table (the analyst never ran) only depth 0-1 pass.

The collector only reads these tables; they belong to ``analyst/`` (ADR-0012),
which the collector never imports. ``enqueue`` still stores every node and edge.
"""

import json

RANK = "CASE v.tier WHEN 'main' THEN 1 WHEN 'lower' THEN 2 END"
DEFAULT_OPEN_TIER = 1


def _tables(db):
    return {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('decision','analyst_state')"
        )
    }


def open_tier(db, tables=None):
    tables = _tables(db) if tables is None else tables
    if 'analyst_state' not in tables:
        return DEFAULT_OPEN_TIER
    row = db.execute("SELECT value FROM analyst_state WHERE key='open_tier'").fetchone()
    try:
        return max(1, int(json.loads(row[0])))
    except (TypeError, ValueError):
        return DEFAULT_OPEN_TIER


def gate(db, term, depth):
    """SQL condition that is true when the node may be expanded now."""
    tables = _tables(db)
    if 'decision' not in tables:
        return f'({depth}<=1)'
    return (
        f'({depth}<=1 OR EXISTS (SELECT 1 FROM decision v WHERE v.term={term} AND {RANK}<={open_tier(db, tables):d}))'
    )


def allowed(db, term):
    row = db.execute('SELECT depth FROM query WHERE term=?', (term,)).fetchone()
    if row is None:
        return False
    return bool(db.execute('SELECT ' + gate(db, ':term', ':depth'), {'term': term, 'depth': row[0]}).fetchone()[0])
