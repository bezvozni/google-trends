"""One bench for every candidate judge (issue #55).

    python -m analyst.experiments.bench CANDIDATE [--eval old_roots_v1] [--subset bench300]
                                        [--opt key=value ...] [--cascade LO HI] [--scorer bge] [--note TEXT]

A candidate is a module in ``analyst/experiments/candidates/`` with ``make(**opts)``
returning an object with ``name`` and ``judge(term, root, topic) -> (label, p)``:

- a *label* candidate answers ``yes`` / ``adjacent`` / ``no`` (or ``None`` = abstain);
- a *score* candidate (``kind = 'score'``) answers ``(None, score)``, higher = more on topic.

Optional: ``prepare(items, context)`` once before judging (batch work), ``cost_usd`` after.
The reference is Jev's label in ``eval/<name>.csv``; keep = yes or adjacent.
``--cascade LO HI``: the ``--scorer`` decides below LO (drop) and from HI (keep), the
candidate judges the grey zone in between, as the analyst does with Jev.
Each run appends one row to ``RESULTS.csv``; per-term answers go to
``data/experiments/bench/`` (outside git).
"""

import argparse
import csv
import datetime
import importlib
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
EVAL = HERE / 'eval'
RESULTS = HERE / 'RESULTS.csv'
OUT = REPO / 'data' / 'experiments' / 'bench'
COLUMNS = [
    'date',
    'candidate',
    'opts',
    'eval',
    'subset',
    'n',
    'keep',
    'agreement',
    'exact3',
    'found',
    'lost',
    'extra',
    'abstain',
    'auc',
    'best_acc',
    'lo_1lost',
    'hi_1extra',
    'grey_share',
    'cascade',
    'cascade_grey_share',
    'cascade_lost',
    'cascade_extra',
    'sec_per_query',
    'gpu_peak_gib',
    'cost_usd',
    'commit',
    'note',
]


def keep(label):
    return label in ('yes', 'adjacent')


