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


    def test_hub_capacity_does_not_apply_google_cooldown(self):
        import io
        from unittest.mock import patch
        from urllib.error import HTTPError
        from types import SimpleNamespace

        with self.db:
            self.queue.enqueue(self.db, ['root'])
        route = dict(id='test-route', exit_ip='192.0.2.5', healthy=True, available=True)
        alias = {**route, 'id': 'same-ip'}
        spare = {**route, 'id': 'second-route', 'exit_ip': '192.0.2.6'}
        hub_busy = HTTPError('http://127.0.0.1/v1/lease-requests', 429, 'busy',
                             {'Retry-After': '7'}, io.BytesIO(b'{"error":"domain_ip_busy"}'))
        google_limit = RuntimeError('upstream 429')
        google_limit.response = SimpleNamespace(status_code=429)
        with patch.object(r.VPNHubClient, 'status', return_value={'providers':[route, alias, spare]}), \
             patch.object(r, 'fetch', side_effect=[hub_busy, google_limit]), \
             patch.object(r.time, 'time', return_value=1000):
            self.assertEqual(r.step(self.db,self.queue),'error')
            job = self.db.execute("SELECT state,attempts,ready FROM related_job WHERE term='root'").fetchone()
            self.assertEqual(tuple(job), ('pending', 0, 1007))
            self.assertEqual(self.db.execute('SELECT count(*) FROM route_pause').fetchone()[0],0)
            with patch.object(r.time, 'time', return_value=1008):
                self.assertEqual(self.queue.choose_route(self.db, [route, alias, spare]), spare)
                self.assertEqual(self.queue.choose_route(self.db, [route, alias]), route)
            with self.db:
                self.db.execute("UPDATE related_job SET ready=0 WHERE term='root'")
            self.assertEqual(r.step(self.db,self.queue),'error')
            self.assertEqual(dict(self.db.execute('SELECT key,until FROM route_pause')),
                             {'second-route':2800, '192.0.2.6':2800})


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
        route = dict(id='test-route', exit_ip='192.0.2.5', healthy=True, available=True)
        with patch.object(r.VPNHubClient, 'status', return_value={'providers': [route]}), \
             patch.object(r, 'fetch', return_value=payload) as fetch:
            self.assertEqual(r.step(self.db, self.queue), 'saved')
        fetch.assert_called_once_with('period root', 'test-route', window)
        self.assertEqual(tuple(self.db.execute('SELECT geo,window FROM related_response').fetchone()), ('US', window))
        self.assertEqual(self.db.execute("SELECT count(*) FROM query WHERE parent='period root'").fetchone()[0], 2)
