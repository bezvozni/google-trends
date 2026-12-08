"""Read Google responses that came through the Request Gateway.

The gateway recognises CAPTCHA, block and consent pages and Google's 429 and never
hands them over as a page (D-135, D-136); this module does not look for them. A
page that is a Google error or not the expected JSON is recorded as a case for the
gateway (``Page.record``) and fails as an ordinary error.
"""

import json
import socket
from urllib.error import HTTPError, URLError


class GoogleResponseError(ValueError):
    def __init__(self, state, response):
        super().__init__(state)
        self.response = response
        self.google_state = state


def record(response, problem):
    """Keep a page that should not have come for the gateway's issue (gateway pages only)."""
    try:
        if hasattr(response, 'record'):
            response.record(problem)
    except Exception:
        pass


def check_response(response):
    status = getattr(response, 'status_code', None)
    if isinstance(status, int) and status >= 400:
        record(response, f'http_{status}')
    response.raise_for_status()


def response_json(response):
    check_response(response)
    text = response.text
    if text.startswith(")]}'"):
        text = text.partition('\n')[2]
    try:
        return json.loads(text)
    except (ValueError, TypeError) as exc:
        record(response, 'invalid_json')
        raise GoogleResponseError('invalid_json', response) from exc


def is_network_failure(exc):
    """A temporary transport/service failure cannot exhaust a query budget."""
    from curl_cffi.requests import exceptions as curl

    from trends.google.gateway_client import GatewayError

    if isinstance(exc, GatewayError):
        # 502: the route failed or the gateway used up its attempts; the URL waits (D-135).
        return exc.retry_later
    if getattr(exc, 'google_state', None) == 'session_replaced':
        return True
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if isinstance(exc, HTTPError):
        status = exc.code
    if status in (408, 500, 502, 503, 504):
        return True
    if isinstance(exc, (HTTPError, curl.CertificateVerifyError)):
        return False
    return isinstance(
        exc,
        (
            ConnectionError,
            TimeoutError,
            socket.gaierror,
            URLError,
            curl.ConnectionError,
            curl.Timeout,
            curl.ProxyError,
            curl.IncompleteRead,
            curl.ChunkedEncodingError,
        ),
    )


def error_state(exc):
    state = getattr(exc, 'google_state', None)
    if isinstance(state, str):
        return state
    return 'error'
