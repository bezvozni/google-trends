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
        self.db = q.connect(Path(self.tmp.name)/'test.sqlite')
        with self.db: q.enqueue(self.db,['VPN',' vpn '])
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def test_save_and_discover_once(self):
        def fetch(term, discover):
            self.assertFalse(discover)
            return pd.DataFrame({term:[20,50], 'isPartial':[False,True]}, index=pd.to_datetime(['2026-01-01','2026-01-08'])), ['vpn','vpn price'], 'test', None, 90
        self.assertEqual(q.step(self.db,fetch),'saved')
        self.assertEqual(self.db.execute('select count(*) from series').fetchone()[0],2)
        self.assertEqual(self.db.execute('select count(*) from query').fetchone()[0],2)
        self.assertEqual(q.step(self.db,fetch),'saved')
    def test_rate_limit_survives_reconnect(self):
        def fail(*args):
            error=RuntimeError('secret must not be stored')
            error.response=SimpleNamespace(status_code=429)
            raise error
        self.assertEqual(q.step(self.db,fail),'error')
        self.assertEqual(self.db.execute('select ready_at from query').fetchone()[0],0)
        self.assertEqual(self.db.execute('select state from query').fetchone()[0],'pending')
        self.assertIsNone(self.db.execute("select name from sqlite_master where name='event'").fetchone())
        other=q.connect(Path(self.tmp.name)/'test.sqlite')
        self.assertEqual(q.step(other,fail),'error')
        other.close()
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

    def test_bad_result_never_marks_done(self):
        self.assertEqual(q.step(self.db,lambda *a:(pd.DataFrame(),[], 'test',None,90)),'error')
        self.assertEqual(self.db.execute('select count(*) from batch').fetchone()[0],0)
        self.assertEqual(self.db.execute('select state from query').fetchone()[0],'pending')

if __name__=='__main__': unittest.main()
