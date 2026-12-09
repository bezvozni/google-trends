import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from trends.collector import graph_queue
from trends.collector import queue_worker as q
from trends.collector import related_queue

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
        from trends.google.gateway_client import GatewayError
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
        from trends.google.gateway_client import GatewayError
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


class MainLoopTests(unittest.TestCase):
    """main(): which step each turn runs, the waits between turns and the CLI commands (#60)."""

    def setUp(self):
        from trends.google import gateway_client
        tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        for patcher in (patch.object(q, 'STATE', self.state),
                        patch.object(gateway_client, 'worker_key', gateway_client.StickyKey()),
                        patch.object(gateway_client, 'CASES', None),
                        # The pace between turns (#69) has its own tests.
                        patch.object(q, 'TURN_INTERVAL', 0),
                        patch.dict(q.os.environ, {})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(q.use_slot, 0)
        self.addCleanup(self.close_log)

    def close_log(self):
        for handler in list(q._log.handlers):
            q._log.removeHandler(handler)
            handler.close()

    def run_main(self, *argv, phases=(), turns=None):
        """Run main() with weights/graph steps replaced; stop at the `turns`-th sleep."""
        from trends.collector import graph_queue
        from trends.collector import weights
        calls, sleeps, phases = [], [], list(phases)

        def weights_step(db, queue, related_first=False):
            calls.append('related' if related_first else 'weights')
            return phases.pop(0)

        def graph_step(db, queue):
            calls.append('graph')
            return phases.pop(0)

        def sleep(seconds):
            sleeps.append(seconds)
            if turns is not None and len(sleeps) >= turns:
                raise KeyboardInterrupt

        with patch.object(weights, 'step', weights_step), patch.object(graph_queue, 'step', graph_step), \
                patch.object(q.time, 'sleep', sleep), patch('sys.argv', ['queue_worker', *argv]):
            try:
                q.main()
            except KeyboardInterrupt:
                pass
        return calls, sleeps

    def log(self):
        return (self.state / 'worker.log').read_text(encoding='utf-8')

    def test_turns_rotate_weights_related_first_and_suggestions(self):
        calls, sleeps = self.run_main(phases=['saved', 'saved', 'saved', 'idle', 'idle', 'idle'], turns=1)
        # Turn 1 weights, 2 related first, 3 suggestions; an idle comparison turn
        # falls back to suggestions in the same turn.
        self.assertEqual(calls, ['weights', 'related', 'graph', 'weights', 'graph'])
        self.assertEqual(sleeps, [10])
        log = self.log()
        self.assertIn('queue started', log)
        self.assertIn('turn 4 idle', log)
        self.assertIn('wait 10s: query retry', log)
        db = q.connect(self.state / 'trends.sqlite')
        self.addCleanup(db.close)
        # Roots are enqueued and the stopped worker's row is gone.
        self.assertTrue(db.execute('SELECT count(*) FROM query').fetchone()[0] >= len(q.SEEDS))
        self.assertEqual(db.execute('SELECT count(*) FROM worker').fetchone()[0], 0)

    def test_waits_name_their_reason_and_crashes_back_off(self):
        def boom(*args, **kwargs):
            raise RuntimeError('database hiccup')
        from trends.collector import weights
        calls, sleeps = self.run_main(phases=['maintenance', 'no_route'], turns=2)
        self.assertEqual(sleeps, [10, 10])
        self.assertIn('wait 10s: maintenance pause', self.log())
        self.assertIn('wait 10s: gateway unavailable', self.log())
        self.close_log()
        with patch.object(weights, 'step', boom):
            from trends.collector import graph_queue
            with patch.object(graph_queue, 'step', boom), patch.object(q.time, 'sleep') as sleep, \
                    patch('sys.argv', ['queue_worker']):
                sleep.side_effect = [None, None, KeyboardInterrupt]
                try:
                    q.main()
                except KeyboardInterrupt:
                    pass
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [20, 40, 80])
        self.assertIn('step crashed (1 in a row): RuntimeError: database hiccup', self.log())
        self.assertIn('wait 20s: step crash', self.log())

    def test_unreadable_database_after_a_crash_ends_the_worker(self):
        """The supervisor restarts a worker whose database fails; it does not loop on it."""
        import sqlite3
        from trends.collector import graph_queue
        from trends.collector import weights
        def broken(*args, **kwargs):
            raise sqlite3.DatabaseError('database disk image is malformed')
        real_wait = q.wait_after
        def wait_on_broken(db, phase, failures):
            class Broken:
                def execute(self, *a):
                    raise sqlite3.DatabaseError('database disk image is malformed')
            return real_wait(Broken(), phase, failures)
        with patch.object(weights, 'step', broken), patch.object(graph_queue, 'step', broken), \
                patch.object(q, 'wait_after', wait_on_broken), patch.object(q.time, 'sleep') as sleep, \
                patch('sys.argv', ['queue_worker']):
            with self.assertRaises(sqlite3.DatabaseError):
                q.main()
        sleep.assert_not_called()
        self.assertIn('queue exiting', self.log())

    def test_once_runs_one_turn(self):
        calls, sleeps = self.run_main('--once', phases=['idle', 'idle'])
        self.assertEqual((calls, sleeps), (['weights', 'graph'], []))

    def test_lowered_slot_count_ends_the_worker_between_turns(self):
        with patch.object(q.worker_slots, 'slots', return_value=0):
            calls, sleeps = self.run_main(phases=['saved'])
        self.assertEqual((calls, sleeps), (['weights'], []))
        self.assertIn('slot 0 is beyond worker_slots; exiting', self.log())

    def test_commands(self):
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            self.run_main('--add', 'New Root', '  new root ')
            self.run_main('--slots', '3')
            self.run_main('--pause')
            self.run_main('--status')
        status = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(out.getvalue().splitlines()[0], '3')
        self.assertEqual(status['phase'], 'status')
        self.assertEqual(status['queries'], {'maintenance_pending': 1})
        self.run_main('--resume')
        db = q.connect(self.state / 'trends.sqlite')
        self.addCleanup(db.close)
        self.assertEqual(q.worker_slots.slots(db), 3)
        self.assertEqual([tuple(r) for r in db.execute('SELECT term,state FROM query')], [('new root', 'pending')])
