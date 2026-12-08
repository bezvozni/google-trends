"""Collector and queue against a loopback Request Gateway fixture; no Google, Hub or Tor."""

import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.gateway.gateway_fixture import Fixture
from tests.paths import ROOT
from trends.google import gateway_client
from trends.google.gateway_client import GatewayClient, GatewayError, GatewaySession, StickyKey, classify


def closed_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class GatewayTestCase(unittest.TestCase):
    def setUp(self):
        self.gateway = Fixture().__enter__()
        self.addCleanup(self.gateway.__exit__, None, None, None)
        env = patch.dict(os.environ, {'TRENDS_GATEWAY_URL': self.gateway.url})
        env.start()
        self.addCleanup(env.stop)
        key = patch.object(gateway_client, 'worker_key', StickyKey())
        key.start()
        self.addCleanup(key.stop)

    def keys(self):
        return {key for key, _ in self.gateway.requests}


class ClientTests(GatewayTestCase):
    def test_linked_trends_calls_share_one_sticky_key(self):
        from trends.google.trends_api import fetch_timeline

        http = GatewaySession()
        frame = fetch_timeline(http, ['vpn', 'proxy'], 'today 12-m', 'US')
        self.assertEqual(len(frame), 53)
        self.assertEqual(
            [urlpath.split('?')[0] for _, urlpath in self.gateway.requests],
            [
                'https://trends.google.com/trends/',
                'https://trends.google.com/trends/embed/explore/TIMESERIES',
                'https://trends.google.com/trends/api/widgetdata/multiline',
            ],
        )
        self.assertEqual(self.keys(), {http.key})
        self.assertEqual(http.route, 'route-1')

    def test_separate_operations_use_separate_keys(self):
        a, b = GatewaySession(), GatewaySession()
        a.get('https://trends.google.com/trends/', params={'geo': 'US'})
        b.get('https://trends.google.com/trends/', params={'geo': 'US'})
        self.assertNotEqual(a.key, b.key)
        self.assertEqual((a.route, b.route), ('route-1', 'route-2'))

    def fetch_errors(self, count):
        errors = []
        for _ in range(count):
            with self.assertRaises(GatewayError) as error:
                GatewayClient().fetch('https://trends.google.com/trends/')
            errors.append(error.exception)
        return errors

    def test_three_outcomes(self):
        # D-135: unavailable (503) waits without spending an attempt; failed 502 retries
        # the URL later; failed 400 is our own bad request.
        self.gateway.fail = [
            (503, 'pool_busy'),
            (502, 'attempts_exhausted', {'reason': 'challenge'}),
            (400, 'unknown_site'),
            (502, 'request_failed:ProxyError'),
            (503, 'session_ended'),
            (503, 'rate_limited', {'reason': 'rate_limited', 'retry_after': 42}),
        ]
        found = [
            (e.code, e.outcome, classify(e), e.retry_later, e.rate_limited, e.retry_after) for e in self.fetch_errors(6)
        ]
        self.assertEqual(
            found,
            [
                ('pool_busy', 'unavailable', 'unavailable', False, False, None),
                ('attempts_exhausted', 'failed', 'error', True, False, None),
                ('unknown_site', 'failed', 'error', False, False, None),
                ('request_failed:ProxyError', 'failed', 'error', True, False, None),
                ('session_ended', 'unavailable', 'unavailable', False, False, None),
                ('rate_limited', 'unavailable', 'unavailable', False, True, 42.0),
            ],
        )
        self.assertEqual(self.fetch_errors(0), [])

    def test_gateway_without_outcome_is_read_by_status(self):
        self.gateway.legacy = True
        self.gateway.fail = [(503, 'pool_busy'), (502, 'attempts_exhausted'), (400, 'unknown_site')]
        self.assertEqual(
            [(e.outcome, classify(e)) for e in self.fetch_errors(3)],
            [('unavailable', 'unavailable'), ('failed', 'error'), ('failed', 'error')],
        )
        page = GatewaySession().get('https://trends.google.com/trends/')
        self.assertEqual((page.status_code, page.replaced), (200, False))

    def test_attempts_exhausted_is_not_a_rate_limit(self):
        self.gateway.fail = [(502, 'attempts_exhausted', {'reason': 'rate_limited'})]
        [error] = self.fetch_errors(1)
        self.assertFalse(error.rate_limited)
        self.assertEqual(classify(error), 'error')

    def test_malformed_gateway_answers_are_gateway_errors(self):
        self.gateway.raw = [(200, b'not json'), (500, b'[1]'), (200, b'{"no": "status"}'), (200, b'{"status": "ok"}')]
        for error in self.fetch_errors(4):
            self.assertEqual((error.outcome, classify(error), error.retry_later), ('failed', 'error', True))

    def test_fixture_rejects_what_the_gateway_rejects(self):
        for url in (
            'http://trends.google.com/',
            'https://trends.google.com:8443/',
            'https://user:pw@trends.google.com/',
            'https://example.org/',
        ):
            with self.assertRaises(GatewayError) as error:
                GatewayClient().fetch(url)
            self.assertEqual(error.exception.code, 'unknown_site')

    def test_headers_are_case_insensitive(self):
        page = gateway_client.Page({'status': 200, 'headers': {'retry-after': '301'}})
        self.assertEqual(page.headers.get('Retry-After'), '301')

    def test_worker_key_is_reused_then_rotated(self):
        clock = [0]
        self.assertEqual(StickyKey().max_age, 420)
        # Named by the worker slot, not the process: a restart does not change the prefix.
        self.assertRegex(StickyKey(slot=3).session().key, r'^trends-queue-w3-[0-9a-f]{12}$')
        self.assertNotIn(str(os.getpid()), StickyKey(slot=0).session().key.split('-')[2])
        keys = StickyKey(max_age=600, clock=lambda: clock[0])
        first = keys.session().key
        self.assertEqual(keys.session().key, first)
        keys.rotate()
        second = keys.session().key
        self.assertNotEqual(second, first)
        clock[0] = 600
        self.assertNotEqual(keys.session().key, second)

    def test_google_status_is_kept_on_response(self):
        # A 429 never reaches us as a page (D-136); any Google status that does is
        # an ordinary error of that page.
        self.gateway.page_status = [429]
        page = GatewaySession().get('https://trends.google.com/trends/')
        with self.assertRaises(Exception) as error:
            page.raise_for_status()
        self.assertEqual(error.exception.response.status_code, 429)
        self.assertEqual(classify(error.exception), 'error')

    def test_unreachable_gateway_never_falls_back(self):
        with self.assertRaises(GatewayError) as error:
            GatewayClient(f'http://127.0.0.1:{closed_port()}', timeout=2).fetch('https://trends.google.com/trends/')
        self.assertEqual((error.exception.outcome, classify(error.exception)), ('unavailable', 'unavailable'))


