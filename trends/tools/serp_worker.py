"""Check weighted queries in unpersonalized US Google Search."""

import argparse
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

from trends import paths
from trends.db import schema, serp_store
from trends.db.query_store import normalize_term

SOURCE_ERRORS = {
    'unverified_personalization',
    'unverified_google_location',
    'unverified_location_or_device',
    'missing_google_html',
}
DATABASE = paths.database()
# Keep location, language and device constant across checks.
LOCATION = 'Austin, Texas, United States'
URL = 'https://serpapi.com/search.json'
FOOTER_LABEL = 'Results are not personalized'


class GoogleFooter(HTMLParser):
    void_tags = {
        'area',
        'base',
        'br',
        'col',
        'embed',
        'hr',
        'img',
        'input',
        'link',
        'meta',
        'param',
        'source',
        'track',
        'wbr',
    }

    def __init__(self):
        super().__init__()
        self.stack = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.void_tags:
            return
        attrs = dict(attrs)
        parent_footer, parent_hidden = self.stack[-1][1:] if self.stack else (False, False)
        footer = parent_footer or tag == 'footer' or attrs.get('id') in ('sfooter', 'fbar')
        hidden = (
            parent_hidden
            or tag in ('script', 'style', 'template', 'noscript')
            or 'hidden' in attrs
            or attrs.get('aria-hidden') == 'true'
            or re.search(r'display\s*:\s*none', attrs.get('style') or '', re.I)
        )
        self.stack.append((tag, footer, hidden))

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self.stack and self.stack[-1][1] and not self.stack[-1][2] and data.strip():
            self.parts.append(data.strip())


def verify_footer(html):
    parser = GoogleFooter()
    parser.feed(html)
    footer = ' '.join(' '.join(parser.parts).split())
    if FOOTER_LABEL not in footer or 'Results are personalized' in footer:
        raise ValueError('unverified_personalization')
    if "Can't determine location" in footer or not re.search(r'\bAustin\s*,\s*(Texas|TX)\b', footer, re.I):
        raise ValueError('unverified_google_location')


def landing_host(url):
    if not isinstance(url, str):
        return ''
    parsed = urlsplit(url)
    return (parsed.hostname or '').rstrip('.').lower() if parsed.scheme in ('https', 'http') else ''


def result_item(item):
    rank = item.get('position')
    url = item.get('link')
    host = landing_host(url)
    if type(rank) is not int or rank < 1 or not host:
        raise ValueError('invalid_result')
    return dict(
        rank=rank,
        url=url,
        title=item.get('title'),
        domain=host,
        fiverr=host == 'fiverr.com' or host.endswith('.fiverr.com'),
    )


def ad_item(item):
    url = item.get('link')
    host = landing_host(url)
    if not host or host in ('google.com', 'www.google.com', 'googleadservices.com', 'www.googleadservices.com'):
        # Use the visible advertiser domain when the landing page URL is missing.
        url = None
        display = (item.get('displayed_link') or '').split()
        if display:
            host = landing_host(display[0]) or landing_host('https://' + display[0])
    rank = item.get('position')
    if type(rank) is not int or rank < 1 or not host:
        raise ValueError('invalid_ad')
    return dict(
        rank=rank,
        block=item.get('block_position'),
        url=url,
        title=item.get('title'),
        domain=host,
        fiverr=host == 'fiverr.com' or host.endswith('.fiverr.com'),
    )


