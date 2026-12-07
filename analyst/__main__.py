"""python -m analyst --db PATH [--limit N] [--budget-usd 0.10] [--no-judge]

Runs cascade B over nodes without a final verdict. Uses TYPESAFE_API_KEY from
the environment for the grey zone; without it grey nodes wait for a later run.
"""
import argparse
import sys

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
    args = parser.parse_args(argv)
    db = connect(args.db)
    judge = None if args.no_judge else JevJudge.from_environment(args.budget_usd)
    if judge is None and not args.no_judge:
        print('TYPESAFE_API_KEY is not set: grey nodes wait for a later run', file=sys.stderr)
    result = cascade.run(db, Graph(db), BgeEmbedder(device=args.device), judge, args.lo, args.hi, args.limit)
    print(result)


if __name__ == '__main__':
    main()
