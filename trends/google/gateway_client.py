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
``error.response.status_code``.

Every answer is one of three outcomes (gateway README "Три исхода", D-135):
``page`` (HTTP 200, Google's own status as is), ``unavailable`` (503: wait
``retry_after`` or our own minute, the URL is not at fault) and ``failed`` (400:
the request is wrong; 502: retry the URL later). The gateway holds every pause
after Google's 429 and every CAPTCHA (D-136): a rate limit reaches us only as
``503 rate_limited`` with a ``retry_after`` shared by all clients and keys.
"""

import datetime
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_API = 'http://127.0.0.1:18890'
# Worker slot of this process (issue #31 assigns one per worker; one worker is slot 0).
SLOT = os.environ.get('TRENDS_WORKER_SLOT', '0')
# Two pool_busy answers on one key this close together: its pinned session is stuck.
BUSY_REPEAT_SECONDS = 600
# The gateway may wait up to 120 s for a free session and retries internally.
TIMEOUT = 300
# Pages that should not have reached us (a Google error or a page that is not the
# expected JSON) are written here for an issue in bezvozni/request-gateway. The
# worker sets it; None writes nothing. Env TRENDS_GATEWAY_CASES overrides it.
CASES = None
CASES_MAX_BYTES = 5_000_000
CASE_BODY = 4000


def api_url():
    return os.environ.get('TRENDS_GATEWAY_URL', DEFAULT_API).rstrip('/')


def _seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if 0 <= value < 86400 else None


class GatewayError(RuntimeError):
    """The gateway delivered no page: outcome ``unavailable`` or ``failed`` (D-135).

    ``code`` is the gateway's error code, ``status`` its HTTP status (0: no answer
    at all). ``reason`` says why the gateway dropped its last session (challenge,
    blocked, rate_limited); ``retry_after`` is when to ask again, when the gateway
    knows. A gateway error never carries a Google response, so ``response`` is None.
    """

    response = None

    def __init__(self, status, code, retryable=True, outcome=None, reason=None, retry_after=None):
        self.status, self.code, self.retryable = status, code, retryable
        if outcome not in ('unavailable', 'failed'):
            # An older gateway names no outcome: 503 (or no answer) is unavailable.
            outcome = 'unavailable' if status in (0, 503) else 'failed'
        self.outcome = outcome
        self.reason = reason if isinstance(reason, str) else None
        self.retry_after = _seconds(retry_after)
        super().__init__(f'gateway {status} {code}')

    @property
    def rate_limited(self):
        """Every Google IP of the site rests after a 429: wait the shared ``retry_after``."""
        return self.unavailable and (self.code == 'rate_limited' or self.reason == 'rate_limited')

    @property
    def pool_busy(self):
        """The gateway waited for a free session and gave up: too many requests at once."""
        return self.code == 'pool_busy'

    @property
    def unavailable(self):
        """The gateway has nothing to make the request with now: wait, the URL is not at fault."""
        return self.outcome == 'unavailable'

    @property
    def retry_later(self):
        """502: the request failed on the route or used up its attempts; ask for the URL later."""
        return self.outcome == 'failed' and self.status >= 500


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
        # The gateway moved the key to another session (new IP and cookies) for this page.
        self.replaced = data.get('replaced') is True
        self.key = self.requested = None

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPStatusError(self)

    def record(self, problem):
        record_case(self, problem)


def cases_path():
    value = os.environ.get('TRENDS_GATEWAY_CASES') or CASES
    return Path(value) if value else None


def record_case(page, problem):
    """Write one page the gateway should not have given us as a page, for its issue.

    URL, time in UTC, key and the start of the body: what the gateway needs to
    reproduce it. Never raises.
    """
    path = cases_path()
    if path is None:
        return
    try:
        if path.exists() and path.stat().st_size > CASES_MAX_BYTES:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        case = dict(
            at=datetime.datetime.now(datetime.UTC).isoformat(timespec='seconds'),
            problem=problem,
            url=getattr(page, 'requested', None),
            final_url=getattr(page, 'url', None),
            key=getattr(page, 'key', None),
            status=getattr(page, 'status_code', None),
            route=getattr(page, 'route', None),
            exit_ip=getattr(page, 'exit_ip', None),
            replaced=getattr(page, 'replaced', None),
            body=str(getattr(page, 'text', '') or '')[:CASE_BODY],
        )
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(case, ensure_ascii=False) + '\n')
    except Exception:
        pass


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
            raise GatewayError(
                error.code,
                str(body.get('error', 'http_error')),
                bool(body.get('retryable', error.code >= 500)),
                body.get('outcome'),
                body.get('reason'),
                body.get('retry_after'),
            ) from None
        except (urllib.error.URLError, OSError) as error:
            # Gateway not running or restarting: unavailable. Never fall back to a direct connection.
            raise GatewayError(0, 'gateway_unreachable:' + type(error).__name__, outcome='unavailable') from None
        except (ValueError, http.client.HTTPException):
            raise GatewayError(502, 'invalid_gateway_response') from None
        if (
            not isinstance(data, dict)
            or isinstance(data.get('status'), bool)
            or not isinstance(data.get('status'), int)
        ):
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
        page.key, page.requested = self.key, url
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

    Google answered it with an HTTP error, the gateway used up its attempts on it
    (attempts_exhausted) or its route failed in transport (request_failed:*).
    Being unavailable (stopped gateway, no route, rate limit, busy pool) is not the
    session's fault: the gateway keeps the key itself, and a new key would only
    leave one more session idle until its ttl.
    """
    if isinstance(exc, GatewayError):
        return exc.retry_later
    return status_code(exc) is not None


# Google refused the request itself and the page reached us: a block ("Sorry...",
# unusual traffic) or a limit. Not the query's fault (issue #68, ADR-0018).
BLOCK_STATUSES = (403, 429)


def google_blocked(exc):
    """Google answered this request with HTTP 403 or 429 as a page (ADR-0018).

    Only the status counts, never the page's content: a refusal of the request is
    not the query's fault, whatever the page says.
    """
    return status_code(exc) in BLOCK_STATUSES


def status_code(exc):
    """Google's HTTP status of a failure, or None for gateway/parse errors."""
    return getattr(getattr(exc, 'response', None), 'status_code', None)


def classify(exc):
    """'unavailable' (wait, no attempt spent) or 'error'.

    Google's 429 never reaches us as a page (D-136); one that does is the
    gateway's bug, recorded as a case, and counts as an ordinary error.
    """
    if isinstance(exc, GatewayError) and exc.unavailable:
        return 'unavailable'
    return 'error'
