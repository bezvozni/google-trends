"""The tier decision (issue #80, ADR-0021): a thin, explicit rule over marks.

It measures nothing and asks nobody: it reads the facts in ``mark`` and writes
``decision(term, root, tier, rule, decided_at)``, which the collector reads
(``trends/db/tiers.py``). Recomputing it takes seconds and needs no
model, key or network, so a rule can change without asking Jev again.

Rule ``cascade-b`` (the rule of ADR-0012/0017, unchanged):

- depth 0-1 -> main;
- a current Jev answer (its version matches the question version the stored
  answers belong to, ``analyst_state.judge_question``, and the root's
  description), or one taken from a near-duplicate: yes/adjacent -> main,
  no -> lower;
- otherwise the embedding cosine: >= hi -> main, < lo -> lower, between -> grey
  (waiting for Jev);
- no embedding mark yet -> no decision (the collector waits, as for a new node).

A new rule is compared with this one on the Jev-labelled sets
(``analyst/experiments``) before it is switched on.
"""

from trends.db import mark_store

from . import marks
from .schema import answered_question, topics

RULE = 'cascade-b'
KEEP = ('yes', 'adjacent')


def tier_of(depth, embed, jev, neighbour, lo, hi, version):
    """(tier, rule detail) of one node, or None when it has no embedding yet.
    ``jev`` and ``neighbour`` are mark dicts or None; ``version`` is the current Jev version."""
    if depth <= 1:
        return 'main', 'depth'
    for name, fact in (('jev', jev), ('jev_neighbour', neighbour)):
        if fact is not None and fact['version'] == version and fact['label'] is not None:
            return ('main' if fact['label'] in KEEP else 'lower'), '{}:{}'.format(name, fact['label'])
    if embed is None:
        return None
    if embed >= hi:
        return 'main', f'embed>={hi:g}'
    if embed < lo:
        return 'lower', f'embed<{lo:g}'
    return 'grey', 'awaiting_jev'


def run(db, graph, lo, hi, now):
    """Decide every node of the graph; drop decisions of nodes that are gone. Returns tier counts."""
    described = topics(db)
    # The version of the answers in force, not the code's: a run without a key keeps them (#74).
    question = answered_question(db)
    embed, jev, near = (mark_store.read(db, n) for n in ('embed', 'jev', 'jev_neighbour'))
    rows, counts = [], {'main': 0, 'lower': 0, 'grey': 0}
    for term, root in graph.root.items():
        key = (term, root)
        fact = embed.get(key)
        decided = tier_of(
            graph.depth.get(term, 0),
            fact and fact['value'],
            jev.get(key),
            near.get(key),
            lo,
            hi,
            marks.jev_version(described.get(root), question),
        )
        if decided is None:
            continue
        tier, why = decided
        counts[tier] += 1
        rows.append((term, root, tier, f'{RULE} {why}', now))
    db.execute('BEGIN IMMEDIATE')
    try:
        db.execute('DELETE FROM decision')
        db.executemany('INSERT INTO decision VALUES(?,?,?,?,?)', rows)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return counts


def refresh(db, now):
    """Decide again with the thresholds of the last run (a changed description or question
    makes answers stale at once, so the collector stops expanding by them before the next run)."""
    import json

    from .cascade import HI, LO
    from .graph import Graph

    state = dict(db.execute("SELECT key,value FROM analyst_state WHERE key IN ('lo','hi')"))
    lo = json.loads(state['lo']) if 'lo' in state else LO
    hi = json.loads(state['hi']) if 'hi' in state else HI
    return run(db, Graph(db), lo, hi, now)
