"""python -m analyst.experiments.serp fetch|report — see analyst/experiments/serp/__init__.py.

fetch   one Google page per sample query (US, English, desktop) and one Google Ads
        figures task for the whole sample; answers are kept under
        data/experiments/serp/ and never bought twice. Needs DATAFORSEO_LOGIN and
        DATAFORSEO_PASSWORD in the environment; stops at --budget-usd.
report  reads only the kept answers: a table per query and how well each signal
        separates `person` from `tool` (AUC); --db adds Jev's live verdicts.
"""

import argparse
import base64
import csv
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

from analyst.experiments.serp import signals

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUT = ROOT / 'data' / 'experiments' / 'serp'
API = 'https://api.dataforseo.com/v3'
WHERE = dict(location_code=2840, language_code='en')  # United States, English
SERP_PRICE = 0.002  # live, depth 10; the answer's own `cost` is what is counted
ADS_PRICE = 0.09


def sample(version):
    with open(HERE / f'sample_{version}.csv', encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


def safe(term):
    return ''.join(c if c.isalnum() else '_' for c in term)[:80]


def post(path, task):
    login, password = os.environ.get('DATAFORSEO_LOGIN'), os.environ.get('DATAFORSEO_PASSWORD')
    if not login or not password:
        raise SystemExit('DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD are missing')
    auth = base64.b64encode(f'{login}:{password}'.encode()).decode()
    req = urllib.request.Request(
        API + path,
        json.dumps([task]).encode(),
        method='POST',
        headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as answer:
            return json.loads(answer.read())
    except urllib.error.HTTPError as error:  # DataForSEO explains a refusal in the body
        try:
            body = json.loads(error.read())
            reason = f"{body.get('status_code')} {body.get('status_message')}"
        except ValueError:
            reason = ''
        raise SystemExit(f'DataForSEO answered HTTP {error.code}: {reason}') from None


def fetch(args):
    rows = sample(args.sample)[: args.limit]
    folder = OUT / args.sample
    (folder / 'serp').mkdir(parents=True, exist_ok=True)
    spent = 0.0
    ads_file = folder / 'ads.json'
    if not ads_file.exists() and not args.no_ads:
        if ADS_PRICE > args.budget_usd:
            print(json.dumps(dict(stopped='budget', need=ADS_PRICE)), flush=True)
            return 0
        answer = post('/keywords_data/google_ads/search_volume/live', dict(keywords=[r['term'] for r in rows], **WHERE))
        ads_file.write_text(json.dumps(answer, ensure_ascii=False), encoding='utf-8')
        spent += answer.get('cost') or ADS_PRICE
        print(json.dumps(dict(ads='saved', cost=answer.get('cost'))), flush=True)
    for r in rows:
        path = folder / 'serp' / (safe(r['term']) + '.json')
        if path.exists():
            continue
        if spent + SERP_PRICE > args.budget_usd:
            print(json.dumps(dict(stopped='budget', spent=round(spent, 4))), flush=True)
            return 0
        answer = post(
            '/serp/google/organic/live/advanced', dict(keyword=r['term'], device='desktop', depth=10, **WHERE)
        )
        spent += answer.get('cost') or SERP_PRICE
        try:
            signals.serp(answer)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            print(json.dumps(dict(term=r['term'], error=str(exc))), flush=True)
            continue
        path.write_text(json.dumps(answer, ensure_ascii=False), encoding='utf-8')
        print(json.dumps(dict(term=r['term'], saved=True)), flush=True)
    print(json.dumps(dict(done=True, spent=round(spent, 4))), flush=True)
    return 0


def jev(db, root='ai video'):
    """term -> Jev's label for the root from the `mark` table (#80): its own answer, else a neighbour's."""
    if not db:
        return {}
    con = sqlite3.connect(f'file:{Path(db).as_posix()}?mode=ro', uri=True)
    try:
        rows = con.execute(
            "SELECT term, name, label FROM mark WHERE root=? AND name IN ('jev', 'jev_neighbour') "
            "AND label IS NOT NULL ORDER BY name DESC",
            (root,),
        )
        return dict((term, label) for term, _, label in rows)  # 'jev' comes last and wins
    finally:
        con.close()


def table(version, db=None):
    folder = OUT / version
    figures = {}
    if (folder / 'ads.json').exists():
        figures = signals.volumes(json.loads((folder / 'ads.json').read_text(encoding='utf-8')))
    labels = jev(db)
    out = []
    for r in sample(version):
        path = folder / 'serp' / (safe(r['term']) + '.json')
        if not path.exists():
            continue
        page = signals.serp(json.loads(path.read_text(encoding='utf-8')))
        f = signals.features(page, figures.get(r['term']))
        out.append(
            dict(
                term=r['term'],
                label=r['label'],
                jev=labels.get(r['term'], ''),
                **f,
                top=' '.join(f"{signals.kind(i)[0]}:{i['domain']}" for i in page['organic'][:5]),
            )
        )
    return out


def report(args):
    rows = table(args.sample, args.db)
    if not rows:
        raise SystemExit('nothing fetched yet')
    keys = [
        'score',
        'person_share',
        'tool_share',
        'marketplace',
        'ads',
        'ads_person',
        'cpc',
        'high_top_of_page_bid',
        'competition_index',
        'search_volume',
    ]
    print('signal                  AUC person>tool  (n person / tool)')
    for k in keys:
        pos = [r[k] for r in rows if r['label'] == 'person']
        neg = [r[k] for r in rows if r['label'] == 'tool']
        a = signals.auc(pos, neg)
        print(f"{k:24}{'-' if a is None else f'{a:.3f}':>8}   ({len(pos)} / {len(neg)})")
    w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]), lineterminator='\n')
    print()
    w.writeheader()
    for r in sorted(rows, key=lambda r: -r['score']):
        w.writerow({k: round(v, 3) if isinstance(v, float) else v for k, v in r.items()})
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    f = sub.add_parser('fetch')
    f.add_argument('--sample', default='v1')
    f.add_argument('--limit', type=int)
    f.add_argument('--budget-usd', type=float, default=0.5)
    f.add_argument('--no-ads', action='store_true')
    r = sub.add_parser('report')
    r.add_argument('--sample', default='v1')
    r.add_argument('--db', help='read-only copy of the queue database for Jev verdicts')
    args = p.parse_args(argv)
    return fetch(args) if args.cmd == 'fetch' else report(args)


if __name__ == '__main__':
    raise SystemExit(main())