def parse(payload, html, term, now):
    meta = payload.get('search_metadata', {})
    params = payload.get('search_parameters', {})
    location = ','.join(word.strip() for word in params.get('location_used', '').split(','))
    if meta.get('status') != 'Success' or params.get('q') != term:
        raise ValueError('wrong_query_or_failed_search')
    if location != LOCATION.replace(', ', ',') or tuple(
        params.get(key) for key in ('engine', 'google_domain', 'hl', 'gl', 'device')
    ) != ('google', 'google.com', 'en', 'us', 'desktop'):
        raise ValueError('unverified_location_or_device')
    verify_footer(html)
    checked_at = datetime.strptime(meta['created_at'], '%Y-%m-%d %H:%M:%S UTC').replace(tzinfo=UTC).timestamp()
    if abs(checked_at - now) > 300:
        raise ValueError('stale_serp')
    if payload.get('search_information', {}).get('spelling_fix'):
        raise ValueError('corrected_query')
    organic = sorted((result_item(item) for item in payload['organic_results']), key=lambda item: item['rank'])[:10]
    if len(organic) < 3 or [item['rank'] for item in organic] != list(range(1, len(organic) + 1)):
        raise ValueError('missing_organic_positions')
    ads = [ad_item(item) for item in payload.get('ads', [])]
    return dict(checked_at=checked_at, source_id=meta['id'], location=LOCATION, organic=organic, ads=ads)


def read_url(url):
    with urlopen(url, timeout=45) as response:
        return response.read()


def fetch(term, api_key):
    params = dict(
        engine='google',
        q=term,
        location=LOCATION,
        google_domain='google.com',
        gl='us',
        hl='en',
        device='desktop',
        no_cache='true',
        api_key=api_key,
    )
    payload = json.loads(read_url(f'{URL}?{urlencode(params)}'))
    meta = payload.get('search_metadata', {})
    archive = meta.get('raw_html_file', '')
    source_id = meta.get('id', '')
    if not re.fullmatch(r'[0-9a-f]+', source_id) or not re.fullmatch(
        rf'https://serpapi\.com/searches/[0-9a-f]+/{source_id}\.html', archive
    ):
        raise ValueError('missing_google_html')
    html = read_url(archive).decode('utf-8', errors='replace')
    return parse(payload, html, term, time.time())


def step(db, fetcher):
    job = serp_store.claim(db, time.time())
    if job is None:
        return 'idle'
    try:
        sample = fetcher(job[0])
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        reason = str(exc) if type(exc) is ValueError and re.fullmatch('[a-z_]+', str(exc)) else type(exc).__name__
        serp_store.fail(db, job, reason)
        print(json.dumps(dict(status='failed', term=job[0], error=reason), ensure_ascii=False), flush=True)
        if reason in SOURCE_ERRORS or (isinstance(exc, HTTPError) and exc.code in (401, 403)):
            return 'source_unavailable'
        return 'failed'
    if not serp_store.save(db, job, sample):
        serp_store.fail(db, job, 'duplicate_or_removed')
        return 'failed'
    print(json.dumps(dict(status='saved', term=job[0]), ensure_ascii=False), flush=True)
    return 'saved'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument('--run', action='store_true')
    actions.add_argument('--once', action='store_true')
    actions.add_argument('--report', action='store_true')
    parser.add_argument('--term', type=normalize_term)
    parser.add_argument('--ads-only', action='store_true')
    args = parser.parse_args()
    if (args.term or args.ads_only) and not args.report:
        parser.error('--term and --ads-only require --report')
    api_key = os.environ.get('SERPAPI_API_KEY')
    if not args.report and not api_key:
        parser.error('SERPAPI_API_KEY is missing')
    if not args.report and DATABASE.is_file():
        # The same path as the worker and the panel: one copy, then the missing migrations (ADR-0024).
        schema.prepare(DATABASE)
    mode = 'ro' if args.report else 'rw'
    with closing(sqlite3.connect(f'{DATABASE.as_uri()}?mode={mode}', uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        if args.report:
            report = serp_store.report(db, time.time() - serp_store.FRESH_SECONDS, args.term, ads_only=args.ads_only)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        while True:
            result = step(db, lambda term: fetch(term, api_key))
            if result == 'source_unavailable':
                return 2
            if args.once:
                return int(result == 'failed')
            if result != 'saved':
                time.sleep(300 if result == 'failed' else 60)


if __name__ == '__main__':
    raise SystemExit(main())
