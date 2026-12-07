import unittest
import related_queue as r
class RelatedTests(unittest.TestCase):
 def test_types_and_breakout(self):
  p={'default':{'rankedList':[{'rankedKeyword':[{'query':'vpn free','value':100,'formattedValue':'100'}]},{'rankedKeyword':[{'query':'vpn new','value':6000,'formattedValue':'Breakout'}]}]}}
  rows=r.parse(p);self.assertEqual(rows[0]['kind'],'trends_top');self.assertEqual(rows[1]['kind'],'trends_rising');self.assertEqual(rows[1]['formatted'],'Breakout')
 def test_empty_valid(self):self.assertEqual(r.parse({'default':{'rankedList':[{},{}]}}),[])
 def test_bad_response_not_empty(self):
  with self.assertRaises(ValueError):r.parse({})


class RelatedQueueTests(unittest.TestCase):
    def setUp(self):
        import queue_worker
        import tempfile
        from pathlib import Path

        self.queue = queue_worker
        tmp = tempfile.TemporaryDirectory(dir=queue_worker.ROOT)
        self.addCleanup(tmp.cleanup)
        self.db = queue_worker.connect(Path(tmp.name) / 'trends.sqlite')
        self.addCleanup(self.db.close)

    def test_weight_then_depth_and_branch_policy(self):
        with self.db:
            self.queue.enqueue(self.db, ['root'])
            self.queue.enqueue(self.db, ['deep', 'weighted', 'blocked'], 'root', 4)
            self.queue.enqueue(self.db, ['shallow'], 'root', 1)
            self.db.execute("INSERT INTO related_job(term) SELECT term FROM query WHERE term!='root'")
            self.db.executemany("INSERT INTO weight VALUES (?, ?, 1, 1, NULL, 0, 'measured')",
                                [('weighted', 1), ('blocked', 2)])
            self.db.execute("INSERT INTO branch_policy VALUES ('blocked',1,0)")
            # Deep nodes are expanded only in an open analyst tier (#48).
            self.db.execute('CREATE TABLE verdict(term TEXT, root TEXT, tier TEXT)')
            self.db.executemany("INSERT INTO verdict VALUES(?, 'root', 'main')", [('deep',), ('weighted',), ('blocked',)])
        self.assertEqual(r.next_job(self.db)['term'], 'weighted')
        with self.db:
            self.db.execute("UPDATE related_job SET state='done' WHERE term='weighted'")
        self.assertEqual(r.next_job(self.db)['term'], 'shallow')

    def test_top_and_rising_enqueue_unique_new_terms(self):
        with self.db:
            self.queue.enqueue(self.db, ['root', 'existing'])
            self.db.execute("INSERT INTO related_job(term) VALUES ('root')")
        payload = {'default': {'rankedList': [
            {'rankedKeyword': [{'query': 'existing'}, {'query': 'shared'}]},
            {'rankedKeyword': [{'query': 'shared'}, {'query': 'rising only'}]},
        ]}}
        found, added = r.save(self.db, self.queue, 'root', 0, 'test', payload)
        self.assertEqual((found, added), (4, ['shared', 'rising only']))
        self.assertEqual(self.db.execute("SELECT count(*) FROM related_edge WHERE child='shared'").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM query WHERE state='pending' AND parent='root'").fetchone()[0], 2)


    def test_gateway_failures_do_not_charge_the_parent(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from gateway_client import GatewayError

        with self.db:
            self.queue.enqueue(self.db, ['root'])
        with patch.object(r.time, 'time', return_value=1000):
            fetch = lambda *a: (_ for _ in ()).throw(GatewayError(503, 'session_ended'))
            self.assertEqual(r.step(self.db, self.queue, fetch), 'no_route')
            job = self.db.execute("SELECT state,attempts,ready FROM related_job WHERE term='root'").fetchone()
            self.assertEqual(tuple(job), ('pending', 0, 0))
            self.assertEqual(dict(self.db.execute('SELECT key,until FROM route_pause')), {'gateway': 1060})
            # The gateway pause gates the next try without a request.
            self.assertEqual(r.step(self.db, self.queue, lambda *a: self.fail('paused')), 'no_route')
        with patch.object(r.time, 'time', return_value=1060):
            def limited(*a):
                raise GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', 90)
            self.assertEqual(r.step(self.db, self.queue, limited), 'no_route')
            job = self.db.execute("SELECT state,attempts,ready FROM related_job WHERE term='root'").fetchone()
            self.assertEqual(tuple(job), ('pending', 0, 0))
            # The gateway's retry_after, not a 300 s pause of ours.
            self.assertEqual(dict(self.db.execute('SELECT key,until FROM route_pause')), {'gateway': 1150})
            self.assertEqual(self.queue.pause_reason(self.db), 'rate limited')
        with patch.object(r.time, 'time', return_value=1150):
            def route_failed(*a):
                raise GatewayError(502, 'request_failed:Timeout', True, 'failed')
            self.assertEqual(r.step(self.db, self.queue, route_failed), 'deferred')
            job = self.db.execute("SELECT state,attempts,ready FROM related_job WHERE term='root'").fetchone()
            self.assertEqual(tuple(job), ('pending', 0, 1210))  # first 502 in a row: a minute


    def test_related_run_passes_and_records_the_common_window(self):
        from unittest.mock import patch
        window = '2025-11-22 2026-11-22'
        payload = {'default': {'rankedList': [
            {'rankedKeyword': [{'query': 'new top', 'value': 100}]},
            {'rankedKeyword': [{'query': 'new rising', 'value': 500}]},
        ]}}
        with self.db:
            self.queue.enqueue(self.db, ['period root'])
            self.db.execute("UPDATE setting SET value=? WHERE key='weight_window'", (window,))
        with patch.object(r, 'fetch', return_value=(payload, 'test-route')) as fetch:
            self.assertEqual(r.step(self.db, self.queue, r.fetch), 'saved')
        fetch.assert_called_once_with('period root', window)
        self.assertEqual(self.db.execute('SELECT provider FROM related_response').fetchone()[0], 'test-route')
        self.assertEqual(tuple(self.db.execute('SELECT geo,window FROM related_response').fetchone()), ('US', window))
        self.assertEqual(self.db.execute("SELECT count(*) FROM query WHERE parent='period root'").fetchone()[0], 2)
