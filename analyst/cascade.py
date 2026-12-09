"""Cascade B (issue #46/#47): embeddings decide clear cases, the judge the grey zone.

cosine < lo  -> lower tier;  cosine >= hi -> main tier;  otherwise the judge
decides (yes/adjacent -> main, no -> lower). Without a judge, or once its budget
is spent, grey nodes stay ``grey`` with reason ``awaiting_judge`` and are retried
on the next run. A judge error on one node leaves it ``grey`` with reason
``judge_error: ...`` (retried next run); after MAX_JUDGE_ERRORS errors in a row
the judge is switched off for the rest of the run. Answers already received are
written batch by batch, also when the run stops early. Depth 0-1 nodes are always main.

Before the judge, a grey node takes the answer of a node of the same root that the
judge answered and whose embedding is at least NEIGHBOUR close (issue #54, see
neighbours.py); its reason names that node. Node vectors are stored and reused.
"""

import json
import time

import numpy

from trends.db import mark_store

from . import decide, marks, neighbours, tiers
from .embed import unit
from .judge import QUESTION_VERSION, BudgetExhausted, JudgeError
from .schema import answered_question, migrate, question_version, topics

# LO was 0.55 until #67: it dropped capcut (0.545) and dreamina (0.517) for «ai video»; on the
# ai_video_v1 eval 0.40 loses no Jev-kept query and adds 18% questions (about $0.004 per 1000 nodes).
LO, HI = 0.40, 0.70
SIBLINGS = 10  # queries shown next to the node's parent in the judge question (#67)
MAX_JUDGE_ERRORS = 5  # consecutive judge errors that switch the judge off for the run
EXAMPLES = 20


def zone(cosine, lo=LO, hi=HI):
    return 'lower' if cosine < lo else 'main' if cosine >= hi else 'grey'


def _state(db, **values):
    now = time.time()
    db.executemany(
        'INSERT OR REPLACE INTO analyst_state(key,value,updated) VALUES(?,?,?)',
        [(k, json.dumps(v), now) for k, v in values.items()],
    )


def drop_stale(db, graph):
    """Delete root-bound marks and decisions whose node is gone or now hangs under another root.

    branch_delete.py re-parents kept shared nodes, so a term's root can change;
    an old row would otherwise hold a tier (grey) or let the node through (main).
    Root-free marks (root='', e.g. CPC) are not the analyst's and stay.
    """
    stale = [
        (t, r)
        for t, r in db.execute("SELECT term,root FROM mark WHERE root!='' UNION SELECT term,root FROM decision")
        if graph.root.get(t) != r
    ]
    if stale:
        db.execute('BEGIN IMMEDIATE')
        try:
            db.executemany("DELETE FROM mark WHERE term=? AND root=? AND root!=''", stale)
            db.executemany('DELETE FROM decision WHERE term=? AND root=?', stale)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return len(stale)


def pending(db, graph, lo=LO, hi=HI):
    """Nodes that still need a measurement (#80: read from marks, not from a tier): no
    embedding yet, or in the grey zone of the current thresholds without a Jev answer
    (own or a neighbour's) under the current question and description (#67, #74)."""
    described, question = topics(db), answered_question(db)
    embed, jev, near = (mark_store.read(db, n) for n in ('embed', 'jev', 'jev_neighbour'))
    out = []
    for term, root in graph.root.items():
        key = (term, root)
        fact = embed.get(key)
        decided = decide.tier_of(
            graph.depth.get(term, 0),
            fact and fact['value'],
            jev.get(key),
            near.get(key),
            lo,
            hi,
            marks.jev_version(described.get(root), question),
        )
        if fact is None or decided is None or decided[0] == 'grey':
            out.append(term)
    return out


