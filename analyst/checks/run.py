"""Pick promising queries, check them with a provider, store the facts as marks (issue #20).

Which queries: those the analyst put in the ``main`` tier (of one root, or of any) that have no
fresh check of this kind yet, Jev's «yes» first, then by Trends weight (``pick``). A results page is checked per
query; Google Ads figures come in one call for all picked queries. The run stops before it
would pass its budget: a call is counted at the service's reported cost, at least the listed
price, and a failed call at the listed price.

Marks (``root=''``: a fact about the phrase, not about a root; ``source`` = provider,
``version`` = ``METHOD``):

- ``serp_person_share``, ``serp_tool_share``, ``serp_jobs_share``: shares of the organic top 10
  (``signals.kind``); ``serp_score`` = person share - tool share (+ ads), detail = top 5 sites;
- ``cpc``, ``cpc_high_bid``, ``volume``, ``ads_competition``: Google Ads figures; ``value``
  NULL when Google Ads has no figure for the phrase, which still counts as checked.

Raw answers are kept as files under ``raw_dir/<provider>/<day>/``, not in ``mark``.
"""

import json
import time
from datetime import UTC, datetime
from pathlib import Path

from trends.db import mark_store

from . import signals
from .providers import CheckError

METHOD = 'serp-v1'  # signals.kind lists and words; change it when they change
SERP_MARKS = ('serp_person_share', 'serp_tool_share', 'serp_jobs_share', 'serp_score')
ADS_MARKS = {
    'cpc': 'cpc',
    'cpc_high_bid': 'high_top_of_page_bid',
    'volume': 'search_volume',
    'ads_competition': 'competition_index',
}  # mark name -> signals.volumes key
FRESH_DAYS = 30


def pick(db, kind, root=None, limit=50, since=0.0):
    """Main-tier queries without a mark of this kind since ``since``: Jev's «yes» first, then
    «adjacent», then the rest, each by Trends weight; Jev's own answer wins over a neighbour's.
    By weight alone the top of «ai video» (14k main nodes on 2026-12-29) is chatgpt, microsoft,
    gemini: brands, not the topic."""
    probe = 'serp_score' if kind == 'serp' else 'cpc'
    sql = """
        SELECT d.term FROM decision d
        LEFT JOIN weight w ON w.term = d.term
        LEFT JOIN mark j ON j.term = d.term AND j.root = d.root AND j.name = 'jev'
        LEFT JOIN mark n ON n.term = d.term AND n.root = d.root AND n.name = 'jev_neighbour'
        WHERE d.tier = 'main' AND (? IS NULL OR d.root = ?)
          AND NOT EXISTS (SELECT 1 FROM mark m WHERE m.term = d.term AND m.root = '' AND m.name = ? AND m.at >= ?)
        GROUP BY d.term
        ORDER BY min(CASE coalesce(j.label, n.label) WHEN 'yes' THEN 0 WHEN 'adjacent' THEN 1 ELSE 2 END),
                 max(w.value) IS NULL, max(w.value) DESC, d.term
        LIMIT ?"""
    return [t for (t,) in db.execute(sql, (root, root, probe, since, limit))]


def safe(term):
    return ''.join(c if c.isalnum() else '_' for c in term)[:80]


def keep(raw_dir, provider, kind, term, raw, now):
    if raw_dir is None:
        return
    moment = datetime.fromtimestamp(now, UTC)
    folder = Path(raw_dir) / provider / moment.date().isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = moment.strftime('%H%M%S%f')  # a second run the same day keeps the first one's answers
    (folder / f'{kind}-{safe(term)}-{stamp}.json').write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')


def cost(raw, listed):
    """What a call is counted at: the service's own figure when it gives one, never below the
    listed price (a call that failed or broke off is counted at the listed price)."""
    told = raw.get('cost') if isinstance(raw, dict) else None
    return max(listed, told) if isinstance(told, int | float) else listed


def serp_marks(term, page, source, at):
    f = signals.features(page)
    top = ' '.join(f"{signals.kind(i)[0]}:{i['domain']}" for i in page['organic'][:5])
    rows = [(term, '', name, f[name.removeprefix('serp_')], None, None, source, METHOD, at) for name in SERP_MARKS[:3]]
    rows.append((term, '', 'serp_score', f['score'], None, top, source, METHOD, at))
    return rows


def ads_marks(term, figures, source, at):
    figures = figures or {}
    return [(term, '', name, figures.get(key), None, None, source, METHOD, at) for name, key in ADS_MARKS.items()]


def run(
    db, provider, root=None, limit=50, budget_usd=0.5, fresh_days=FRESH_DAYS, raw_dir=None, now=time.time, log=print
):
    """Check up to ``limit`` queries per kind within ``budget_usd``. Returns a summary dict."""
    since = now() - fresh_days * 86400
    spent, out = 0.0, dict(provider=provider.name, serp=0, ads=0, failed=0, spent=0.0, stopped=None)
    if 'ads' in provider.can:
        terms = pick(db, 'ads', root, min(limit, getattr(provider, 'MAX_TERMS', limit)), since)
        if terms and provider.ads_price > budget_usd:
            out['stopped'] = 'budget'
        elif terms:
            try:
                figures, raw = provider.ads(terms)
            except CheckError as error:
                spent += provider.ads_price  # it may have been charged
                log(f'ads: {error}')
                out['failed'] += 1
                if error.fatal:
                    out['stopped'] = str(error)
                    out['spent'] = round(spent, 4)
                    return out
            else:
                spent += cost(raw, provider.ads_price)
                at = now()
                keep(raw_dir, provider.name, 'ads', 'batch', raw, at)
                with db:
                    mark_store.put(db, [r for t in terms for r in ads_marks(t, figures.get(t), provider.name, at)])
                out['ads'] = len(terms)
    if 'serp' in provider.can:
        guess = provider.serp_price  # the next page costs what the last one was counted at
        for term in pick(db, 'serp', root, limit, since):
            if spent + guess > budget_usd + 1e-9:
                out['stopped'] = 'budget'
                break
            try:
                page, raw = provider.serp(term)
            except CheckError as error:
                spent += provider.serp_price  # a failed live call may still be charged
                log(f'serp {term!r}: {error}')
                out['failed'] += 1
                if error.fatal:
                    out['stopped'] = str(error)
                    break
                continue
            guess = cost(raw, provider.serp_price)
            spent += guess
            at = now()
            keep(raw_dir, provider.name, 'serp', term, raw, at)
            with db:
                mark_store.put(db, serp_marks(term, page, provider.name, at))
            out['serp'] += 1
    out['spent'] = round(spent, 4)
    return out
