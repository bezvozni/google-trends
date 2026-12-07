"""Ask Jev to label a sample of a database copy, to build a new eval version (issue #55).

    python -m analyst.experiments.tools.jev_labels --db COPY.sqlite --root "ai video" --sample 300 [--depth-min 2]
    python -m analyst.experiments.tools.jev_labels --db COPY.sqlite --like "%ai video%" --as-root "ai video"

The copy is opened read-only. The question is the analyst's own (root, its depth-1 queries as
examples, the topic description from root_topic or --description). Key only from TYPESAFE_API_KEY.
Writes data/experiments/labels/<name>.csv (term, root, label, subset, p); review it, then copy the
rows you keep into a new analyst/experiments/eval/<name>_vN.csv.
"""
import argparse
import csv
import random
import sqlite3
from pathlib import Path
from urllib.request import pathname2url

from analyst.judge import JevJudge

OUT = Path(__file__).resolve().parents[3] / 'data' / 'experiments' / 'labels'


def open_copy(path):
    return sqlite3.connect('file:%s?mode=ro' % pathname2url(str(Path(path).resolve())), uri=True)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='jev_labels')
    ap.add_argument('--db', required=True)
    ap.add_argument('--root', help='sample nodes under this root (by query.parent chain)')
    ap.add_argument('--like', help='SQL LIKE pattern over all terms instead of --root')
    ap.add_argument('--as-root', help='root to ask about with --like')
    ap.add_argument('--sample', type=int, default=300)
    ap.add_argument('--depth-min', type=int, default=2)
    ap.add_argument('--description')
    ap.add_argument('--budget-usd', type=float, default=0.05)
    ap.add_argument('--seed', type=int, default=7)
    ap.add_argument('--name', default='labels')
    a = ap.parse_args(argv)
    db = open_copy(a.db)
    parent = dict(db.execute('SELECT term,parent FROM query'))
    depth = dict(db.execute('SELECT term,depth FROM query'))

    def root_of(t):
        for _ in range(200):
            p = parent.get(t)
            if p is None or p not in parent:
                return t
            t = p
        return t
    root = a.root or a.as_root
    if a.like:
        terms = [t for t, in db.execute('SELECT term FROM query WHERE term LIKE ?', (a.like,))]
    else:
        terms = [t for t in parent if root_of(t) == root and (depth[t] or 0) >= a.depth_min]
    random.Random(a.seed).shuffle(terms)
    terms = sorted(terms[:a.sample])
    examples = sorted(t for t in parent if parent[t] == root and depth[t] == 1)[:20]
    description = a.description
    if description is None:
        tables = {n for n, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'root_topic' in tables:
            row = db.execute('SELECT description FROM root_topic WHERE root=?', (root,)).fetchone()
            description = row[0] if row else None
    judge = JevJudge.from_environment(a.budget_usd)
    if judge is None:
        raise SystemExit('TYPESAFE_API_KEY is not set')
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / (a.name + '.csv')
    with open(path, 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(('term', 'root', 'label', 'subset', 'p'))
        for t in terms:
            label, p = judge.ask(t, root, examples, description)
            w.writerow((t, root, label, a.name, '%.3f' % p))
    print('%d labels -> %s, spent $%.4f' % (len(terms), path, judge.spent_usd))


if __name__ == '__main__':
    main()
