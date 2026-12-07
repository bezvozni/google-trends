"""Google Trends Explore client over one warmed session (a sticky Request Gateway key).

Each flow is a chain: the warmup page, Explore (it issues widget tokens bound to
the session's IP and cookies) and the widget data. When the gateway moves the key
to another session mid-chain it marks the page ``replaced: true`` (D-136); the
token of the old session is no good there, so the chain starts again from the
warmup, at most CHAIN_RESTARTS times.
"""
import json
from types import SimpleNamespace
from google_response import GoogleResponseError, check_response, response_json

import pandas as pd
from trendspy import Trends
from trendspy.client import (
    API_EXPLORE_URL,
    API_RELATED_QUERIES_URL,
    API_TIMELINE_URL,
    EMBED_TIMESERIES_URL,
)

BASE = 'https://trends.google.com'
CHAIN_RESTARTS = 2


class SessionReplaced(Exception):
    """A page after the chain's first came from a replacement session."""


def same_session(response):
    if getattr(response, 'replaced', False) is True:
        raise SessionReplaced()
    return response


def restarting(chain):
    """Run ``chain()`` again from its start while the gateway replaces its session."""
    for attempt in range(CHAIN_RESTARTS + 1):
        try:
            return chain()
        except SessionReplaced:
            if attempt == CHAIN_RESTARTS:
                raise GoogleResponseError('session_replaced', None) from None


def protected_json(response):
    result = response_json(response)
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


class _SessionTrends(Trends):
    """Trendspy query logic on the caller's session, with queue-owned retries."""

    def __init__(self, session, geo, observe=None):
        # The upstream constructor creates a requests.Session. The caller owns ours.
        self.session = session
        self._default_params = {'hl': 'en', 'tz': 0}
        self.observe = observe
        notify(observe, 'warmup')
        check_response(session.get(BASE + '/trends/', params={'geo': geo or 'US'}, timeout=45))

    def _get(self, url, params=None, headers=None):
        if url == EMBED_TIMESERIES_URL:
            notify(self.observe, 'explore')
        elif url == API_TIMELINE_URL:
            notify(self.observe, 'timeline')
        response = same_session(self.session.get(url, params=params, headers=headers, timeout=45))
        if url == API_TIMELINE_URL:
            # In 0.1.6 the upstream parser expects a single JSON line. Validate the
            # original response first so challenge/429 and truncated data stay visible.
            return SimpleNamespace(status_code=response.status_code,
                                   headers={'Content-Type': 'application/json'},
                                   text=json.dumps(protected_json(response)))
        check_response(response)
        return response

    def _extract_embedded_data(self, text):
        widget = super()._extract_embedded_data(text)
        if not isinstance(widget, dict):
            raise GoogleResponseError('invalid_api', None)
        return widget


def fetch_timeline(http, terms, timeframe, geo, observe=None):
    if not 1 <= len(terms) <= 5 or len(set(terms)) != len(terms):
        raise ValueError('Supply one to five distinct queries')
    _, payload = restarting(lambda: _SessionTrends(http, geo, observe).interest_over_time(
        list(terms), timeframe=timeframe, geo=geo, return_raw=True))
    return parse_timeline(payload, terms)


def fetch_related_queries(http, term, timeframe, geo):
    """Read the related widget through the Google Trends Explore page flow."""
    return restarting(lambda: _related_queries(http, term, timeframe, geo))


def _related_queries(http, term, timeframe, geo):
    params = {'hl': 'en-US', 'tz': 0}
    request = {
        'comparisonItem': [{'keyword': term, 'time': timeframe, 'geo': geo}],
        'category': 0, 'property': '',
    }
    check_response(http.get(BASE + '/trends/', params={'geo': geo or 'US'}, timeout=45))
    response = same_session(http.get(API_EXPLORE_URL, params={**params, 'req': json.dumps(request)}, timeout=45))
    explore = protected_json(response)
    widgets = explore.get('widgets')
    if not isinstance(widgets, list):
        raise GoogleResponseError('invalid_related_widget', response)
    widget = next((item for item in widgets if isinstance(item, dict)
                   and (item.get('id') == 'RELATED_QUERIES'
                        or str(item.get('id')).startswith('RELATED_QUERIES_'))), None)
    if widget is None:
        raise GoogleResponseError('invalid_related_widget', response)
    widget_request = widget.get('request')
    token = widget.get('token')
    if not isinstance(widget_request, dict) or not isinstance(token, str) or not token:
        raise GoogleResponseError('invalid_related_widget', response)
    if (widget_request.get('userConfig') or {}).get('userType') == 'USER_TYPE_EMBED_OVER_QUOTA':
        raise GoogleResponseError('embed_quota', response)
    return protected_json(same_session(http.get(API_RELATED_QUERIES_URL, params={
        **params, 'req': json.dumps(widget_request), 'token': token,
    }, timeout=45)))


