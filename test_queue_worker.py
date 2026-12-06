import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from types import SimpleNamespace
import pandas as pd
import queue_worker as q

class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.db = q.connect(Path(self.tmp.name)/'test.sqlite')
        self.addCleanup(self.db.close)
        with self.db: q.enqueue(self.db,['VPN',' vpn '])
    def test_save_and_discover_once(self):
        def fetch(term, discover):
            self.assertFalse(discover)
            return pd.DataFrame({term:[20,50], 'isPartial':[False,True]}, index=pd.to_datetime(['2026-01-01','2026-01-08'])), ['vpn','vpn price'], 'test', None, 90
        self.assertEqual(q.step(self.db,fetch),'saved')
        self.assertEqual(self.db.execute('select count(*) from series').fetchone()[0],2)
        self.assertEqual(self.db.execute('select count(*) from query').fetchone()[0],2)
        self.assertEqual(q.step(self.db,fetch),'saved')
    def test_rate_limit_waits_and_preserves_queue_position_after_reconnect(self):
        calls = []

        def fail(term, *args):
            calls.append(term)
            error = RuntimeError('secret must not be stored')
            error.google_state = 'captcha_required'
            error.response = SimpleNamespace(status_code=429, headers={'Retry-After': '2400'})
            raise error

        with self.db:
            q.enqueue(self.db, ['next term', 'later term'])
            self.db.executemany('UPDATE query SET updated=? WHERE term=?',
                                [(1, 'vpn'), (2, 'next term'), (3, 'later term')])
        with patch.object(q.time, 'time', return_value=1000):
            self.assertEqual(q.step(self.db, fail), 'error')
        self.assertEqual(tuple(self.db.execute("""SELECT state,ready_at,updated,attempts
                         FROM query WHERE term='vpn'""").fetchone()), ('pending', 3400, 1, 0))
        self.assertIsNone(self.db.execute("select name from sqlite_master where name='event'").fetchone())

        def save(term, *args):
            calls.append(term)
            return pd.DataFrame({term: [10]}), [], 'test', None, 0

        other = q.connect(Path(self.tmp.name) / 'test.sqlite')
        self.addCleanup(other.close)
        with patch.object(q.time, 'time', return_value=3399):
            self.assertEqual(q.step(other, save), 'saved')
        with patch.object(q.time, 'time', return_value=3400):
            self.assertEqual(q.step(other, save), 'saved')
        self.assertEqual(calls, ['vpn', 'next term', 'vpn'])
    def test_shared_reporter_gets_saved(self):
        reporter = Mock()
        frame = pd.DataFrame({'vpn':[10]}, index=pd.to_datetime(['2026-01-01']))
        with patch.object(q, '_reporter', reporter):
            self.assertEqual(q.step(self.db, lambda *a:(frame, [], 'test', None, 90)), 'saved')
        self.assertEqual(reporter.step.call_args.args, ('saved',))
        self.assertEqual(reporter.step.call_args.kwargs['worker'], 'queue')
        self.assertEqual(reporter.step.call_args.kwargs['series_rows'], 1)

    def test_broken_monitor_does_not_break_save(self):
        reporter = Mock()
        reporter.step.side_effect = RuntimeError('offline')
        frame = pd.DataFrame({'vpn':[10]}, index=pd.to_datetime(['2026-01-01']))
        with patch.object(q, '_reporter', reporter):
            self.assertEqual(q.step(self.db, lambda *a:(frame, [], 'test', None, 90)), 'saved')
        self.assertEqual(self.db.execute('select count(*) from series').fetchone()[0], 1)

    def test_blocked_route_and_shared_ip_are_skipped(self):
        routes = [dict(id='a',exit_ip='1',healthy=True,available=True),
                  dict(id='alias',exit_ip='1',healthy=True,available=True),
                  dict(id='b',exit_ip='2',healthy=True,available=True)]
        q.block_route(self.db, routes[0], 1800)
        self.assertEqual(q.choose_route(self.db, routes)['id'], 'b')

    def test_google_strikes_double_pause_and_success_resets(self):
        route = dict(id='a', exit_ip='1', healthy=True, available=True)
        with patch.object(q.time, 'time', return_value=1000.0):
            self.assertEqual(q.block_route(self.db, route, 1800, strike=True), 1000 + 1800)
            self.assertEqual(q.block_route(self.db, route, 1800, strike=True), 1000 + 3600)
            for _ in range(5):
                until = q.block_route(self.db, route, 1800, strike=True)
            self.assertEqual(until, 1000 + 1800 * 16)
            self.assertEqual(q.block_route(self.db, route, 60), 1060)
        q.route_ok(self.db, route)
        with patch.object(q.time, 'time', return_value=1000.0):
            self.assertEqual(q.block_route(self.db, route, 1800, strike=True), 1000 + 1800)

    def test_accepted_exits_before_untried_before_struck(self):
        good, fresh, struck = (dict(id=n, exit_ip=n + 'ip', healthy=True, available=True)
                               for n in ('good', 'fresh', 'struck'))
        with patch.object(q.time, 'time', return_value=0.0):
            q.block_route(self.db, struck, 1, strike=True)
        q.route_ok(self.db, good)
        self.assertEqual(q.choose_route(self.db, [struck, fresh, good])['id'], 'good')
        self.assertEqual(q.choose_route(self.db, [struck, fresh])['id'], 'fresh')
        self.assertEqual(q.choose_route(self.db, [struck])['id'], 'struck')

    def test_untried_exit_from_accepted_family_first(self):
        bad_seen, good_seen = (dict(id=n, healthy=True, available=True)
                               for n in ('opera-ip-77-111-244-5', 'psiphon-de-2'))
        q.block_route(self.db, bad_seen, 1, strike=True)
        q.route_ok(self.db, good_seen)
        bad_new, good_new = (dict(id=n, healthy=True, available=True)
                             for n in ('opera-ip-77-111-244-9', 'psiphon-de-3'))
        self.assertEqual(q.route_family('psiphon-auto-pl-2'), 'psiphon-auto-pl')
        self.assertEqual(q.choose_route(self.db, [bad_new, good_new])['id'], 'psiphon-de-3')

    def test_old_hub_refusal_does_not_outrank_google_health(self):
        good, struck = (dict(id=n, healthy=True, available=True) for n in ('good', 'struck'))
        with self.db:
            self.db.execute("INSERT INTO hub_busy_route VALUES('good',?)", (q.time.time() - 3600,))
        q.route_ok(self.db, good)
        q.block_route(self.db, struck, 1, strike=True)
        with patch.object(q.time, 'time', return_value=q.time.time() + 5):
            self.assertEqual(q.choose_route(self.db, [struck, good])['id'], 'good')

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
        self.assertEqual(q.step(self.db, lambda *a: (_ for _ in ()).throw(ValueError())), 'error')
        frame = pd.DataFrame({'second':[10]}, index=pd.to_datetime(['2026-01-01']))
        self.assertEqual(q.step(self.db, lambda *a:(frame, [], 'test', None, 0)), 'saved')

    def test_graph_keeps_multiple_parents_without_duplicate_jobs(self):
        with self.db:
            q.enqueue(self.db,['child'],'vpn',12)
            q.enqueue(self.db,['child'],'second',13)
            self.db.execute("UPDATE discovery SET state='done' WHERE term='child'")
            q.enqueue(self.db,['child'],'third',14)
        self.assertEqual(self.db.execute("select count(*) from edge where child='child'").fetchone()[0],3)
        self.assertEqual(self.db.execute("select count(*) from query where term='child'").fetchone()[0],1)
        self.assertEqual(self.db.execute("select state from discovery where term='child'").fetchone()[0],'done')

    def test_network_failure_remains_pending_after_exhausted_budget(self):
        with self.db:
            self.db.execute("UPDATE query SET attempts=4 WHERE term='vpn'")

        def offline(*args):
            raise ConnectionError('simulated network outage')

        self.assertEqual(q.step(self.db, offline), 'error')
        other = q.connect(Path(self.tmp.name)/'test.sqlite')
        self.addCleanup(other.close)
        row = other.execute("SELECT state,attempts,ready_at FROM query WHERE term='vpn'").fetchone()
        self.assertEqual(tuple(row)[:2], ('pending', 4))
        self.assertGreater(row['ready_at'], q.time.time())
        self.assertEqual(q.step(other, lambda *a: self.fail('retry too early')), 'idle')
        with other:
            other.execute("UPDATE query SET ready_at=0 WHERE term='vpn'")

        def service_unavailable(*args):
            from urllib.error import HTTPError
            raise HTTPError('http://localhost', 503, 'unavailable', {}, None)

        self.assertEqual(q.step(other, service_unavailable), 'error')
        row = other.execute("SELECT state,attempts FROM query WHERE term='vpn'").fetchone()
        self.assertEqual(tuple(row), ('pending', 4))
        with other:
            other.execute("UPDATE query SET ready_at=0 WHERE term='vpn'")
        frame = pd.DataFrame({'vpn': [10]}, index=pd.to_datetime(['2026-01-01']))
        self.assertEqual(q.step(other, lambda *a: (frame, [], 'test', None, 0)), 'saved')
        self.assertEqual(other.execute('SELECT count(*) FROM batch').fetchone()[0], 1)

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

    def test_bad_result_never_marks_done(self):
        self.assertEqual(q.step(self.db,lambda *a:(pd.DataFrame(),[], 'test',None,90)),'error')
        self.assertEqual(self.db.execute('select count(*) from batch').fetchone()[0],0)
        self.assertEqual(self.db.execute('select state from query').fetchone()[0],'pending')

if __name__=='__main__': unittest.main()
