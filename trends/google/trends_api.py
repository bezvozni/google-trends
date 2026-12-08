"""Google Trends Explore client over one warmed session (a sticky Request Gateway key).

Each flow is a chain: the warmup page, Explore (it issues widget tokens bound to
the session's IP and cookies) and the widget data. When the gateway moves the key
to another session mid-chain it marks the page ``replaced: true`` (D-136); the
token of the old session is no good there, so the chain starts again from the
warmup, at most CHAIN_RESTARTS times.

A sticky key keeps one gateway session (IP and cookies), so the warmup page is
loaded once per key, not on every comparison (issue #69). A new key, or a key the
gateway moved to another session, is warmed again.
"""

import json
from types import SimpleNamespace

import pandas as pd
from trendspy import Trends
from trendspy.client import (
    API_EXPLORE_URL,
    API_RELATED_QUERIES_URL,
    API_TIMELINE_URL,
)

from trends.collector import observability
from trends.google.google_response import GoogleResponseError, check_response, response_json

BASE = 'https://trends.google.com'
CHAIN_RESTARTS = 2
# Sticky gateway keys whose session has loaded the warmup page (issue #69).
WARMED = set()
WARMED_MAX = 1000


class SessionReplaced(Exception):
    """A page after the chain's first came from a replacement session."""


def same_session(response):
    if getattr(response, 'replaced', False) is True:
        raise SessionReplaced()
    return response


def warm(http, geo):
    """Load the warmup page unless this sticky key's session already has (issue #69).

    A request without a key goes to any pooled session: it is always warmed.
    """
    key = getattr(http, 'key', None)
    if isinstance(key, str) and key in WARMED:
        return
    with observability.tracer.start_as_current_span('warm session'):
        check_response(http.get(BASE + '/trends/', params={'geo': geo or 'US'}, timeout=45))
    if isinstance(key, str):
        if len(WARMED) >= WARMED_MAX:
            WARMED.clear()
        WARMED.add(key)


def forget(http):
    """The key's session was replaced: the next chain on it starts with the warmup."""
    observability.trace.get_current_span().add_event('session replaced')
    WARMED.discard(getattr(http, 'key', None))


def restarting(chain, http=None):
    """Run ``chain()`` again from its start while the gateway replaces its session."""
    for attempt in range(CHAIN_RESTARTS + 1):
        try:
            return chain()
        except SessionReplaced:
            forget(http)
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
        record = dict(zip(terms, values, strict=False))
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

    def __init__(self, session, geo):
        # The upstream constructor creates a requests.Session. The caller owns ours.
        self.session = session
        self._default_params = {'hl': 'en', 'tz': 0}
        check_response(session.get(BASE + '/trends/', params={'geo': geo or 'US'}, timeout=45))

    def _get(self, url, params=None, headers=None):
        response = same_session(self.session.get(url, params=params, headers=headers, timeout=45))
        if url == API_TIMELINE_URL:
            # In 0.1.6 the upstream parser expects a single JSON line. Validate the
            # original response first so challenge/429 and truncated data stay visible.
            return SimpleNamespace(
                status_code=response.status_code,
                headers={'Content-Type': 'application/json'},
                text=json.dumps(protected_json(response)),
            )
        check_response(response)
        return response

    def _extract_embedded_data(self, text):
        widget = super()._extract_embedded_data(text)
        if not isinstance(widget, dict):
            raise GoogleResponseError('invalid_api', None)
        return widget


def fetch_timeline(http, terms, timeframe, geo):
    if not 1 <= len(terms) <= 5 or len(set(terms)) != len(terms):
        raise ValueError('Supply one to five distinct queries')
    _, payload = restarting(
        lambda: _SessionTrends(http, geo).interest_over_time(list(terms), timeframe=timeframe, geo=geo, return_raw=True)
    )
    return parse_timeline(payload, terms)


def comparison_events(http, terms, timeframe, geo, related_terms, timeline=True):
    """Yield saved-stage candidates from one Explore response and one caller session."""
    if not 1 <= len(terms) <= 5 or len(set(terms)) != len(terms):
        raise ValueError('Supply one to five distinct queries')
    if not set(related_terms) <= set(terms):
        raise ValueError('Related parents must belong to this comparison')
    params = {'hl': 'en-US', 'tz': 0}
    request = {
        'comparisonItem': [{'keyword': term, 'time': timeframe, 'geo': geo} for term in terms],
        'category': 0,
        'property': '',
    }
    state = {}

    def explore():
        warm(http, geo)
        with observability.tracer.start_as_current_span('open explore'):
            response = same_session(
                http.get(API_EXPLORE_URL, params={**params, 'req': json.dumps(request)}, timeout=45)
            )
        widgets = protected_json(response).get('widgets')
        if not isinstance(widgets, list):
            raise GoogleResponseError('invalid_api', response)
        state.update(response=response, widgets=widgets, parents=None)

    def related_parents(widgets, response):
        parents = {}
        for widget in widgets:
            if not isinstance(widget, dict) or not str(widget.get('id', '')).startswith('RELATED_QUERIES'):
                continue
            keywords = (
                widget.get('request', {})
                .get('restriction', {})
                .get('complexKeywordsRestriction', {})
                .get('keyword', [])
            )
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

    def widget_data(find, endpoint, widget_kind, term=None):
        # A widget page from a replacement session: Explore again for fresh tokens.
        attributes = {'trends.widget': widget_kind, **({'trends.term': term} if term else {})}
        with observability.tracer.start_as_current_span('fetch widget', attributes=attributes):
            return _widget_data(find, endpoint)

    def _widget_data(find, endpoint):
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
                return protected_json(
                    same_session(
                        http.get(
                            endpoint,
                            params={
                                **params,
                                'req': json.dumps(widget['request']),
                                'token': widget['token'],
                            },
                            timeout=45,
                        )
                    )
                )
            except SessionReplaced:
                forget(http)
                if attempt == CHAIN_RESTARTS:
                    raise GoogleResponseError('session_replaced', None) from None
                restarting(explore, http)

    restarting(explore, http)
    if timeline:
        yield (
            'timeline',
            None,
            parse_timeline(
                widget_data(
                    lambda: next(
                        (w for w in state['widgets'] if isinstance(w, dict) and w.get('id') == 'TIMESERIES'), None
                    ),
                    API_TIMELINE_URL,
                    'timeline',
                ),
                terms,
            ),
        )

    for term in related_terms:
        # widget_data calls the lambda before the loop moves on; term is bound for clarity.
        yield (
            'related',
            term,
            widget_data(lambda term=term: parents().get(term), API_RELATED_QUERIES_URL, 'related', term),
        )
