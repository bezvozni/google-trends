"""python -m analyst --db PATH [--limit N] [--budget-usd 0.10] [--no-judge]
python -m analyst topic --db PATH "<root>" ["<description>"]

Runs cascade B over nodes without a final verdict. Uses TYPESAFE_API_KEY from
the environment for the grey zone; without it grey nodes wait for a later run.

``topic`` stores what a root's research topic means (table root_topic); the
judge question then carries it. Without a description it prints the stored one.
A changed description makes the judge ask that root's grey nodes again.
"""
import argparse
import datetime
import os
import sqlite3
import sys
import time
import traceback
from urllib.request import pathname2url

from . import cascade
from .embed import BgeEmbedder
from .graph import Graph
from .judge import JevJudge
from .schema import connect, set_topic


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ['topic']:
        return topic(argv[1:])
    parser = argparse.ArgumentParser(prog='analyst')
    parser.add_argument('--db', required=True)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--budget-usd', type=float, default=0.10, help='Jev spending cap for this run')
    parser.add_argument('--lo', type=float, default=cascade.LO)
    parser.add_argument('--hi', type=float, default=cascade.HI)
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
    return cascade.run(db, Graph(db), BgeEmbedder(device=args.device), judge, args.lo, args.hi, args.limit,
                       key_missing=key_missing)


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
    print('topic of %r saved; %d judge answers will be asked again%s' % (
        args.root, forgotten, '' if known else ' (no such root in the queue yet)'))


def show_topic(path, root):
    """Read-only: never creates the file or the table."""
    if not os.path.isfile(path):
        raise SystemExit('no database at %s' % path)
    db = sqlite3.connect('file:%s?mode=ro' % pathname2url(os.path.abspath(path)), uri=True)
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
            f.write('%s %s\n' % (stamp, line))


if __name__ == '__main__':
    main()