def run(
    db,
    graph,
    embedder,
    judge=None,
    lo=LO,
    hi=HI,
    limit=None,
    now=time.time,
    batch=256,
    max_judge_errors=MAX_JUDGE_ERRORS,
    key_missing=False,
    neighbour=neighbours.NEIGHBOUR,
):
    migrate(db)
    model = getattr(embedder, 'name', type(embedder).__name__)
    stale = drop_stale(db, graph)
    # Without a judge the old answers stay in force until a run that can ask again (#74).
    requestioned = question_version(db, QUESTION_VERSION, now()) if judge is not None else 0
    todo = pending(db, graph, lo, hi)
    if limit is not None:
        todo = todo[:limit]
    centroids, examples = {}, {}
    described = topics(db)
    roots = {graph.root[t] for t in todo}
    index = neighbours.Index(neighbour)
    index.fill(db, roots, model, embedder)
    for root in roots:
        cloud = sorted(graph.cloud[root] | {root})
        centroids[root] = unit(numpy.mean(neighbours.encode(db, embedder, cloud, model), axis=0))
        examples[root] = sorted(t for t in graph.cloud[root] if graph.depth.get(t) == 1)[:EXAMPLES]
    counts = {'main': 0, 'lower': 0, 'grey': 0, 'judged': 0, 'judge_errors': 0, 'neighbour': 0}
    budget_hit = judge_off = False
    streak = 0
    rows = []
    try:
        for start in range(0, len(todo), batch):
            chunk = todo[start : start + batch]
            vectors = neighbours.encode(db, embedder, chunk, model)
            rows = []
            for term, vector in zip(chunk, vectors, strict=False):
                root = graph.root[term]
                cosine = float(unit(vector) @ centroids[root])
                label = prob = name = None
                if graph.depth.get(term, 0) <= 1:
                    tier, reason = 'main', 'depth'
                else:
                    tier = zone(cosine, lo, hi)
                    reason = {'main': 'embed_high', 'lower': 'embed_low', 'grey': 'awaiting_judge'}[tier]
                    near = index.find(root, term, vector) if tier == 'grey' else None
                    if near is not None:
                        other, sim, label, prob, name = near
                        tier, reason = label_tier(label), f'neighbour: {other} ({sim:.3f})'
                        counts['neighbour'] += 1
                    elif tier == 'grey' and judge is not None and not budget_hit and not judge_off:
                        try:
                            label, prob = judge.ask(
                                term, root, examples[root], described.get(root), graph.place(term, SIBLINGS)
                            )
                            name = judge.name
                            tier, reason = label_tier(label), 'judge'
                            index.add(root, term, vector, label, prob, name)
                            counts['judged'] += 1
                            streak = 0
                        except BudgetExhausted:
                            budget_hit = True
                        except JudgeError as exc:
                            reason = f'judge_error: {exc}'
                            counts['judge_errors'] += 1
                            streak += 1
                            judge_off = streak >= max_judge_errors
                counts[tier] += 1
                rows.append((term, root, graph.overlap(term), cosine, label, prob, tier, reason, name, now()))
            _write(db, rows, described, model)
            rows = []
    finally:
        # Paid answers of an interrupted batch and the real spending are kept.
        _write(db, rows, described, model)
        db.execute('BEGIN IMMEDIATE')
        _state(
            db,
            last_run=now(),
            lo=lo,
            hi=hi,
            embedder=model,
            neighbour=neighbour,
            judge=getattr(judge, 'name', None),
            judge_spent_usd=round(getattr(judge, 'spent_usd', 0.0), 6),
            judge_budget_hit=budget_hit,
            judge_switched_off=judge_off,
            judge_key_missing=key_missing,
            stale_dropped=stale,
            requestioned=requestioned,
            last_counts=counts,
        )
        db.commit()
    decided = decide.run(db, graph, lo, hi, now())
    # A partial run (--limit, budget spent, judge off) has not judged every node yet.
    complete = limit is None and not budget_hit and not judge_off
    open_tier = tiers.advance(db, now) if complete else tiers.current(db)
    return dict(
        counts,
        decided=decided,
        budget_hit=budget_hit,
        judge_off=judge_off,
        open_tier=open_tier,
        spent_usd=getattr(judge, 'spent_usd', 0.0),
    )


def label_tier(label):
    return 'main' if label in ('yes', 'adjacent') else 'lower'


def _write(db, rows, described=None, model=None):
    """Write the facts of processed nodes to mark (#80). A Jev answer carries the version
    of the description the run read: if `analyst topic` changed it meanwhile, the answer
    is stale at once and the node is asked again (#52)."""
    if rows:
        db.execute('BEGIN IMMEDIATE')
        try:
            known, question = described or {}, answered_question(db)
            mark_store.put(db, [m for r in rows for m in marks.from_row(r, model, known.get(r[1]), question)])
            db.commit()
        except BaseException:
            db.rollback()
            raise
