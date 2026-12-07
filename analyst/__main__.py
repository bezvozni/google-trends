"""python -m analyst --db PATH [--limit N] [--budget-usd 0.10] [--no-judge]

Runs cascade B over nodes without a final verdict. Uses TYPESAFE_API_KEY from
the environment for the grey zone; without it grey nodes wait for a later run.
"""
import argparse
import datetime
import sys
import traceback

from . import cascade
from .embed import BgeEmbedder
from .graph import Graph
from .judge import JevJudge
from .schema import connect


def main(argv=None):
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
