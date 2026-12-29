"""Services that check a phrase, behind one interface (issue #20).

A provider says what it can measure and what it costs, and returns parsed results:

- ``serp(term)`` -> page dict of ``signals.serp`` (organic top 10, ads, page features), or
  raises ``CheckError``;
- ``ads(terms)`` -> ``{term: figures}`` of ``signals.volumes`` (volume, CPC, bids), one call for all.

``can`` names the abilities (``serp``, ``ads``); ``serp_price`` is per query, ``ads_price`` per
call; a missing ability has no price. Each call also returns the service's raw answer so the
runner can keep it apart from the marks. Adding a service (Google Ads API, SerpApi, Serper.dev)
means one class here and an entry in ``PROVIDERS``; the runner and the marks stay the same.
"""

import base64
import json
import os
import urllib.error
import urllib.request

from . import signals


class CheckError(Exception):
    """A check that did not give a result. ``fatal``: no later call can succeed (keys, account)."""

    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal


class Provider:
    name = ''
    can = frozenset()
    serp_price = None
    ads_price = None

    def serp(self, term):  # -> (page, raw)
        raise NotImplementedError

    def ads(self, terms):  # -> ({term: figures}, raw)
        raise NotImplementedError


class DataForSEO(Provider):
    """https://docs.dataforseo.com/v3 — Google organic live (US, English, desktop) and Google Ads volumes.

    Prices of 2026-12: $0.002 per results page, $0.09 per Google Ads call of up to 1000 phrases.
    The account must be verified, else every call answers 40104."""

    name = 'dataforseo'
    can = frozenset({'serp', 'ads'})
    serp_price = 0.002
    ads_price = 0.09
    API = 'https://api.dataforseo.com/v3'
    WHERE = dict(location_code=2840, language_code='en')  # United States, English
    MAX_TERMS = 1000

    def __init__(self, login, password, opener=urllib.request.urlopen):
        self.auth = base64.b64encode(f'{login}:{password}'.encode()).decode()
        self.opener = opener

    @classmethod
    def from_environment(cls):
        login, password = os.environ.get('DATAFORSEO_LOGIN'), os.environ.get('DATAFORSEO_PASSWORD')
        if not login or not password:
            raise CheckError('DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD are not set', fatal=True)
        return cls(login, password)

    def post(self, path, task):
        req = urllib.request.Request(
            self.API + path,
            json.dumps([task]).encode(),
            method='POST',
            headers={'Authorization': 'Basic ' + self.auth, 'Content-Type': 'application/json'},
        )
        try:
            with self.opener(req, timeout=120) as answer:
                return json.loads(answer.read())
        except urllib.error.HTTPError as error:  # DataForSEO explains a refusal in the body
            try:
                body = json.loads(error.read())
                reason = f"{body.get('status_code')} {body.get('status_message')}"
            except ValueError:
                reason = ''
            raise CheckError(f'HTTP {error.code} {reason}'.strip(), fatal=error.code in (401, 402, 403)) from None
        except (OSError, ValueError) as error:
            raise CheckError(f'{type(error).__name__}: {error}') from None

    def serp(self, term):
        raw = self.post(
            '/serp/google/organic/live/advanced', dict(keyword=term, device='desktop', depth=10, **self.WHERE)
        )
        try:
            return signals.serp(raw), raw
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise CheckError(f'bad results page: {error}') from None

    def ads(self, terms):
        if len(terms) > self.MAX_TERMS:
            raise ValueError(f'at most {self.MAX_TERMS} phrases per call')
        raw = self.post('/keywords_data/google_ads/search_volume/live', dict(keywords=list(terms), **self.WHERE))
        try:
            return signals.volumes(raw), raw
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise CheckError(f'bad Google Ads answer: {error}') from None


PROVIDERS = {DataForSEO.name: DataForSEO}