def notify(observe, name):
    try:
        if observe is not None:
            observe(name)
    except Exception:
        pass


def comparison_events(http, terms, timeframe, geo, related_terms, timeline=True, observe=None):
    """Yield saved-stage candidates from one Explore response and one caller session."""
    if not 1 <= len(terms) <= 5 or len(set(terms)) != len(terms):
        raise ValueError('Supply one to five distinct queries')
    if not set(related_terms) <= set(terms):
        raise ValueError('Related parents must belong to this comparison')
    params = {'hl': 'en-US', 'tz': 0}
    request = {
        'comparisonItem': [{'keyword': term, 'time': timeframe, 'geo': geo} for term in terms],
        'category': 0, 'property': '',
    }
    state = {}

    def explore():
        notify(observe, 'warmup')
        check_response(http.get(BASE + '/trends/', params={'geo': geo or 'US'}, timeout=45))
        notify(observe, 'explore')
        response = same_session(http.get(API_EXPLORE_URL, params={**params, 'req': json.dumps(request)}, timeout=45))
        widgets = protected_json(response).get('widgets')
        if not isinstance(widgets, list):
            raise GoogleResponseError('invalid_api', response)
        state.update(response=response, widgets=widgets, parents=None)

    def related_parents(widgets, response):
        parents = {}
        for widget in widgets:
            if not isinstance(widget, dict) or not str(widget.get('id', '')).startswith('RELATED_QUERIES'):
                continue
            keywords = (widget.get('request', {}).get('restriction', {})
                        .get('complexKeywordsRestriction', {}).get('keyword', []))
            if not isinstance(keywords, list) or len(keywords) != 1 or not isinstance(keywords[0], dict):
                continue
            term = keywords[0].get('value')
            if isinstance(term, str) and term in related_terms:
                if term in parents:
                    raise GoogleResponseError('ambiguous_related_parent', response)
                parents[term] = widget
        return parents

    def parents():
        # Read when the first related widget is needed: the timeline comes first.
        if state['parents'] is None:
            state['parents'] = related_parents(state['widgets'], state['response'])
        return state['parents']

    def widget_data(find, endpoint):
        # A widget page from a replacement session: Explore again for fresh tokens.
        for attempt in range(CHAIN_RESTARTS + 1):
            response, widget = state['response'], find()
            if not isinstance(widget, dict) or not isinstance(widget.get('request'), dict):
                raise GoogleResponseError('invalid_comparison_widget', response)
            if not isinstance(widget.get('token'), str) or not widget['token']:
                raise GoogleResponseError('invalid_comparison_widget', response)
            config = widget['request'].get('userConfig') or {}
            if config.get('userType') == 'USER_TYPE_EMBED_OVER_QUOTA':
                raise GoogleResponseError('embed_quota', response)
            try:
                return protected_json(same_session(http.get(endpoint, params={
                    **params, 'req': json.dumps(widget['request']), 'token': widget['token'],
                }, timeout=45)))
            except SessionReplaced:
                if attempt == CHAIN_RESTARTS:
                    raise GoogleResponseError('session_replaced', None) from None
                restarting(explore)

    restarting(explore)
    if timeline:
        notify(observe, 'timeline')
        yield 'timeline', None, parse_timeline(widget_data(
            lambda: next((w for w in state['widgets'] if isinstance(w, dict) and w.get('id') == 'TIMESERIES'), None),
            API_TIMELINE_URL), terms)

    for term in related_terms:
        notify(observe, 'related queries')
        yield 'related', term, widget_data(lambda: parents().get(term), API_RELATED_QUERIES_URL)
