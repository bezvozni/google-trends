import earnings_path  # Make the public workspace package available to standalone runs.
import json
from pathlib import Path
import tempfile
import time
import unittest
from collect_trends import collect
from collect_trends import fetch_google
from unittest.mock import patch, MagicMock
import pandas as pd
import requests


class CollectorTests(unittest.TestCase):
    def test_cached_success_and_failure_preservation(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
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
                response = requests.Response()
                response.status_code = 429
                raise requests.HTTPError('429', response=response)
            code, error = collect(['vpn', 'proxy'], 'today 12-m', '', out, fetch=limited, now=now + 21601)
            self.assertEqual((code, error['status']), (2, 'rate_limited'))
            self.assertEqual(Path(result['file']).read_bytes(), original)
            self.assertEqual(Path(result['csv']).read_bytes(), original_csv)
            code, error = collect(['new query'], 'today 12-m', '', out, fetch=forbidden)
            self.assertEqual((code, error['status']), (2, 'cooldown'))
            self.assertFalse((out / '.lock').exists())

    def test_hub_route_and_release(self):
        route = {'local_proxy_url': 'http://lease:secret@127.0.0.1:18888', 'provider': 'test-provider'}
        frame = pd.DataFrame({'vpn': [10]})
        with patch('session_provider.VPNHubClient') as client, patch('curl_cffi.requests.Session') as session, \
                patch('trends_api.fetch_timeline', return_value=frame) as query:
            lease = client.return_value.session.return_value
            lease.__enter__.return_value = route
            result = fetch_google(['vpn'], 'today 12-m', '', provider='test-provider')
            client.return_value.session.assert_called_once_with(provider='test-provider', external=False, ttl_seconds=300)
            session.assert_called_once_with(impersonate='chrome', trust_env=False,
                                            proxies=dict.fromkeys(('http', 'https'), route['local_proxy_url']))
            query.assert_called_once()
            session.return_value.close.assert_called_once()
            lease.__exit__.assert_called_once()
            self.assertEqual(result.attrs['transport']['provider'], 'test-provider')
            self.assertNotIn('secret', str(result.attrs))

    def test_failure_releases_and_redacts(self):
        response = requests.Response()
        response.status_code = 429
        with patch('session_provider.VPNHubClient') as client, patch('curl_cffi.requests.Session') as session, \
                patch('trends_api.fetch_timeline', side_effect=requests.HTTPError('secret', response=response)):
            lease = client.return_value.session.return_value
            lease.__enter__.return_value = {'local_proxy_url': 'http://lease:secret@127.0.0.1:18888', 'provider': 'test'}
            with self.assertRaises(RuntimeError) as error:
                fetch_google(['vpn'], 'today 12-m', '')
            self.assertNotIn('secret', str(error.exception))
            self.assertEqual(error.exception.response.status_code, 429)
            session.return_value.close.assert_called_once()
            lease.__exit__.assert_called_once()

    def test_unavailable_hub_never_calls_google(self):
        with patch('session_provider.VPNHubClient', side_effect=ConnectionError('Hub unavailable')), \
                patch('curl_cffi.requests.Session') as session:
            with self.assertRaises(ConnectionError):
                fetch_google(['vpn'], 'today 12-m', '')
            session.assert_not_called()


if __name__ == '__main__':
    unittest.main()
