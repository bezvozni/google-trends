"""python -m analyst --db PATH [--limit N] [--budget-usd 0.10] [--parallel 8] [--no-judge]
python -m analyst topic --db PATH "<root>" ["<description>"]
python -m analyst similar --db PATH "<query>" [--top 20]
python -m analyst migrate --db PATH

Runs cascade B over nodes that still need a measurement, then the decision (#80). Uses TYPESAFE_API_KEY from
the environment for the grey zone; without it grey nodes wait for a later run.

``topic`` stores what a root's research topic means (table root_topic); the
judge question then carries it. Without a description it prints the stored one.
A changed description makes the judge ask that root's grey nodes again.

``migrate`` creates the analyst's tables and moves a database from before #80
(table ``verdict``) to ``mark`` and ``decision``, then drops ``verdict``. No model,
no key, no network: run it right after an update, before the collector restarts.

``similar`` lists the stored nodes closest to a query (cosine of their bge
vectors, issue #54) with their root and decision, for manual review. It only
reads the database; a query that is not a stored node is encoded with bge.
"""

import argparse
import datetime
import os
import sqlite3
import sys
import time
import traceback
from urllib.request import pathname2url

import numpy

from . import cascade, neighbours
from .embed import BgeEmbedder
from .graph import Graph
from .judge import JevJudge
from .schema import connect, migrate, set_topic


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ['topic']:
        return topic(argv[1:])
    if argv[:1] == ['similar']:
        return similar(argv[1:])
    if argv[:1] == ['migrate']:
        return migrate_command(argv[1:])
    parser = argparse.ArgumentParser(prog='analyst')
    parser.add_argument('--db', required=True)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--budget-usd', type=float, default=0.10, help='Jev spending cap for this run')
    parser.add_argument('--lo', type=float, default=cascade.LO)
    parser.add_argument('--hi', type=float, default=cascade.HI)
    parser.add_argument(
        '--neighbour',
        type=float,
        default=neighbours.NEIGHBOUR,
        help="take a judged node's answer at this cosine or closer; above 1 switches it off",
    )
    parser.add_argument('--parallel', type=int, default=cascade.PARALLEL, help='Jev questions in flight at once')
    parser.add_argument('--no-judge', action='store_true')
    parser.add_argument('--device')
    parser.add_argument('--log', help='append one line per run (result or error) to this file')
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except BaseException:
        report(args.log, 'error: ' + traceback.format_exc().strip().replace('\n', ' | '))
        raise
    report(args.log, str(result))


def run(args):
    db = connect(args.db)
    judge = None if args.no_judge else JevJudge.from_environment(args.budget_usd)
    key_missing = judge is None and not args.no_judge
    if key_missing:
        report(args.log, 'TYPESAFE_API_KEY is not set: grey nodes wait for a later run')
    return cascade.run(
        db,
        Graph(db),
        BgeEmbedder(device=args.device),
        judge,
        args.lo,
        args.hi,
        args.limit,
        key_missing=key_missing,
        neighbour=args.neighbour,
        parallel=args.parallel,
    )


def migrate_command(argv):
    parser = argparse.ArgumentParser(prog='analyst migrate')
    parser.add_argument('--db', required=True)
    args = parser.parse_args(argv)
    if not os.path.isfile(args.db):
        raise SystemExit(f'no database at {args.db}')
    db = connect(args.db)
    try:
        had_old = has_table(db, 'verdict')
        migrate(db)
        decisions = db.execute('SELECT count(*) FROM decision').fetchone()[0]
        marks = db.execute('SELECT count(*) FROM mark').fetchone()[0]
        moved = '; old table verdict moved and dropped' if had_old else ''
        print(f'migrated: {decisions} decisions, {marks} marks{moved}')
    finally:
        db.close()


def topic(argv):
    parser = argparse.ArgumentParser(prog='analyst topic')
    parser.add_argument('--db', required=True)
    parser.add_argument('root')
    parser.add_argument('description', nargs='?')
    args = parser.parse_args(argv)
    if args.description is None:
        print(show_topic(args.db, args.root))
        return
    description = ' '.join(args.description.split())
    if not description:
        parser.error('the description is empty')
    db = connect(args.db)
    try:
        has_query = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query'").fetchone()
        known = has_query and db.execute('SELECT 1 FROM query WHERE term=? AND parent IS NULL', (args.root,)).fetchone()
        forgotten = set_topic(db, args.root, description, time.time())
    finally:
        db.close()
    missing = '' if known else ' (no such root in the queue yet)'
    print(f'topic of {args.root!r} saved; {forgotten} judge answers are stale and will be asked again{missing}')


def read_only(path):
    if not os.path.isfile(path):
        raise SystemExit(f'no database at {path}')
    return sqlite3.connect(f'file:{pathname2url(os.path.abspath(path))}?mode=ro', uri=True)


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def similar(argv, embedder=None):
    parser = argparse.ArgumentParser(prog='analyst similar')
    parser.add_argument('--db', required=True)
    parser.add_argument('--top', type=int, default=20)
    parser.add_argument('--device')
    parser.add_argument('query')
    args = parser.parse_args(argv)
    db = read_only(args.db)
    try:
        if not has_table(db, 'node_vector') or not has_table(db, 'decision'):
            print('(no node vectors yet: run the analyst first)')
            return
        row = db.execute('SELECT model FROM node_vector GROUP BY model ORDER BY count(*) DESC LIMIT 1').fetchone()
        if row is None:
            print('(no node vectors yet: run the analyst first)')
            return
        model = row[0]
        stored = neighbours.load(db, [args.query], model)
        if args.query in stored:
            vector = stored[args.query]
        else:
            embedder = embedder or BgeEmbedder(model, device=args.device)
            vector = numpy.asarray(embedder.encode([args.query]))[0]
        for sim, term, root, tier, reason in neighbours.similar(db, vector, model, args.top):
            print('\t'.join((f'{sim:.3f}', term, root or '-', tier or '-', reason or '-')))
    finally:
        db.close()


def show_topic(path, root):
    """Read-only: never creates the file or the table."""
    db = read_only(path)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_topic'").fetchone():
            return '(no description)'
        row = db.execute('SELECT description FROM root_topic WHERE root=?', (root,)).fetchone()
        return row[0] if row else '(no description)'
    finally:
        db.close()


def report(log, line):
    """stderr for a console run; a log file for the hidden scheduled task (pythonw has no console)."""
    if sys.stderr is not None:
        print(line, file=sys.stderr)
    if log:
        stamp = datetime.datetime.now().isoformat(timespec='seconds')
        with open(log, 'a', encoding='utf-8') as f:
            f.write(f'{stamp} {line}\n')


if __name__ == '__main__':
    main()
