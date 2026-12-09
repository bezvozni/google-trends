"""Evaluate an installed TrendsPy without changing the collector, Hub or queue.

Default: saved responses and synthetic error probes, with network disabled.
--live-direct: one separate Chrome-profile session, no Hub lease or fallback.
"""
import argparse
from copy import deepcopy
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import pandas as pd
from requests import Response
from trendspy import Trends
from trendspy.converter import TrendsDataConverter
from trends.google.google_response import check_response, error_state
from trends.google.trends_api import fetch_timeline, parse_timeline, protected_json


class SessionTrends(Trends):
    """Evaluation-only transport seam: caller owns the session and its lifetime."""
    def __init__(self, http):
        super().__init__(language="en", tzs=0, request_delay=0, max_retries=1)
        self.session.close()
        self.session = http

    def _get(self, url, params=None, headers=None):
        response = self.session.get(url, params=params, headers=headers, timeout=30)
        check_response(response)
        return response


def response(status=200, text='{}', content_type='application/json'):
    result = Response()
    result.status_code = status
    result.url = 'https://trends.google.com/trends/api/explore'
    result.headers['Content-Type'] = content_type
    result._content = text.encode()
    return result


def offline():
    result = {}
    original = ROOT / 'tests/fixtures/collector/api-live-response.json'
    raw = json.loads(original.read_text(encoding='utf-8-sig'))
    labels = ['series_0', 'series_1']  # Position labels only; original terms are unknown.
    own = parse_timeline(raw, labels)
    library = TrendsDataConverter.interest_over_time(raw, labels)
    units = {'existing': str(own.index.dtype), 'trendspy': str(library.index.dtype)}
    own.index = own.index.as_unit('ns')
    library.index = library.index.as_unit('ns')
    pd.testing.assert_frame_equal(own, library, check_names=False, check_dtype=False)
    result['real_timeline'] = {'equal': True, 'rows': len(own), 'complete': int((~own.isPartial).sum()),
                               'original_index_units': units,
                               'source_sha256': hashlib.sha256(original.read_bytes()).hexdigest()}
    from trends.paths import database
    uri = database().resolve().as_uri() + '?mode=ro'
    with sqlite3.connect(uri, uri=True) as db:
        row = db.execute('SELECT payload FROM related_response WHERE id=4').fetchone()
    related = json.loads(row[0])
    converted = TrendsDataConverter.related_queries(related)
    for index, name in enumerate(['top', 'rising']):
        items = related['default']['rankedList'][index]['rankedKeyword']
        assert converted[name][['query', 'value']].to_dict('records') == [
            {'query': item['query'], 'value': item['value']} for item in items]
    result['real_related'] = {'top': len(converted['top']), 'rising': len(converted['rising']),
                              'query_values_equal': True, 'formattedValue_preserved': 'formattedValue' in converted['rising'],
                              'payload_sha256': hashlib.sha256(row[0].encode()).hexdigest()}
    malformed = deepcopy(raw)
    malformed['default']['timelineData'][0]['value'][0] = 101
    try:
        parse_timeline(malformed, labels)
        raise AssertionError('Existing validator accepted >100')
    except ValueError:
        pass
    accepted = TrendsDataConverter.interest_over_time(malformed, labels)
    result['invalid_101'] = {'existing_rejects': True, 'trendspy_accepts': int(accepted.iloc[0, 0]) == 101}

    class StopProbe(BaseException):
        pass

    class Replay:
        def __init__(self, status=200, text='{}', guarded=False):
            self.calls = 0
            self.status, self.text, self.guarded = status, text, guarded

        def get(self, *args, **kwargs):
            self.calls += 1
            if self.calls > 3:
                raise StopProbe()
            item = response(self.status, self.text)
            if self.guarded:
                check_response(item)
            return item

    native = Trends(request_delay=0, max_retries=1)
    native.session.close()
    fake = Replay(500)
    native.session = fake
    stopped_by_guard = False
    with patch('trendspy.client.sleep'):
        try:
            native._get('https://trends.google.com/trends/api/explore')
        except StopProbe:
            stopped_by_guard = True
        except Exception:
            pass
    result['native_500'] = {'configured_max_retries': 1, 'attempts': fake.calls - int(stopped_by_guard),
                            'bounded_by_library': not stopped_by_guard}
    challenge = '<form id="captcha-form" action="/sorry/index"></form>'
    native.session = Replay(200, challenge, guarded=True)
    with patch('trendspy.client.sleep'):
        try:
            native._get('https://trends.google.com/trends/api/explore')
        except Exception as error:
            result['native_guarded_captcha'] = {'error_type': type(error).__name__, 'state': error_state(error)}
    safe = SessionTrends(Replay(200, challenge))
    try:
        safe._get('https://trends.google.com/trends/api/explore')
    except Exception as error:
        result['adapted_captcha'] = {'error_type': type(error).__name__, 'state': error_state(error)}
    assert result['adapted_captcha']['state'] == 'captcha_required'
    safe = SessionTrends(Replay(500))
    try:
        safe._get('https://trends.google.com/trends/api/explore')
    except Exception:
        pass
    assert safe.session.calls == 1
    result['adapted_500'] = {'attempts': safe.session.calls}
    return result


