import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
import graph_queue
import queue_worker as q
import related_queue

class SeedsTests(unittest.TestCase):
    """Issue #57: roots come from data/queue/seeds.txt when it exists."""
    def test_file_replaces_the_builtin_roots(self):
        with tempfile.TemporaryDirectory(dir=q.ROOT) as tmp:
            self.assertEqual(q.seeds(tmp), q.SEEDS)
            (Path(tmp)/'seeds.txt').write_text('\ufeff# new collection\nAI Video\n\n  ai video  # same root\n', encoding='utf-8')
            self.assertEqual(q.seeds(tmp), ['AI Video', 'ai video'])
            db = q.connect(Path(tmp)/'t.sqlite')
            try:
                with db: q.enqueue(db, q.seeds(tmp))
                self.assertEqual([t for t, in db.execute('SELECT term FROM query')], ['ai video'])
            finally:
                db.close()


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.db = q.connect(Path(self.tmp.name)/'test.sqlite')
        self.addCleanup(self.db.close)
        with self.db: q.enqueue(self.db,['VPN',' vpn '])
    def test_rate_limit_waits_the_gateways_retry_after_and_spends_no_attempt(self):
        from gateway_client import GatewayError
        calls = []

        def fail(term):
            calls.append(term)
            raise GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', 2400)

        with patch.object(q.time, 'time', return_value=1000):
            self.assertEqual(graph_queue.step(self.db, q, fail), 'no_route')
        # The term is not at fault: no attempt spent, no wait of its own.
        self.assertEqual(tuple(self.db.execute("SELECT state,ready_at,attempts FROM discovery WHERE term='vpn'").fetchone()),
                         ('pending', 0, 0))
        # The gateway's retry_after, nothing longer of our own (no 300 s minimum, no Retry-After).
        self.assertEqual(self.db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()[0], 3400)
        with patch.object(q.time, 'time', return_value=3399):
            self.assertFalse(q.gateway_ready(self.db))
            self.assertEqual(graph_queue.step(self.db, q, fail), 'no_route')
        self.assertIsNone(self.db.execute("select name from sqlite_master where name='event'").fetchone())

        other = q.connect(Path(self.tmp.name) / 'test.sqlite')
        self.addCleanup(other.close)
        with patch.object(q.time, 'time', return_value=3400):
            self.assertTrue(q.gateway_ready(other))
            self.assertEqual(graph_queue.step(other, q, lambda term: calls.append(term) or []), 'saved')
        self.assertEqual(calls, ['vpn', 'vpn'])

    def test_gateway_pause_is_global_and_expires(self):
        with patch.object(q.time, 'time', return_value=1000.0):
            self.assertTrue(q.gateway_ready(self.db))
            self.assertIsNone(q.pause_reason(self.db))
            self.assertEqual(q.pause_gateway(self.db, 300, 'rate limited'), 1300)
            self.assertFalse(q.gateway_ready(self.db))
            self.assertEqual(q.pause_reason(self.db), 'rate limited')
            self.assertEqual(graph_queue.step(self.db, q, lambda term: self.fail('paused')), 'no_route')
        with patch.object(q.time, 'time', return_value=1300.0):
            self.assertTrue(q.gateway_ready(self.db))
            self.assertIsNone(q.pause_reason(self.db))

    def test_hub_era_route_data_is_kept(self):
        with self.db:
            self.db.execute("INSERT INTO route_pause VALUES('psiphon-de-2',9999999999)")
            self.db.execute("INSERT INTO route_health(key,strikes) VALUES('psiphon-de-2',3)")
            self.db.execute("INSERT INTO hub_busy_route VALUES('psiphon-de-2',1)")
        other = q.connect(Path(self.tmp.name)/'test.sqlite')
        self.addCleanup(other.close)
        # Per-route rows neither pause the gateway nor disappear.
        self.assertTrue(q.gateway_ready(other))
        for table in ('route_pause', 'route_health', 'hub_busy_route'):
            self.assertEqual(other.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1)

    def test_failure_classes(self):
        from gateway_client import GatewayError
        captcha = RuntimeError('x'); captcha.google_state = 'captcha_required'
        captcha.response = SimpleNamespace(status_code=200, headers={})
        # No own recognition of protection or limits (ADR-0010): the gateway decides.
        cases = [(GatewayError(503, 'pool_busy'), 'unavailable'),
                 (GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', 30), 'unavailable'),
                 (GatewayError(502, 'attempts_exhausted'), 'network'),
                 (GatewayError(400, 'unknown_site', False), 'error'),
                 (captcha, 'error'),
                 (ConnectionError('reset'), 'network'),
                 (ValueError('No usable timeline'), 'error')]
        for exc, kind in cases:
            with self.subTest(kind=kind, exc=type(exc).__name__):
                self.assertEqual(q.gateway_failure(self.db, exc)[0], kind)
                q.end_gateway_pause(self.db)

    def test_redact_hides_proxy_credentials(self):
        text = q.redact('Failed http://lease:p4ss@127.0.0.1:9000 token=abc&x=1')
        self.assertNotIn('p4ss', text)
        self.assertNotIn('abc', text)
        self.assertIn('127.0.0.1:9000', text)

    def test_watchdog_exits_without_progress_but_not_while_waiting(self):
        with patch.object(q, 'STATE', Path(self.tmp.name)):
            watchdog = q.Watchdog()
            self.addCleanup(watchdog.dump.close)
        watchdog.last_progress -= q.NO_PROGRESS_SECONDS + 1
        watchdog.turn('no_route')
        watchdog.last_progress -= q.NO_PROGRESS_SECONDS + 1
        with self.assertRaises(SystemExit) as raised:
            watchdog.turn('error')
        self.assertEqual(raised.exception.code, 4)

    def test_error_does_not_block_other_query(self):
        with self.db: q.enqueue(self.db, ['second'])
        self.assertEqual(graph_queue.step(self.db, q, lambda term: (_ for _ in ()).throw(ValueError())), 'error')
        asked = []
        self.assertEqual(graph_queue.step(self.db, q, lambda term: asked.append(term) or []), 'saved')
        self.assertEqual(asked, ['second'])

    def test_graph_keeps_multiple_parents_without_duplicate_jobs(self):
        with self.db:
            q.enqueue(self.db,['child'],'vpn',12)
            q.enqueue(self.db,['child'],'second',13)
            self.db.execute("UPDATE discovery SET state='done' WHERE term='child'")
            q.enqueue(self.db,['child'],'third',14)
        self.assertEqual(self.db.execute("select count(*) from edge where child='child'").fetchone()[0],3)
        self.assertEqual(self.db.execute("select count(*) from query where term='child'").fetchone()[0],1)
        self.assertEqual(self.db.execute("select state from discovery where term='child'").fetchone()[0],'done')

    def test_network_failure_keeps_the_attempts_of_a_used_up_task(self):
        with self.db:
            self.db.execute("UPDATE discovery SET attempts=4 WHERE term='vpn'")

        def offline(term):
            raise ConnectionError('simulated network outage')

        self.assertEqual(graph_queue.step(self.db, q, offline), 'deferred')
        other = q.connect(Path(self.tmp.name)/'test.sqlite')
        self.addCleanup(other.close)
        row = other.execute("SELECT state,attempts,ready_at FROM discovery WHERE term='vpn'").fetchone()
        self.assertEqual(tuple(row)[:2], ('pending', 4))
        self.assertGreater(row['ready_at'], q.time.time())
        self.assertEqual(graph_queue.step(other, q, lambda term: self.fail('retry too early')), 'idle')
        with other:
            other.execute("UPDATE discovery SET ready_at=0 WHERE term='vpn'")

        def service_unavailable(term):
            from urllib.error import HTTPError
            raise HTTPError('http://localhost', 503, 'unavailable', {}, None)

        self.assertEqual(graph_queue.step(other, q, service_unavailable), 'deferred')
        row = other.execute("SELECT state,attempts FROM discovery WHERE term='vpn'").fetchone()
        self.assertEqual(tuple(row), ('pending', 4))
        with other:
            other.execute("UPDATE discovery SET ready_at=0 WHERE term='vpn'")
        self.assertEqual(graph_queue.step(other, q, lambda term: ['vpn price']), 'saved')
        self.assertEqual(other.execute("SELECT state FROM discovery WHERE term='vpn'").fetchone()[0], 'done')

    def test_reopen_recovers_only_interrupted_claim(self):
        with self.db:
            q.enqueue(self.db, ['finished'])
            self.db.execute("UPDATE query SET state='done',attempts=3 WHERE term='finished'")
            self.db.execute("UPDATE query SET state='running',attempts=4 WHERE term='vpn'")
            self.db.execute("INSERT INTO route_pause VALUES ('existing',9999999999)")
        other = q.connect(Path(self.tmp.name)/'test.sqlite')
        self.addCleanup(other.close)
        q.recover_interrupted(other)
        q.recover_interrupted(other)
        states = other.execute('SELECT term,state,attempts FROM query ORDER BY term').fetchall()
        self.assertEqual([tuple(row) for row in states], [('finished','done',3), ('vpn','pending',3)])
        self.assertEqual(other.execute('SELECT until FROM route_pause').fetchone()[0], 9999999999)


class LiveLoopTests(unittest.TestCase):
    """ADR-0016: a turn is weights.step or graph_queue.step; no single-term steps remain."""

    def test_no_single_timeline_or_related_step(self):
        for module, names in ((q, ('step', 'fetch', 'claim_query', 'finish_query', 'LostClaim')),
                              (related_queue, ('step', 'fetch', 'next_job'))):
            for name in names:
                with self.subTest(module=module.__name__, name=name):
                    self.assertFalse(hasattr(module, name))


if __name__=='__main__': unittest.main()
