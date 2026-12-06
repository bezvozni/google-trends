"""Classify Google responses without submitting challenges or exposing tokens."""
import json
import math
import socket
from http.client import HTTPException
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from html.parser import HTMLParser
from urllib.parse import urlsplit, urljoin


class GoogleResponseError(ValueError):
    def __init__(self, state, response):
        super().__init__(state)
        self.response = response
        self.google_state = state


def google_url(value):
    if not isinstance(value, str):
        return None
    parsed = urlsplit(value)
    host = (parsed.hostname or '').lower()
    return parsed if host == 'google.com' or host.endswith('.google.com') else None


class ChallengeHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.challenge = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form' and (attrs.get('id') == 'captcha-form' or '/sorry/' in attrs.get('action', '')):
            self.challenge = True
        if tag in ('div', 'iframe') and 'g-recaptcha' in attrs.get('class', '').split() and attrs.get('data-sitekey'):
            self.challenge = True


def check_response(response):
    url = getattr(response, 'url', '')
    candidates = [url]
    headers = getattr(response, 'headers', {})
    if isinstance(url, str) and hasattr(headers, 'get'):
        location = headers.get('Location')
        if isinstance(location, str):
            candidates.append(urljoin(url, location))
    for candidate in candidates:
        parsed = google_url(candidate)
        if parsed and parsed.path.startswith('/sorry/'):
            raise GoogleResponseError('captcha_required', response)
        if parsed and parsed.hostname == 'consent.google.com':
            raise GoogleResponseError('consent_required', response)
    text = getattr(response, 'text', '')
    if isinstance(text, str) and text.lstrip().startswith('<'):
        parser = ChallengeHTML()
        parser.feed(text)
        if parser.challenge:
            raise GoogleResponseError('captcha_required', response)
    response.raise_for_status()


def response_json(response):
    check_response(response)
    text = response.text
    if text.startswith(")]}'"):
        text = text.partition('\n')[2]
    try:
        return json.loads(text)
    except (ValueError, TypeError) as exc:
        raise GoogleResponseError('invalid_json', response) from exc


def retry_after_delay(exc, now, minimum):
    """Honor a Google Retry-After header before dispatching the same query."""
    response = getattr(exc, 'response', None)
    headers = getattr(response, 'headers', None) or {}
    retry_after = headers.get('Retry-After')
    if not retry_after:
        return minimum
    try:
        seconds = float(retry_after)
    except (ValueError, TypeError):
        try:
            seconds = parsedate_to_datetime(retry_after).timestamp() - now
        except (ValueError, TypeError, OverflowError, OSError):
            return minimum
    return max(minimum, seconds) if math.isfinite(seconds) else minimum


def hub_capacity_retry(exc):
    """The Hub uses urllib; Google requests use curl and carry a response."""
    if not isinstance(exc, HTTPError) or exc.code != 429:
        return None
    try:
        headers = exc.headers or {}
        delay = float(headers.get('Retry-After', 10))
        delay = max(1, delay) if math.isfinite(delay) else 10
    except (TypeError, ValueError):
        delay = 10
    try:
        code = json.loads(exc.read(16384)).get('error')
    except (AttributeError, TypeError, ValueError, OSError, HTTPException):
        code = None
    finally:
        exc.close()
    return delay, code in ('domain_ip_busy', 'pool_busy')


def is_network_failure(exc):
    """A temporary transport/service failure cannot exhaust a query budget."""
    from curl_cffi.requests import exceptions as curl

    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if isinstance(exc, HTTPError):
        status = exc.code
    if status in (408, 500, 502, 503, 504):
        return True
    if isinstance(exc, (HTTPError, curl.CertificateVerifyError)):
        return False
    return isinstance(exc, (ConnectionError, TimeoutError, socket.gaierror, URLError,
                            curl.ConnectionError, curl.Timeout, curl.ProxyError,
                            curl.IncompleteRead, curl.ChunkedEncodingError))


def error_state(exc):
    state = getattr(exc, 'google_state', None)
    if isinstance(state, str):
        return state
    code = getattr(getattr(exc, 'response', None), 'status_code', None)
    return 'rate_limited' if code == 429 else 'error'
