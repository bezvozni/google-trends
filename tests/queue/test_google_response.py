import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import requests
import queue_worker as q
import graph_queue
from google_response import check_response, response_json, error_state, GoogleResponseError


def response(body='', code=200, url='https://trends.google.com/trends/api/explore'):
    r = requests.Response()
    r.status_code = code
    r.url = url
    r._content = body.encode()
    r.encoding = 'utf-8'
    return r


class GoogleResponseTests(unittest.TestCase):
    """The gateway recognises protection pages and 429 (D-135, D-136); we do not (ADR-0010)."""

    def page(self, text, status=200, path='/trends/api/explore'):
        import gateway_client
        page = gateway_client.Page({'status': status, 'url': 'https://trends.google.com' + path,
                                    'headers': {}, 'text': text, 'route': 'route-1', 'replaced': False})
        page.key, page.requested = 'trends-queue-w0-abc', 'https://trends.google.com' + path + '?req=x'
        return page

    def cases(self):
        import gateway_client, json
        directory = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'gateway-cases.jsonl'
        patcher = patch.object(gateway_client, 'CASES', path)
        patcher.start()
        self.addCleanup(patcher.stop)
        return lambda: [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []

    def test_protection_page_is_not_recognised_but_recorded_for_the_gateway(self):
        cases = self.cases()
        with self.assertRaises(GoogleResponseError) as caught:
            response_json(self.page('<html><form id="captcha-form" action="/sorry/index"></form></html>'))
        self.assertEqual(error_state(caught.exception), 'invalid_json')
        [case] = cases()
        self.assertEqual(case['problem'], 'invalid_json')
        self.assertEqual(case['url'], 'https://trends.google.com/trends/api/explore?req=x')
        self.assertEqual(case['key'], 'trends-queue-w0-abc')
        self.assertTrue(case['at'].endswith('+00:00'))
        self.assertIn('captcha-form', case['body'])

    def test_sorry_redirect_and_consent_are_not_checked_here(self):
        cases = self.cases()
        r = response(code=302)
        r.headers['Location'] = 'https://www.google.com/sorry/index?secret=hidden'
        check_response(r)
        check_response(response(url='https://consent.google.com/m'))
        self.assertEqual(cases(), [])

    def test_429_page_is_an_ordinary_recorded_error(self):
        from gateway_client import classify
        cases = self.cases()
        with self.assertRaises(Exception) as caught:
            check_response(self.page('rate limited', 429))
        self.assertEqual(caught.exception.response.status_code, 429)
        self.assertEqual(error_state(caught.exception), 'error')
        self.assertEqual(classify(caught.exception), 'error')
        self.assertEqual([c['problem'] for c in cases()], ['http_429'])

    def test_no_case_file_without_a_path(self):
        import gateway_client
        with patch.object(gateway_client, 'CASES', None), patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('TRENDS_GATEWAY_CASES', None)
            with self.assertRaises(GoogleResponseError):
                response_json(self.page('<html>'))

    def test_html_and_bad_xssi_are_invalid_json(self):
        for body in ('<html>ordinary page mentioning captcha</html>', ")]}'"):
            with self.assertRaises(GoogleResponseError) as caught:
                response_json(response(body))
            self.assertEqual(error_state(caught.exception), 'invalid_json')

    def test_successful_homepage_does_not_prove_api(self):
        from trends_api import fetch_timeline
        http = Mock()
        http.get.side_effect = [
            response('<html>Trends</html>', url='https://trends.google.com/trends/'),
            response('<html>Unexpected page</html>'),
        ]
        with self.assertRaises(GoogleResponseError) as caught:
            fetch_timeline(http, ['vpn'], 'today 12-m', 'US')
        self.assertEqual(error_state(caught.exception), 'invalid_api')
        self.assertEqual(http.get.call_count, 2)
        self.assertEqual(http.get.call_args.args[0], 'https://trends.google.com/trends/embed/explore/TIMESERIES')

    def test_a_page_error_spends_an_attempt_and_pauses_nothing(self):
        with tempfile.TemporaryDirectory(dir=q.ROOT) as directory:
            db = q.connect(Path(directory)/'test.sqlite')
            try:
                with db: q.enqueue(db, ['seed'])
                def fail(*args):
                    raise GoogleResponseError('invalid_json', response())
                reporter = Mock()
                with patch.object(q, '_reporter', reporter):
                    self.assertEqual(q.step(db, fail), 'error')
                self.assertEqual(db.execute('select attempts,state from query').fetchone()[:], (1,'pending'))
                self.assertEqual(reporter.failed.call_args.kwargs['status'], 'invalid_json')
                self.assertTrue(q.gateway_ready(db))
                self.assertEqual(graph_queue.step(db,q,fail),'error')
                self.assertEqual(db.execute('select attempts from discovery').fetchone()[0],1)
                self.assertTrue(q.gateway_ready(db))
            finally:
                db.close()