class CollectorTests(GatewayTestCase):
    def test_collect_through_gateway(self):
        from trends.tools.collect_trends import collect

        with tempfile.TemporaryDirectory() as directory:
            code, result = collect(['vpn', 'proxy'], 'today 12-m', '', Path(directory))
        self.assertEqual((code, result['status'], result['rows'], result['complete_periods']), (0, 'ok', 53, 52))
        self.assertEqual(
            result['transport'], {'service': 'request_gateway', 'provider': 'route-1', 'method': 'explore-api'}
        )
        self.assertEqual(len(self.keys()), 1)

    def test_rate_limit_cooldown_is_the_gateways_retry_after(self):
        from trends.tools.collect_trends import collect

        self.gateway.fail = [(503, 'rate_limited', {'reason': 'rate_limited', 'retry_after': 42})]
        with tempfile.TemporaryDirectory() as directory:
            code, result = collect(['vpn'], 'today 12-m', '', Path(directory))
        self.assertEqual(
            (code, result['status'], result['retry_after_seconds'], result['gateway_error']),
            (2, 'rate_limited', 42, 'rate_limited'),
        )

    def test_exhausted_gateway_is_an_error_retried_in_a_minute(self):
        from trends.tools.collect_trends import collect

        self.gateway.fail = [(502, 'attempts_exhausted')]
        with tempfile.TemporaryDirectory() as directory:
            code, result = collect(['vpn'], 'today 12-m', '', Path(directory))
        self.assertEqual(
            (code, result['status'], result['retry_after_seconds'], result['gateway_error']),
            (1, 'error', 60, 'attempts_exhausted'),
        )

    def test_no_curl_session_on_gateway_transport(self):
        from trends.tools.collect_trends import fetch_google

        with patch('curl_cffi.requests.Session') as session:
            fetch_google(['vpn'], 'today 12-m', '')
        session.assert_not_called()


