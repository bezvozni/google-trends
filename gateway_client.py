"""Google requests through the local Request Gateway HTTP API (D-126/D-127/D-128).

Only ``GET /v1/fetch?url=...&key=...`` is used. The gateway owns routes, cookies,
Tor/VPN choice and CAPTCHA handling; this project never imports its code and
never sees a proxy URL or credential. A ``key`` pins linked requests (warmup
page -> api/explore -> api/widgetdata) to one gateway session: one exit IP and
one cookie jar, so the widget token stays valid.

``GatewaySession`` offers the small subset of a requests/curl_cffi session that
``trends_api`` uses: ``get(url, params=..., timeout=...)`` returning an object
with ``status_code``, ``text``, ``url``, ``headers``, ``json()`` and
``raise_for_status()``. A Google HTTP error keeps its status on
``error.response.status_code`` so the existing 429 handling still applies.
"""
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_API = 'http://127.0.0.1:18890'
# The gateway may wait up to 120 s for a free session and retries internally.
TIMEOUT = 300


def api_url():
    return os.environ.get('TRENDS_GATEWAY_URL', DEFAULT_API).rstrip('/')


class GatewayError(RuntimeError):
    """The gateway could not deliver a page: no session/route, pool busy, failed attempts.

    ``code`` is the gateway's error code, ``status`` its HTTP status. A gateway
    error never carries a Google response, so ``response`` is None.
    """
    response = None

    def __init__(self, status, code, retryable=True):
        self.status, self.code, self.retryable = status, code, retryable
        super().__init__(f'gateway {status} {code}')

    @property
    def rate_limited(self):
        """The gateway replaced sessions after Google's 429 or /sorry/ gate and gave up."""
        return self.code == 'attempts_exhausted'

    @property
    def unavailable(self):
        """No usable session or route now (pool busy, Tor/Hub down, route error): wait, do not count it."""
        if self.rate_limited:
            return False
        return self.status in (0, 503) or (self.status >= 500 and self.retryable)


class HTTPStatusError(RuntimeError):
    def __init__(self, response):
        self.response = response
        super().__init__(f'HTTP {response.status_code}')


class Headers(dict):
    """Response headers with case-insensitive ``get`` (HTTP/2 names are lowercase)."""

    def get(self, name, default=None):
        name = name.lower()
        return next((value for key, value in self.items() if key.lower() == name), default)


class Page:
    def __init__(self, data):
        self.status_code = int(data.get('status') or 0)
        self.url = data.get('url')
        headers = data.get('headers')
        self.headers = Headers(headers if isinstance(headers, dict) else {})
        self.text = data.get('text') or ''
        self.route = data.get('route')
        self.exit_ip = data.get('exit_ip')

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPStatusError(self)


class GatewayClient:
    def __init__(self, base=None, timeout=TIMEOUT):
        self.base, self.timeout = (base or api_url()).rstrip('/'), timeout
        # Never pick up a system proxy for the local API.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def fetch(self, url, key=None):
        query = urllib.parse.urlencode({'url': url, **({'key': key} if key else {})})
        try:
            with self.opener.open(self.base + '/v1/fetch?' + query, timeout=self.timeout) as response:
                data = json.loads(response.read() or b'{}')
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read() or b'{}')
            except (ValueError, http.client.HTTPException, OSError):
                body = {}
            if not isinstance(body, dict):
                body = {}
            raise GatewayError(error.code, str(body.get('error', 'http_error')),
                               bool(body.get('retryable', error.code >= 500))) from None
        except (urllib.error.URLError, OSError) as error:
            # Gateway not running: never fall back to a direct connection.
            raise GatewayError(0, 'gateway_unreachable:' + type(error).__name__) from None
        except (ValueError, http.client.HTTPException):
            raise GatewayError(502, 'invalid_gateway_response') from None
        if (not isinstance(data, dict) or isinstance(data.get('status'), bool)
                or not isinstance(data.get('status'), int)):
            raise GatewayError(502, 'invalid_gateway_response')
        return Page(data)


class GatewaySession:
    """Requests on one sticky gateway key (or none); mimics ``session.get``.

    ``sticky=False`` sends no key, so any pooled session of the site serves the
    request: use it for single, unlinked requests such as autocomplete.
    """

    def __init__(self, client=None, key=None, sticky=True):
        self.client = client or GatewayClient()
        self.key = (key or 'trends-' + uuid.uuid4().hex) if sticky else None
        self.route = None

    def get(self, url, params=None, timeout=None, headers=None):
        # The gateway owns request headers (browser fingerprint, cookies); a caller's
        # optional headers, such as trendspy's referer, are not forwarded.
        if params:
            url += ('&' if '?' in url else '?') + urllib.parse.urlencode(params)
        page = self.client.fetch(url, key=self.key)
        if page.route:
            self.route = page.route
        return page

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class StickyKey:
    """One reused gateway key for a long-running worker.

    The gateway opens a new session (a Tor circuit or Hub lease) for every key it
    has not seen and keeps it until the lease ends, so a fresh key per job would
    pile up sessions. A worker reuses one key and rotates it after a failure and
    before the pinned session nears its lease end (the gateway stops using a
    session in its last 120 s of its lease; the default 420 s fits a 600 s ttl).
    """

    def __init__(self, prefix='trends-queue', max_age=None, clock=time.monotonic):
        # Gateway sessions live ttl_seconds (900 by default, 600 at least) and stop
        # serving 120 s before expiry: 420 s fits even the shortest ttl.
        if max_age is None:
            max_age = int(os.environ.get('TRENDS_GATEWAY_KEY_MAX_AGE', '420'))
        self.prefix, self.max_age, self.clock = prefix, max_age, clock
        self.key, self.born = None, 0

    def session(self, client=None):
        if self.key is None or self.clock() - self.born >= self.max_age:
            self.key, self.born = f'{self.prefix}-{os.getpid()}-{uuid.uuid4().hex[:12]}', self.clock()
        return GatewaySession(client, key=self.key)

    def rotate(self):
        self.key = None


worker_key = StickyKey()


def status_code(exc):
    """Google's HTTP status of a failure, or None for gateway/parse errors."""
    return getattr(getattr(exc, 'response', None), 'status_code', None)


def classify(exc):
    """'unavailable' (wait, no attempt spent), 'rate_limited' or 'error'."""
    if isinstance(exc, GatewayError):
        if exc.unavailable:
            return 'unavailable'
        if exc.rate_limited:
            return 'rate_limited'
        return 'error'
    return 'rate_limited' if status_code(exc) == 429 else 'error'
