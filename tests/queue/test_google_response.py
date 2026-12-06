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
    def test_challenge_form_200(self):
        with self.assertRaises(GoogleResponseError) as caught:
            response_json(response('<html><form id="captcha-form"></form></html>'))
        self.assertEqual(error_state(caught.exception), 'captcha_required')

    def test_redirect_sorry(self):
        r = response(code=302)
        r.headers['Location'] = 'https://www.google.com/sorry/index?secret=hidden'
        with self.assertRaises(GoogleResponseError) as caught:
            check_response(r)
        self.assertNotIn('secret', str(caught.exception))
        self.assertEqual(error_state(caught.exception), 'captcha_required')

    def test_consent(self):
        with self.assertRaises(GoogleResponseError) as caught:
            check_response(response(url='https://consent.google.com/m'))
        self.assertEqual(error_state(caught.exception), 'consent_required')

    def test_bare_429_is_not_captcha(self):
        with self.assertRaises(requests.HTTPError) as caught:
            check_response(response('rate limited', 429))
        self.assertEqual(error_state(caught.exception), 'rate_limited')

    def test_challenge_429_keeps_http_code(self):
        with self.assertRaises(GoogleResponseError) as caught:
            check_response(response('<form action="/sorry/index"></form>', 429))
        self.assertEqual(error_state(caught.exception), 'captcha_required')
        self.assertEqual(caught.exception.response.status_code, 429)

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

    def test_warmup_challenge_stops_before_explore(self):
        from trends_api import fetch_timeline
        http = Mock()
        http.get.return_value = response('<form id="captcha-form"></form>')
        with self.assertRaises(GoogleResponseError):
            fetch_timeline(http, ['vpn'], 'today 12-m', 'US')
        self.assertEqual(http.get.call_count, 1)

    def test_queue_and_graph_preserve_attempts_on_captcha(self):
        with tempfile.TemporaryDirectory(dir=q.ROOT) as directory:
            db = q.connect(Path(directory)/'test.sqlite')
            try:
                with db: q.enqueue(db, ['seed'])
                def fail(*args):
                    raise GoogleResponseError('captcha_required', response())
                reporter = Mock()
                with patch.object(q, '_reporter', reporter):
                    self.assertEqual(q.step(db, fail), 'error')
                self.assertEqual(db.execute('select attempts,state from query').fetchone()[:], (0,'pending'))
                self.assertEqual(reporter.failed.call_args.kwargs['status'], 'captcha_required')
                # A CAPTCHA pauses the whole gateway; the next step waits for it.
                self.assertFalse(q.gateway_ready(db))
                self.assertEqual(graph_queue.step(db,q,fail),'no_route')
                q.end_gateway_pause(db)
                self.assertEqual(graph_queue.step(db,q,fail),'error')
                self.assertEqual(db.execute('select attempts from discovery').fetchone()[0],0)
                self.assertFalse(q.gateway_ready(db))
            finally:
                db.close()