class QueueTests(GatewayTestCase):
    """The worker's turns (weights.step, graph_queue.step) against the gateway fixture."""

    def setUp(self):
        super().setUp()
        from trends.collector import queue_worker as q

        self.q = q
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.db = q.connect(Path(self.tmp.name) / 'queue.sqlite')
        self.addCleanup(self.db.close)
        with self.db:
            # The reference weight is the first root of a new database (#70); these tests compare on 'vpn'.
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            q.enqueue(self.db, ['vpn price'])

    def turn(self, **options):
        """One comparison turn: timeline, weight and related queries on the worker's key."""
        from trends.collector import weights

        return weights.step(self.db, self.q, **options)

    def retry(self):
        """(attempts, ready) of the comparison retry of 'vpn price', or None."""
        row = self.db.execute("SELECT attempts, ready FROM weight_retry WHERE term='vpn price'").fetchone()
        return None if row is None else tuple(row)

    def requeue(self):
        with self.db:
            self.db.execute('DELETE FROM weight_retry')

    def test_comparison_turn_saves_weight_series_and_related_on_one_route(self):
        self.assertEqual(self.turn(), 'saved')
        self.assertEqual(
            tuple(self.db.execute("SELECT anchor,provider FROM comparison").fetchone()), ('vpn', 'route-1')
        )
        batch = self.db.execute('SELECT term,provider,rows FROM batch').fetchone()
        self.assertEqual(tuple(batch), ('vpn price', 'route-1', 53))
        self.assertEqual(self.db.execute("SELECT state FROM query WHERE term='vpn price'").fetchone()[0], 'done')
        self.assertEqual(self.db.execute('SELECT provider FROM related_response').fetchone()[0], 'route-1')
        self.assertEqual(self.db.execute("SELECT count(*) FROM related_edge").fetchone()[0], 2)
        self.assertEqual(len(self.keys()), 1)

    def test_worker_reuses_one_gateway_session_across_jobs(self):
        with self.db:
            self.q.enqueue(self.db, ['second'])
        self.assertEqual(self.turn(), 'saved')
        self.assertEqual(self.turn(related_first=True), 'saved')
        self.assertEqual(self.db.execute('SELECT count(*) FROM related_response').fetchone()[0], 6)
        self.assertEqual(len(self.keys()), 1)
        self.assertEqual(len(self.gateway.sessions), 1)
        # One warmup for the key's session, not one per comparison (#69).
        warmups = [u for _, u in self.gateway.requests if u.startswith('https://trends.google.com/trends/?')]
        self.assertEqual(len(warmups), 1)

    def test_suggestion_step(self):
        from trends.collector import graph_queue

        self.assertEqual(graph_queue.step(self.db, self.q), 'saved')
        children = {r[0] for r in self.db.execute("SELECT child FROM edge WHERE parent='vpn price'")}
        self.assertEqual(children, {'vpn price price', 'vpn price service'})
        self.assertEqual(self.keys(), {None})  # single request: pooled session, no sticky key

    def test_replaced_comparison_widget_explores_again(self):
        self.gateway.replace_on = ['/trends/api/widgetdata/multiline']
        self.assertEqual(self.turn(), 'saved')
        explores = [u for _, u in self.gateway.requests if '/trends/api/explore' in u]
        self.assertEqual(len(explores), 2)

    def test_replaced_explore_page_restarts_the_chain_on_the_same_key(self):
        # D-136: the gateway moved the key mid-chain and marked the page replaced.
        self.gateway.replace_on = ['/trends/api/explore']
        self.assertEqual(self.turn(), 'saved')
        warmups = [u for _, u in self.gateway.requests if u.startswith('https://trends.google.com/trends/?')]
        self.assertEqual(len(warmups), 2)
        self.assertEqual(len(self.keys()), 1)

    def test_session_replaced_on_every_try_gives_up_without_spending_attempts(self):
        self.gateway.replace_on = ['/trends/api/explore'] * 3
        self.assertEqual(self.turn(), 'deferred')
        self.assertEqual(self.retry()[0], 0)

    def test_replaced_session_mid_operation_is_an_error_and_rotates_key(self):
        # A gateway that moves the key without saying so: the old token fails.
        self.gateway.replace_after_explore = True
        self.assertEqual(self.turn(), 'error')
        self.assertEqual(self.retry()[0], 1)
        self.gateway.replace_after_explore = False
        self.requeue()
        self.assertEqual(self.turn(), 'saved')
        self.assertEqual(len(self.keys()), 2)

    def test_route_failure_retries_the_url_later_with_a_growing_wait(self):
        # 502 (request_failed:*, attempts_exhausted): the comparison waits 60 s x 2^n
        # for n 502s in a row, no attempt spent; a success starts again from a minute.
        def fail_once(code, expected):
            self.requeue()
            self.gateway.fail = [(502, code)]
            now = time.time()
            self.assertEqual(self.turn(), 'deferred')
            attempts, ready = self.retry()
            self.assertEqual(attempts, 0)
            self.assertAlmostEqual(ready - now, expected, delta=5)
            # The URL waits, not the gateway.
            self.assertTrue(self.q.gateway_ready(self.db))
            return round((ready - now) / 10) * 10

        waits = [
            fail_once(code, wait)
            for code, wait in (
                ('request_failed:ProxyError', 60),
                ('attempts_exhausted', 120),
                ('request_failed:Timeout', 240),
            )
        ]
        self.assertEqual(waits, [60, 120, 240])
        self.requeue()
        self.assertEqual(self.turn(), 'saved')
        with self.db:
            self.db.execute('DELETE FROM weight')
            self.db.execute("INSERT OR IGNORE INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
        self.assertEqual(fail_once('attempts_exhausted', 60), 60)

    def test_route_failure_wait_stops_at_a_day(self):
        with self.db:
            self.db.execute("INSERT INTO network_streak VALUES('weight','vpn price',30)")
        self.assertEqual(self.q.network_delay(self.db, 'weight', ['vpn price']), self.q.NETWORK_RETRY_CAP)
        self.assertEqual(self.q.NETWORK_RETRY_CAP, 86400)

    def test_unavailable_gateway_keeps_attempt_and_pauses(self):
        self.gateway.fail = [(503, 'session_ended')]
        self.assertEqual(self.turn(), 'no_route')
        self.assertIsNone(self.retry())
        self.assertFalse(self.q.gateway_ready(self.db))
        self.assertEqual([r[0] for r in self.db.execute('SELECT key FROM route_pause')], ['gateway'])
        before = len(self.gateway.requests)
        self.assertEqual(self.turn(), 'no_route')
        self.assertEqual(len(self.gateway.requests), before)

    def test_pool_busy_pauses_only_this_slot_briefly(self):
        self.gateway.fail = [(503, 'pool_busy')]
        now = time.time()
        self.assertEqual(self.turn(), 'no_route')
        self.assertIsNone(self.retry())
        pauses = dict(self.db.execute('SELECT key,until FROM route_pause'))
        self.assertEqual(set(pauses), {'gateway:w0'})
        self.assertGreaterEqual(pauses['gateway:w0'], now + self.q.POOL_BUSY_PAUSE)
        self.assertLessEqual(pauses['gateway:w0'], time.time() + self.q.POOL_BUSY_PAUSE + self.q.POOL_BUSY_JITTER)
        self.assertEqual(self.q.pause_reason(self.db), 'gateway pool busy')
        before = len(self.gateway.requests)
        self.assertEqual(self.turn(), 'no_route')
        self.assertEqual(len(self.gateway.requests), before)
        # Another worker slot is not held back by this slot's pause.
        with patch.object(gateway_client, 'worker_key', StickyKey(slot=1)):
            self.assertTrue(self.q.gateway_ready(self.db))
            self.assertEqual(self.turn(owner='w1'), 'saved')
            self.assertTrue(all('-w1-' in key for key, _ in self.gateway.requests[before:]))

    def test_key_is_kept_unless_the_session_is_at_fault(self):
        kept = [
            (0, 'gateway_unreachable:URLError'),
            (503, 'session_ended'),
            (503, 'no_route'),
            (503, 'rate_limited'),
            (400, 'unknown_site'),
        ]
        rotated = [(502, 'attempts_exhausted'), (502, 'request_failed:ProxyError'), (502, 'invalid_gateway_response')]
        for status, code in kept + rotated:
            with self.subTest(code=code):
                gateway_client.worker_key.session()
                self.q.failed_operation(GatewayError(status, code, status >= 500))
                self.assertEqual(gateway_client.worker_key.key is None, (status, code) in rotated)
        google = RuntimeError('401')
        google.response = gateway_client.Page({'status': 401})
        gateway_client.worker_key.session()
        self.q.failed_operation(google)
        self.assertIsNone(gateway_client.worker_key.key)
        gateway_client.worker_key.session()
        self.q.failed_operation(ValueError('No usable timeline'))
        self.assertIsNotNone(gateway_client.worker_key.key)

    def test_repeated_pool_busy_on_one_key_rotates_it(self):
        clock = [0]
        keys = StickyKey(clock=lambda: clock[0], slot=0)
        with patch.object(gateway_client, 'worker_key', keys):
            first = keys.session().key
            self.q.failed_operation(GatewayError(503, 'pool_busy'))
            self.assertEqual(keys.key, first)
            clock[0] = gateway_client.BUSY_REPEAT_SECONDS + 1
            self.q.failed_operation(GatewayError(503, 'pool_busy'))
            self.assertEqual(keys.key, first)  # long apart: not stuck
            clock[0] += 1
            self.q.failed_operation(GatewayError(503, 'pool_busy'))
            self.assertIsNone(keys.key)

    def test_short_pause_never_cuts_a_longer_one(self):
        with patch.object(self.q.time, 'time', return_value=1000.0):
            self.assertEqual(self.q.pause_gateway(self.db, 300, 'rate limited'), 1300)
            # Another worker's 60 s "unavailable" pause after the 429 keeps the 300 s one.
            self.assertEqual(self.q.pause_gateway(self.db, 60), 1300)
            self.assertEqual(self.q.pause_reason(self.db), 'rate limited')
            self.assertEqual(self.q.pause_gateway(self.db, 600, 'rate limited again'), 1600)
            self.assertEqual(self.q.pause_reason(self.db), 'rate limited again')
        with patch.object(self.q.time, 'time', return_value=1300.0):
            self.assertFalse(self.q.gateway_ready(self.db))

    def test_rate_limit_pauses_every_slot_exactly_retry_after(self):
        # D-136: retry_after is the same for every client and key of the site, so
        # one slot or N slots all wait the gateway's own figure, nothing of ours.
        now = time.time()
        self.gateway.fail = [(503, 'rate_limited', {'reason': 'rate_limited', 'retry_after': 42})]
        self.assertEqual(self.turn(), 'no_route')
        until = self.db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()[0]
        self.assertAlmostEqual(until, now + 42, delta=3)
        self.assertIsNone(self.retry())
        self.assertEqual(self.q.pause_reason(self.db), 'rate limited')
        with patch.object(gateway_client, 'worker_key', StickyKey(slot=1)):
            self.assertFalse(self.q.gateway_ready(self.db))
            # Slot 1 hears the same retry_after: the pause stays where it was.
            self.q.gateway_failure(
                self.db, GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', until - time.time())
            )
        self.assertAlmostEqual(
            self.db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()[0], until, delta=1
        )

    def test_unavailable_with_retry_after_waits_that_long(self):
        now = time.time()
        self.gateway.fail = [(503, 'route_resting', {'retry_after': 7})]
        self.assertEqual(self.turn(), 'no_route')
        until = self.db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()[0]
        self.assertAlmostEqual(until, now + 7, delta=3)
        self.assertEqual(self.q.pause_reason(self.db), 'gateway route_resting')

    def test_page_error_pauses_nothing(self):
        self.gateway.page_status = [404]
        self.assertEqual(self.turn(), 'error')
        self.assertTrue(self.q.gateway_ready(self.db))
        self.assertEqual(self.retry()[0], 1)

    def test_googles_refusal_page_pauses_and_charges_nothing(self):
        # A 403/429 page the gateway let through is Google refusing us, not the query (#68, ADR-0018).
        self.gateway.page_status = [429]
        self.assertEqual(self.turn(), 'no_route')
        self.assertFalse(self.q.gateway_ready(self.db))
        self.assertEqual(self.q.pause_reason(self.db), 'google blocked (HTTP 429)')
        self.assertIsNone(self.retry())

    def test_stopped_gateway_reports_no_route(self):
        with patch.dict(os.environ, {'TRENDS_GATEWAY_URL': f'http://127.0.0.1:{closed_port()}'}):
            self.assertEqual(self.turn(), 'no_route')
        self.assertIsNone(self.retry())


class NoLegacyImportsTests(unittest.TestCase):
    def test_no_session_provider_or_hub_sdk(self):
        # Production modules and every test module.
        for path in [*(ROOT / 'trends').rglob('*.py'), *(ROOT / 'tests').rglob('*.py')]:
            if path == Path(__file__).resolve():
                continue
            text = path.read_text(encoding='utf-8')
            for name in ('session_provider', 'hub_client', 'VPNHubClient'):
                self.assertNotIn(name, text, f'{path.name} still uses {name}')


if __name__ == '__main__':
    unittest.main()
