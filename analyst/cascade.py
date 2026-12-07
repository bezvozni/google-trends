"""Cascade B (issue #46/#47): embeddings decide clear cases, the judge the grey zone.

cosine < lo  -> lower tier;  cosine >= hi -> main tier;  otherwise the judge
decides (yes/adjacent -> main, no -> lower). Without a judge, or once its budget
is spent, grey nodes stay ``grey`` with reason ``awaiting_judge`` and are retried
on the next run. Depth 0-1 nodes are always main.
"""
import json
import time

import numpy

from .embed import unit
from .judge import BudgetExhausted
from .schema import migrate

LO, HI = 0.55, 0.70
EXAMPLES = 20


def zone(cosine, lo=LO, hi=HI):
    return 'lower' if cosine < lo else 'main' if cosine >= hi else 'grey'


def _state(db, **values):
    now = time.time()
    db.executemany('INSERT OR REPLACE INTO analyst_state(key,value,updated) VALUES(?,?,?)',
                   [(k, json.dumps(v), now) for k, v in values.items()])


def pending(db, graph):
    """Nodes without a final verdict: never seen, or grey waiting for the judge."""
    done = {(t, r) for t, r in db.execute("SELECT term,root FROM verdict WHERE tier!='grey'")}
    return [t for t in graph.parent if (t, graph.root[t]) not in done]


def run(db, graph, embedder, judge=None, lo=LO, hi=HI, limit=None, now=time.time, batch=256):
    migrate(db)
    todo = pending(db, graph)
    if limit is not None:
        todo = todo[:limit]
    centroids, examples = {}, {}
    for root in {graph.root[t] for t in todo}:
        cloud = sorted(graph.cloud[root] | {root})
        centroids[root] = unit(numpy.asarray(embedder.encode(cloud)).mean(axis=0))
        examples[root] = sorted(t for t in graph.cloud[root] if graph.depth.get(t) == 1)[:EXAMPLES]
    counts = {'main': 0, 'lower': 0, 'grey': 0, 'judged': 0}
    budget_hit = False
    for start in range(0, len(todo), batch):
        chunk = todo[start:start + batch]
        vectors = numpy.asarray(embedder.encode(chunk))
        rows = []
        for term, vector in zip(chunk, vectors):
            root = graph.root[term]
            cosine = float(unit(vector) @ centroids[root])
            label = prob = name = None
            if graph.depth.get(term, 0) <= 1:
                tier, reason = 'main', 'depth'
            else:
                tier = zone(cosine, lo, hi)
                reason = {'main': 'embed_high', 'lower': 'embed_low', 'grey': 'awaiting_judge'}[tier]
                if tier == 'grey' and judge is not None and not budget_hit:
                    try:
                        label, prob = judge.ask(term, root, examples[root])
                        name = judge.name
                        tier, reason = ('main' if label in ('yes', 'adjacent') else 'lower'), 'judge'
                        counts['judged'] += 1
                    except BudgetExhausted:
                        budget_hit = True
            counts[tier] += 1
            rows.append((term, root, graph.overlap(term), cosine, label, prob, tier, reason, name, now()))
        db.execute('BEGIN IMMEDIATE')
        db.executemany('INSERT OR REPLACE INTO verdict VALUES(?,?,?,?,?,?,?,?,?,?)', rows)
        db.commit()
    db.execute('BEGIN IMMEDIATE')
    _state(db, last_run=now(), lo=lo, hi=hi, embedder=getattr(embedder, 'name', type(embedder).__name__),
           judge=getattr(judge, 'name', None), judge_spent_usd=round(getattr(judge, 'spent_usd', 0.0), 6),
           judge_budget_hit=budget_hit, last_counts=counts)
    db.commit()
    return dict(counts, budget_hit=budget_hit, spent_usd=getattr(judge, 'spent_usd', 0.0))
