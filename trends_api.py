"""Google Trends Explore client using one warmed HTTP session per Hub lease."""
import json

import pandas as pd

BASE = 'https://trends.google.com'


def protected_json(response):
    response.raise_for_status()
    # Google prefixes JSON with an XSSI guard. Do not interpret an HTML challenge
    # as an empty successful response.
    text = response.text
    if text.startswith(")]}'"):
        text = text.split('\n', 1)[1]
    result = json.loads(text)
    if not isinstance(result, dict):
        raise ValueError('Unexpected Google Trends response')
    return result


def parse_timeline(data, terms):
    rows = data.get('default', {}).get('timelineData', [])
    if not rows:
        raise ValueError('Google returned an empty timeline')
    records = []
    for row in rows:
        values = row.get('value', [])
        if len(values) != len(terms):
            raise ValueError('Google timeline query count mismatch')
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100 for v in values):
            raise ValueError('Google returned invalid interest indices')
        record = dict(zip(terms, values))
        record['date'] = pd.to_datetime(int(row['time']), unit='s', utc=True).tz_localize(None)
        partial = row.get('isPartial', False)
        record['isPartial'] = any(partial) if isinstance(partial, list) else bool(partial)
        records.append(record)
    frame = pd.DataFrame(records).set_index('date')
    if frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
        raise ValueError('Google timeline dates must be unique and ordered')
    return frame


def fetch_timeline(http, terms, timeframe, geo, observe=None):
    if not 1 <= len(terms) <= 5 or len(set(terms)) != len(terms):
        raise ValueError('Supply one to five distinct queries')
    # Obtain cookies on this route only; never import browser/account cookies or
    # reuse cookies after the Hub lease expires.
    notify(observe, 'warmup')
    response = http.get(BASE + '/trends/', params={'geo': geo or 'US'}, timeout=45)
    response.raise_for_status()
    request = {'comparisonItem': [{'keyword': term, 'time': timeframe, 'geo': geo} for term in terms],
               'category': 0, 'property': ''}
    notify(observe, 'explore')
    widgets = protected_json(http.get(BASE + '/trends/api/explore',
        params={'hl': 'en-US', 'tz': 0, 'req': json.dumps(request)}, timeout=45)).get('widgets', [])
    widget = next((w for w in widgets if w.get('id') == 'TIMESERIES'), None)
    if widget is None:
        raise ValueError('Google returned no TIMESERIES widget')
    notify(observe, 'timeline')
    data = protected_json(http.get(BASE + '/trends/api/widgetdata/multiline',
        params={'hl': 'en-US', 'tz': 0, 'req': json.dumps(widget['request']), 'token': widget['token']}, timeout=45))
    return parse_timeline(data, terms)


def notify(observe, name):
    try:
        if observe is not None:
            observe(name)
    except Exception:
        pass