def live_direct():
    from curl_cffi import requests
    result = {'transport': 'direct; curl_cffi Chrome; one caller-owned session; no Hub', 'trace': []}
    with requests.Session(impersonate='chrome', trust_env=False, timeout=30) as http:
        class Trace:
            def get(self, url, **kwargs):
                kwargs.setdefault('timeout', 30)
                item = http.get(url, **kwargs)
                result['trace'].append({'path': urlsplit(url).path, 'http': item.status_code})
                return item

        session = Trace()
        phase = 'existing_timeline'
        try:
            existing = fetch_timeline(session, ['ugc creator'], 'today 12-m', 'US')
            result[phase] = {'rows': len(existing), 'complete': int((~existing.isPartial).sum())}
            phase = 'trendspy_timeline'
            client = SessionTrends(session)
            token, payload = client.interest_over_time('ugc creator', geo='US', timeframe='today 12-m', return_raw=True)
            checked = parse_timeline(payload, ['ugc creator'])
            result[phase] = {'rows': len(checked), 'complete': int((~checked.isPartial).sum()),
                             'same_dates_as_existing': checked.index.equals(existing.index),
                             'same_values_as_existing': checked['ugc creator'].equals(existing['ugc creator'])}
            phase = 'trendspy_related'
            token, payload = client.related_queries('ugc creator', geo='US', timeframe='today 12-m', return_raw=True)
            lists = payload['default']['rankedList']
            result[phase] = {'top': len(lists[0]['rankedKeyword']), 'rising': len(lists[1]['rankedKeyword'])}
        except Exception as error:
            result['failure'] = {'phase': phase, 'error_type': type(error).__name__, 'state': error_state(error),
                                 'http': getattr(getattr(error, 'response', None), 'status_code', None)}
    return result


def live_related():
    """Compare related endpoints on the same new session, without retrying either."""
    from curl_cffi import requests
    result = {'transport': 'one direct curl_cffi Chrome session; no Hub', 'trace': []}
    with requests.Session(impersonate='chrome', trust_env=False, timeout=30) as http:
        class Trace:
            def get(self, url, **kwargs):
                kwargs.setdefault('timeout', 30)
                item = http.get(url, **kwargs)
                result['trace'].append({'path': urlsplit(url).path, 'http': item.status_code})
                return item

        session = Trace()
        phase = 'existing_related'
        try:
            check_response(session.get('https://trends.google.com/trends/', params={'geo': 'US'}))
            request = {'comparisonItem': [{'keyword': 'ugc creator', 'time': 'today 12-m', 'geo': 'US'}],
                       'category': 0, 'property': ''}
            explore = protected_json(session.get('https://trends.google.com/trends/api/explore',
                                                  params={'hl': 'en-US', 'tz': 0, 'req': json.dumps(request)}))
            widget = next(w for w in explore['widgets'] if w.get('id', '').startswith('RELATED_QUERIES'))
            data = protected_json(session.get('https://trends.google.com/trends/api/widgetdata/relatedsearches',
                                               params={'hl': 'en-US', 'tz': 0, 'req': json.dumps(widget['request']), 'token': widget['token']}))
            lists = data['default']['rankedList']
            result[phase] = {'top': len(lists[0]['rankedKeyword']), 'rising': len(lists[1]['rankedKeyword'])}
            phase = 'trendspy_related'
            token, data = SessionTrends(session).related_queries('ugc creator', geo='US', return_raw=True)
            lists = data['default']['rankedList']
            result[phase] = {'top': len(lists[0]['rankedKeyword']), 'rising': len(lists[1]['rankedKeyword'])}
        except Exception as error:
            result['failure'] = {'phase': phase, 'error_type': type(error).__name__, 'state': error_state(error),
                                 'http': getattr(getattr(error, 'response', None), 'status_code', None)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live-direct', action='store_true')
    parser.add_argument('--live-related', action='store_true')
    args = parser.parse_args()
    output = Path(__file__).with_name('trendspy-evaluation.json')
    if args.live_related:
        proof = json.loads(output.read_text(encoding='utf-8'))
        proof['live_related_comparison'] = live_related()
        output.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(proof['live_related_comparison'], ensure_ascii=False, indent=2))
        return
    versions = {name: importlib.metadata.version(name) for name in ['trendspy', 'curl_cffi', 'pandas']}
    proof = {'date': '2026-11-24', 'versions': versions, 'offline': offline(),
             'live': live_direct() if args.live_direct else {'status': 'not_run'},
             'limitations': 'No Hub lease, queue, paid solver or production source changes. Error probes are synthetic. Saved timeline terms are unknown.'}
    output.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(proof, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
