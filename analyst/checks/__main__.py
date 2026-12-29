"""python -m analyst.checks --db PATH [--root "ai video"] [--limit 50] [--budget-usd 0.5]
                          [--fresh-days 30] [--provider dataforseo] [--raw-dir DIR]

Checks the heaviest main-tier queries without a fresh check: Google results page and Google Ads
figures, stored as marks (see analyst/checks/run.py). A manual step: it starts nothing else and
spends at most --budget-usd. Keys come from the environment (DATAFORSEO_LOGIN, DATAFORSEO_PASSWORD).
Raw answers go to --raw-dir, by default a folder `checks` next to the database.
"""

import argparse
import json
import os
import sys

from trends.db import schema

from . import run
from .providers import PROVIDERS, CheckError


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m analyst.checks', description=__doc__.split('\n\n')[1])
    parser.add_argument('--db', required=True)
    parser.add_argument('--root', help='only main-tier queries of this root')
    parser.add_argument('--limit', type=int, default=50, help='queries per kind of check')
    parser.add_argument('--budget-usd', type=float, default=0.5)
    parser.add_argument('--fresh-days', type=float, default=run.FRESH_DAYS)
    parser.add_argument('--provider', choices=sorted(PROVIDERS), default='dataforseo')
    parser.add_argument('--raw-dir')
    args = parser.parse_args(argv)
    if not os.path.isfile(args.db):
        raise SystemExit(f'no database at {args.db}')
    try:
        provider = PROVIDERS[args.provider].from_environment()
    except CheckError as error:
        raise SystemExit(str(error)) from None
    from analyst.schema import connect

    db = connect(args.db)
    try:
        schema.ensure_mark(db)
        raw_dir = args.raw_dir or os.path.join(os.path.dirname(os.path.abspath(args.db)), 'checks')
        result = run.run(
            db,
            provider,
            args.root,
            args.limit,
            args.budget_usd,
            args.fresh_days,
            raw_dir,
            log=lambda line: print(line, file=sys.stderr, flush=True),
        )
    finally:
        db.close()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if not result['stopped'] or result['stopped'] == 'budget' else 2


if __name__ == '__main__':
    raise SystemExit(main())
