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

Up to ``parallel`` grey nodes are asked at once (#51). Answers are applied in node
order, so writing, error counting and switching the judge off read as before; a node
that may be a near-duplicate of one still being asked waits for that answer first.
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor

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
PARALLEL = 8  # Jev questions in flight at once (#51)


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
    parallel=1,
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
    flags = {'budget_hit': False, 'judge_off': False, 'streak': 0}
    rows = []
    # One at a time runs in the caller's thread, as before #51.
    pool = ThreadPoolExecutor(parallel) if judge is not None and parallel > 1 else None

    def question(w):  # built in this thread: Graph and the database stay single-threaded
        root = w['root']
        return judge.ask, w['term'], root, examples[root], described.get(root), graph.place(w['term'], SIBLINGS)

    def apply(w, future, slots):
        """Take one answer into its node; a bug's exception is returned, not raised."""
        try:
            label, prob = future.result()
        except BudgetExhausted:
            flags['budget_hit'] = True
            label = None
        except JudgeError as exc:
            w['reason'] = f'judge_error: {exc}'
            counts['judge_errors'] += 1
            flags['streak'] += 1
            flags['judge_off'] = flags['judge_off'] or flags['streak'] >= max_judge_errors
            label = None
        except Exception as exc:  # a bug: keep what was paid, then stop the run
            return exc
        if label is not None:
            w.update(label=label, prob=prob, name=judge.name, tier=label_tier(label), reason='judge')
            index.add(w['root'], w['term'], w['vector'], label, prob, judge.name)
            counts['judged'] += 1
            flags['streak'] = 0
        counts[w['tier']] += 1
        slots[w['pos']] = w
        return None

    def flush(waiting, slots):
        """Ask the waiting grey nodes together, then apply the answers in node order.

        The budget is reserved here, in node order, so the nodes that get the last of it
        do not depend on thread timing. If the run is interrupted (Ctrl+C) while answers
        are in flight, those answers are still taken: they are paid for."""
        futures = []
        for w in waiting:
            if judge.reserve():
                futures.append(_submit(pool, *question(w), reserved=True))
            else:
                futures.append(_Done(_out_of_budget))
        failure, done = None, 0
        try:
            for w, future in zip(waiting, futures, strict=True):
                failure = apply(w, future, slots) or failure
                done += 1
        except BaseException:
            for w, future in list(zip(waiting, futures, strict=True))[done:]:
                try:
                    apply(w, future, slots)
                except BaseException:  # the interrupted request itself
                    continue
            raise
        finally:
            waiting.clear()
        if failure is not None:
            raise failure

    def near_waiting(waiting, root, vector):
        here = unit(numpy.asarray(vector, dtype=numpy.float32))
        return any(w['root'] == root and float(w['unit'] @ here) >= index.threshold for w in waiting)

    try:
        for start in range(0, len(todo), batch):
            chunk = todo[start : start + batch]
            vectors = neighbours.encode(db, embedder, chunk, model)
            slots, waiting = [None] * len(chunk), []
            try:
                for pos, (term, vector) in enumerate(zip(chunk, vectors, strict=False)):
                    root = graph.root[term]
                    cosine = float(unit(vector) @ centroids[root])
                    node = dict(pos=pos, term=term, root=root, vector=vector, cosine=cosine)
                    node.update(label=None, prob=None, name=None)
                    if graph.depth.get(term, 0) <= 1:
                        node.update(tier='main', reason='depth')
                    else:
                        tier = zone(cosine, lo, hi)
                        reason = {'main': 'embed_high', 'lower': 'embed_low', 'grey': 'awaiting_judge'}[tier]
                        node.update(tier=tier, reason=reason)
                        if tier == 'grey' and waiting and near_waiting(waiting, root, vector):
                            flush(waiting, slots)
                        near = index.find(root, term, vector) if tier == 'grey' else None
                        if near is not None:
                            other, sim, label, prob, name = near
                            node.update(label=label, prob=prob, name=name, tier=label_tier(label))
                            node['reason'] = f'neighbour: {other} ({sim:.3f})'
                            counts['neighbour'] += 1
                        elif (
                            tier == 'grey' and judge is not None and not flags['budget_hit'] and not flags['judge_off']
                        ):
                            node['unit'] = unit(numpy.asarray(vector, dtype=numpy.float32))
                            waiting.append(node)
                            if len(waiting) >= max(1, parallel):
                                flush(waiting, slots)
                            continue
                    counts[node['tier']] += 1
                    slots[pos] = node
                flush(waiting, slots)
            finally:
                rows = [_row(n, graph, now) for n in slots if n is not None]
            _write(db, rows, described, model)
            rows = []
    finally:
        # Paid answers of an interrupted batch and the real spending are kept.
        if pool is not None:
            pool.shutdown(wait=True)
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
            judge_budget_hit=flags['budget_hit'],
            judge_switched_off=flags['judge_off'],
            judge_key_missing=key_missing,
            stale_dropped=stale,
            requestioned=requestioned,
            last_counts=counts,
        )
        db.commit()
    decided = decide.run(db, graph, lo, hi, now())
    # A partial run (--limit, budget spent, judge off) has not judged every node yet.
    budget_hit, judge_off = flags['budget_hit'], flags['judge_off']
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


class _Done:
    """The answer of a question asked in the caller's thread, shaped like a Future."""

    def __init__(self, fn, *args, **kwargs):
        try:
            self.value, self.error = fn(*args, **kwargs), None
        except Exception as exc:
            self.value, self.error = None, exc

    def result(self):
        if self.error is not None:
            raise self.error
        return self.value


def _submit(pool, fn, *args, **kwargs):
    return pool.submit(fn, *args, **kwargs) if pool is not None else _Done(fn, *args, **kwargs)


def _out_of_budget():
    raise BudgetExhausted()


def _row(node, graph, now):
    n = node
    return (
        n['term'],
        n['root'],
        graph.overlap(n['term']),
        n['cosine'],
        n['label'],
        n['prob'],
        n['tier'],
        n['reason'],
        n['name'],
        now(),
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