def read_csv(path):
    with open(path, encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


def load_eval(name, subset=None):
    rows = read_csv(EVAL / (name + '.csv'))
    if subset:
        rows = [r for r in rows if r.get('subset') == subset]
    return rows


def context(version='v1', eval_name=None):
    """What a candidate may know besides the term: each root's depth-1 cloud, topic description and,
    for candidates that replay or reuse Jev (jev_saved, knn), the labels of the eval being run only."""
    clouds, topics = {}, {}
    for r in read_csv(EVAL / (f'clouds_{version}.csv')):
        clouds.setdefault(r['root'], []).append(r['term'])
    for r in read_csv(EVAL / (f'topics_{version}.csv')):
        topics[r['root']] = r['description']
    labels = {(r['term'], r['root']): r['label'] for r in load_eval(eval_name)} if eval_name else {}
    return {'clouds': clouds, 'topics': topics, 'labels': labels}


def load_candidate(name, opts):
    module = importlib.import_module('analyst.experiments.candidates.' + name)
    return module.make(**opts)


def auc(scores, truth):
    pairs = sorted(zip(scores, truth, strict=False))
    ranks, i = [], 0
    while i < len(pairs):  # average ranks for ties
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        ranks += [(i + j + 1) / 2] * (j - i)
        i = j
    pos = sum(t for _, t in pairs)
    neg = len(pairs) - pos
    if not pos or not neg:
        return None
    return (sum(r for r, (_, t) in zip(ranks, pairs, strict=False) if t) - pos * (pos + 1) / 2) / (pos * neg)


def score_metrics(scores, truth):
    """AUC, best single cut, and the grey zone needed to lose at most 1 needed and keep at most 1 unneeded node."""
    kept = sorted(s for s, t in zip(scores, truth, strict=False) if t)
    dropped = sorted((s for s, t in zip(scores, truth, strict=False) if not t), reverse=True)
    lo = kept[1] if len(kept) > 1 else (kept[0] if kept else 0.0)
    hi = dropped[1] + 1e-9 if len(dropped) > 1 else 1.0
    best = max(
        (sum((s >= cut) == t for s, t in zip(scores, truth, strict=False)) / len(scores) for cut in set(scores)),
        default=None,
    )
    grey = sum(lo <= s < hi for s in scores) / len(scores)
    return {'auc': auc(scores, truth), 'best_acc': best, 'lo_1lost': lo, 'hi_1extra': hi, 'grey_share': grey}


def gpu_peak():
    torch = sys.modules.get('torch')
    if torch is not None and torch.cuda.is_available():
        return torch.cuda.max_memory_allocated() / 2**30
    return None


def run(candidate, rows, ctx, cascade=None, scorer=None):
    """Judge every row; returns (per-term records, summary). Pure: no files written."""
    items = [(r['term'], r['root'], ctx['topics'].get(r['root'])) for r in rows]
    for c in (candidate, scorer):  # model loading is not counted in sec_per_query
        if c is not None and hasattr(c, 'load'):
            c.load()
    started = time.perf_counter()  # batch work in prepare() is counted
    for c in (candidate, scorer):
        if c is not None and hasattr(c, 'prepare'):
            c.prepare(items, ctx)
    records = []
    for (term, root, topic), row in zip(items, rows, strict=False):
        if cascade:
            s = scorer.judge(term, root, topic)[1]
            if s < cascade[0]:
                label, p, how = 'no', s, 'scorer_low'
            elif s >= cascade[1]:
                label, p, how = 'yes', s, 'scorer_high'
            else:
                label, p = candidate.judge(term, root, topic)
                how = 'candidate'
        else:
            label, p = candidate.judge(term, root, topic)
            how = 'candidate'
        records.append({'term': term, 'root': root, 'ref': row['label'], 'label': label, 'p': p, 'how': how})
    seconds = time.perf_counter() - started
    return records, summarize(records, candidate, cascade, seconds)


def summarize(records, candidate, cascade, seconds):
    truth = [keep(r['ref']) for r in records]
    n = len(records)
    out = {'n': n, 'keep': sum(truth), 'sec_per_query': seconds / n if n else None}
    is_score = getattr(candidate, 'kind', 'label') == 'score' and not cascade
    if is_score:
        out.update(score_metrics([r['p'] for r in records], truth))
        return out
    answered = [(r, t) for r, t in zip(records, truth, strict=False) if r['label'] is not None]
    out['abstain'] = n - len(answered)
    out['agreement'] = sum(keep(r['label']) == t for r, t in answered) / len(answered) if answered else None
    out['exact3'] = sum(r['label'] == r['ref'] for r, _ in answered) / len(answered) if answered else None
    out['found'] = sum(keep(r['label']) and t for r, t in answered)
    out['lost'] = sum(not keep(r['label']) and t for r, t in answered)
    out['extra'] = sum(keep(r['label']) and not t for r, t in answered)
    if cascade:
        out['cascade'] = '{:g}/{:g}'.format(*tuple(cascade))
        out['cascade_grey_share'] = sum(r['how'] == 'candidate' for r in records) / n
        out['cascade_lost'], out['cascade_extra'] = out['lost'], out['extra']
    return out


def commit():
    try:
        return subprocess.run(
            ['git', 'rev-parse', '--short', 'HEAD'], cwd=REPO, capture_output=True, text=True
        ).stdout.strip()
    except OSError:
        return ''


def append_result(row, path=RESULTS):
    new = not path.exists()
    with open(path, 'a', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, COLUMNS, lineterminator='\n')
        if new:
            w.writeheader()
        w.writerow({k: (f'{v:.4g}' if isinstance(v, float) else v) for k, v in row.items() if k in COLUMNS})


def main(argv=None):
    ap = argparse.ArgumentParser(prog='analyst.experiments.bench')
    ap.add_argument('candidate')
    ap.add_argument('--eval', default='old_roots_v1')
    ap.add_argument('--subset')
    ap.add_argument('--opt', action='append', default=[], help='key=value for the candidate')
    ap.add_argument('--cascade', nargs=2, type=float, metavar=('LO', 'HI'))
    ap.add_argument('--scorer', default='bge', help='score candidate used by --cascade')
    ap.add_argument('--note', default='')
    ap.add_argument('--no-record', action='store_true', help='do not append to RESULTS.csv')
    a = ap.parse_args(argv)
    opts = dict(o.split('=', 1) for o in a.opt)
    rows = load_eval(a.eval, a.subset)
    version = a.eval.rsplit('_', 1)[-1]
    ctx = context(version if version.startswith('v') else 'v1', a.eval)
    cand = load_candidate(a.candidate, opts)
    scorer = load_candidate(a.scorer, {}) if a.cascade else None
    records, summary = run(cand, rows, ctx, a.cascade, scorer)
    if a.cascade:
        summary['cascade'] = '{} {}'.format(getattr(scorer, 'name', a.scorer), summary['cascade'])
    summary.update(
        date=datetime.date.today().isoformat(),
        candidate=getattr(cand, 'name', a.candidate),
        opts=' '.join(a.opt),
        eval=a.eval,
        subset=a.subset or '',
        gpu_peak_gib=gpu_peak(),
        cost_usd=getattr(cand, 'cost_usd', None),
        commit=commit(),
        note=a.note,
    )
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    with open(OUT / (f'{stamp}-{a.candidate}.jsonl'), 'w', encoding='utf-8') as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    if not a.no_record:
        append_result(summary)
    print(json.dumps({k: summary.get(k) for k in COLUMNS if summary.get(k) not in (None, '')}, ensure_ascii=False))
    return summary


if __name__ == '__main__':
    main()
