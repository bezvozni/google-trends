from pathlib import Path
import tempfile
import time
import unittest
from trends.tools.collect_trends import collect
from trends.tools.collect_trends import fetch_google
from unittest.mock import patch
import pandas as pd
import requests
from tests.paths import ROOT


class CollectorTests(unittest.TestCase):
    def test_cached_success_and_failure_preservation(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            out = Path(directory)
            now = time.time()
            # The lost historical CSV is not fabricated. This synthetic fixture tests
            # partial-period exclusion; live samples are validated separately.
            df = pd.DataFrame({'vpn': [10, 20, 100], 'proxy': [5, 15, 80],
                               'isPartial': [False, False, True]})
            code, result = collect(['vpn', 'proxy'], 'today 12-m', '', out,
                                   fetch=lambda *args: df, now=now)
            self.assertEqual(code, 0)
            self.assertEqual(result['complete_periods'], 2)
            self.assertAlmostEqual(result['means']['vpn'], 15.0, places=3)
            original = Path(result['file']).read_bytes()
            original_csv = Path(result['csv']).read_bytes()
            def forbidden(*args):
                self.fail('Cache/cooldown should avoid network requests')
            code, cached = collect(['vpn', 'proxy'], 'today 12-m', '', out, fetch=forbidden, now=now + 5)
            self.assertEqual((code, cached['status']), (0, 'cached'))
            def limited(*args):
                from trends.google.gateway_client import GatewayError
                raise GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', 120)
            code, error = collect(['vpn', 'proxy'], 'today 12-m', '', out, fetch=limited, now=now + 21601)
            self.assertEqual((code, error['status'], error['retry_after_seconds']), (2, 'rate_limited', 120))
            self.assertEqual(Path(result['file']).read_bytes(), original)
            self.assertEqual(Path(result['csv']).read_bytes(), original_csv)
            code, error = collect(['new query'], 'today 12-m', '', out, fetch=forbidden)
            self.assertEqual((code, error['status']), (2, 'cooldown'))
            self.assertFalse((out / '.lock').exists())

    def test_direct_failure_closes_and_redacts(self):
        response = requests.Response()
        response.status_code = 429
        with patch('curl_cffi.requests.Session') as session, \
                patch('trends.google.trends_api.fetch_timeline', side_effect=requests.HTTPError('secret', response=response)):
            with self.assertRaises(RuntimeError) as error:
                fetch_google(['vpn'], 'today 12-m', '', transport='direct')
            self.assertNotIn('secret', str(error.exception))
            self.assertEqual(error.exception.response.status_code, 429)
            session.assert_called_once_with(impersonate='chrome', trust_env=False, proxies={})
            session.return_value.close.assert_called_once()

    def test_unknown_transport_never_calls_google(self):
        with patch('trends.google.trends_api.fetch_timeline') as query:
            with self.assertRaises(ValueError):
                fetch_google(['vpn'], 'today 12-m', '', transport='hub')
            query.assert_not_called()

if __name__ == '__main__':
    unittest.main()
