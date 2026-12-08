"""Loopback fixture of the Request Gateway ``GET /v1/fetch`` contract for tests.

It never contacts Google. Each sticky ``key`` gets its own fake session id; the
widget token is only accepted on the session that issued it, as Google does
with the explore cookie/IP pairing. Answers follow the gateway README (D-135,
sha-b4e59ac): ``200`` with ``outcome: "page"``, ``status``/``url``/``headers``/
``text``/``route``/``exit_ip``/``solved``/``replaced``, or an error
``{"error", "retryable", "outcome"}`` with ``reason``/``retry_after`` when given.
``legacy = True`` answers as a gateway before D-135, without ``outcome``.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

GUARD = ")]}'\n"


def timeline(keywords, weeks=53):
    rows = []
    for week in range(weeks):
        rows.append(
            {
                'time': str(1700000000 + week * 604800),
                'value': [(10 * (i + 1) + week) % 101 for i in range(len(keywords))],
                'isPartial': week == weeks - 1,
            }
        )
    return {'default': {'timelineData': rows}}


class Fixture:
    def __init__(self):
        self.requests = []  # (key, url)
        self.sessions = {}  # key -> route id
        self.tokens = {}  # token -> route id
        self.fail = []  # queued (http status, error code[, extra fields]) answers
        self.legacy = False  # answer without outcome, as a gateway before D-135
        self.replace_on = []  # path prefixes: the next such page comes from a replacement session
        self.page_status = []  # queued Google status for the next pages
        self.raw = []  # queued raw (status, bytes) gateway answers
        self.replace_after_explore = False  # model gateway.py replacing a key's session
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self.handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_port}'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()

    def route_for(self, key):
        if key not in self.sessions:
            self.sessions[key] = f'route-{len(self.sessions) + 1}'
        return self.sessions[key]

    def answer(self, url, key):
        """(http status, json body) for one /v1/fetch call."""
        self.requests.append((key, url))
        if self.fail:
            status, code, *extra = self.fail.pop(0)
            body = {
                'error': code,
                'retryable': status >= 500,
                'outcome': 'unavailable' if status == 503 else 'failed',
                **(extra[0] if extra else {}),
            }
            if self.legacy:
                body = {k: v for k, v in body.items() if k not in ('outcome', 'reason', 'retry_after')}
            return status, body
        parts = urlsplit(url)
        host = parts.hostname or ''
        # Mirrors sites.within(): https, default port, no userinfo, google.com domains.
        if (
            parts.scheme != 'https'
            or parts.port not in (None, 443)
            or parts.username
            or parts.password
            or not (host == 'google.com' or host.endswith('.google.com'))
        ):
            return 400, {'error': 'unknown_site', 'retryable': False}
        replaced = False
        if self.replace_on and parts.path.startswith(self.replace_on[0]):
            # The gateway moves the key to another session (new IP, new cookies) and says so.
            self.replace_on.pop(0)
            replaced = True
            if key:
                self.sessions[key] = f'route-replaced-{len(self.sessions) + 1}'
        route = self.route_for(key or f'anon-{len(self.requests)}')
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        status, text, kind = 200, '', 'application/json'
        if self.page_status:
            status = self.page_status.pop(0)
            text = '{}'
        elif parts.path == '/trends/':
            text, kind = '<html>trends</html>', 'text/html'
        elif parts.path == '/trends/embed/explore/TIMESERIES':
            # trendspy's interest_over_time: an embed page carrying the timeline token.
            request = json.loads(query['req'])
            keywords = [item['keyword'] for item in request['comparisonItem']]
            token = f'token-{len(self.tokens) + 1}'
            self.tokens[token] = route
            widget = json.dumps({'type': 'fe_line_chart', 'token': token, 'request': {'keywords': keywords}})
            text, kind = (
                "<html><script>JSON.parse('" + widget.replace('"', '\\x22') + "')</script></html>",
                'text/html',
            )
            if self.replace_after_explore and key:
                self.sessions[key] = f'route-replaced-{len(self.sessions) + 1}'
        elif parts.path == '/trends/api/explore':
            request = json.loads(query['req'])
            keywords = [item['keyword'] for item in request['comparisonItem']]
            token = f'token-{len(self.tokens) + 1}'
            self.tokens[token] = route
            # Google gives one RELATED_QUERIES widget per compared keyword, restricted to it.
            text = GUARD + json.dumps(
                {
                    'widgets': [
                        {'id': 'TIMESERIES', 'token': token, 'request': {'keywords': keywords}},
                        *(
                            {
                                'id': 'RELATED_QUERIES' if i == 0 else f'RELATED_QUERIES_{i}',
                                'token': token,
                                'request': {
                                    'keywords': [keyword],
                                    'restriction': {
                                        'complexKeywordsRestriction': {'keyword': [{'type': 'BROAD', 'value': keyword}]}
                                    },
                                },
                            }
                            for i, keyword in enumerate(keywords)
                        ),
                    ]
                }
            )
            if self.replace_after_explore and key:
                # The gateway pins the key to a replacement session: new IP, new cookies.
                self.sessions[key] = f'route-replaced-{len(self.sessions) + 1}'
        elif parts.path.startswith('/trends/api/widgetdata/'):
            if self.tokens.get(query.get('token')) != route:
                status, text = 401, '{}'
            elif parts.path.endswith('/multiline'):
                text = GUARD + json.dumps(timeline(json.loads(query['req'])['keywords']))
            else:
                keyword = json.loads(query['req'])['keywords'][0]
                text = GUARD + json.dumps(
                    {
                        'default': {
                            'rankedList': [
                                {'rankedKeyword': [{'query': keyword + ' top', 'value': 100, 'formattedValue': '100'}]},
                                {
                                    'rankedKeyword': [
                                        {'query': keyword + ' rising', 'value': 5000, 'formattedValue': 'Breakout'}
                                    ]
                                },
                            ]
                        }
                    }
                )
        elif parts.hostname == 'suggestqueries.google.com':
            q = query.get('q', '')
            text = json.dumps([q, [q + ' price', q + ' service']])
        else:
            status, text, kind = 404, 'missing', 'text/html'
        page = {
            'status': status,
            'url': url,
            'headers': {'Content-Type': kind},
            'text': text,
            'route': route,
            'exit_ip': '192.0.2.1',
            'solved': False,
            'replaced': replaced,
        }
        return 200, page if self.legacy else {'outcome': 'page', **page}

    def handler(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                if parts.path != '/v1/fetch' or 'url' not in query:
                    status, body = 400, {'error': 'bad_request', 'retryable': False}
                elif fixture.raw:
                    status, data = fixture.raw.pop(0)
                    body = None
                else:
                    status, body = fixture.answer(query['url'], query.get('key'))
                if body is not None:
                    data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        return Handler
