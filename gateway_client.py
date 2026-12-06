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
# Worker slot of this process (issue #31 assigns one per worker; one worker is slot 0).
SLOT = os.environ.get('TRENDS_WORKER_SLOT', '0')
# Two pool_busy answers on one key this close together: its pinned session is stuck.
BUSY_REPEAT_SECONDS = 600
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
    def pool_busy(self):
        """The gateway waited for a free session and gave up: too many requests at once."""
        return self.code == 'pool_busy'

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
    """One reused gateway key for a long-running worker slot.

    The gateway opens a new session (a Tor circuit or Hub lease) for every key it
    has not seen and keeps it until the lease ends, so a fresh key per job would
    pile up sessions. A worker reuses one key and rotates it only when the pinned
    session may be at fault (see ``session_at_fault``) and before the session
    nears its lease end (the gateway stops using a session in its last 120 s of
    its lease; the default 420 s fits a 600 s ttl). The key names the slot, not
    the process, so N workers hold N keys.
    """

    def __init__(self, prefix='trends-queue', max_age=None, clock=time.monotonic, slot=None):
        # Gateway sessions live ttl_seconds (900 by default, 600 at least) and stop
        # serving 120 s before expiry: 420 s fits even the shortest ttl.
        if max_age is None:
            max_age = int(os.environ.get('TRENDS_GATEWAY_KEY_MAX_AGE', '420'))
        self.prefix, self.max_age, self.clock = prefix, max_age, clock
        self.slot = SLOT if slot is None else str(slot)
        self.key, self.born, self.busy_at = None, 0, None

    def session(self, client=None):
        if self.key is None or self.clock() - self.born >= self.max_age:
            self.key, self.born = f'{self.prefix}-w{self.slot}-{uuid.uuid4().hex[:12]}', self.clock()
            self.busy_at = None
        return GatewaySession(client, key=self.key)

    def rotate(self):
        self.key = None

    def busy(self):
        """pool_busy on this key: keep it once, rotate when it repeats soon after.

        With a key the gateway answers pool_busy only while the pinned session is
        taken or about to expire; a second time in a row means it stays stuck.
        """
        now = self.clock()
        if self.busy_at is not None and now - self.busy_at < BUSY_REPEAT_SECONDS:
            self.rotate()
            self.busy_at = None
            return True
        self.busy_at = now
        return False


worker_key = StickyKey()


def session_at_fault(exc):
    """The pinned session may be the cause, so the next request needs a fresh key.

    Google refused or failed it (an HTTP status or CAPTCHA), the gateway used up its
    replacements (attempts_exhausted) or the session's route failed in transport
    (request_failed:*). A stopped gateway, no route, a closed session or a busy pool
    is not the session's fault: the gateway pins a new session to the same key
    itself, and a new key would only leave one more session idle until its ttl.
    """
    if isinstance(exc, GatewayError):
        return exc.rate_limited or exc.code.startswith('request_failed')
    return status_code(exc) is not None or getattr(exc, 'google_state', None) == 'captcha_required'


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
