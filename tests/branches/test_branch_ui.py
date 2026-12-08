import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from trends.collector import queue_worker as queue
from trends.db import branch_policy as policy
from trends.panel import branch_ui


class APITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.path = Path(self.tmp.name) / 'queue.sqlite'
        self.db = queue.connect(self.path)
        with self.db:
            queue.enqueue(self.db, ['root'])
            queue.enqueue(self.db, ['child'], 'root', 1)
        self.server = branch_ui.Server(('127.0.0.1', 0), self.path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.db.close()
        self.tmp.cleanup()

    def request(self, path, method='GET', body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def post(self, value, origin=None):
        return self.request(
            '/api/policy',
            'POST',
            json.dumps(value),
            {'Content-Type': 'application/json', 'Origin': origin or self.server.origin},
        )

    def test_browse_assets_search_node_stats(self):
        for path in ['/', '/branch_ui.js', '/api/stats', '/api/nodes?q=root', '/api/node?term=root']:
            status, body, headers = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertNotIn('Access-Control-Allow-Origin', headers)
        status, body, _ = self.request('/api/node?term=missing')
        self.assertEqual(status, 404)
        self.assertEqual(self.request('/api/nodes?offset=-1')[0], 400)
        self.assertEqual(self.request('/../queue_worker.py')[0], 404)

    def test_policy_edit_during_confirmed_maintenance_pause(self):
        import json

        with self.db:
            self.db.execute("INSERT OR REPLACE INTO setting VALUES('maintenance_pause','1')")
        self.assertEqual(self.post(dict(term='root', blocked=True))[0], 409)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO setting VALUES('branch_policy_runtime',?)",
                (json.dumps(dict(version=policy.VERSION, seen=0, pid=123)),),
            )
        self.assertEqual(self.post(dict(term='root', blocked=True))[0], 200)
        self.assertTrue(policy.runtime(self.db)['paused'])

    def test_policy_requires_worker_then_restores_without_requeue(self):
        self.assertEqual(self.post(dict(term='root', blocked=True))[0], 409)
        policy.heartbeat(self.db)
        self.assertEqual(self.post(dict(term='root', blocked=True))[0], 200)
        self.assertEqual(policy.reachable(self.db), {'root'})
        self.assertEqual(self.post(dict(term='root', blocked=False))[0], 200)
        self.assertEqual(policy.reachable(self.db), {'root', 'child'})

    def test_reject_cross_origin_host_and_nonboolean(self):
        policy.heartbeat(self.db)
        value = dict(term='root', blocked=True)
        self.assertEqual(self.post(value, 'https://example.com')[0], 403)
        self.assertEqual(self.request('/api/stats', headers={'Host': 'evil.example'})[0], 403)
        self.assertEqual(
            self.request(
                '/api/policy', 'POST', json.dumps(value), {'Content-Type': 'text/plain', 'Origin': self.server.origin}
            )[0],
            403,
        )
        self.assertEqual(self.post(dict(term='root', blocked='false'))[0], 400)
        self.assertEqual(self.post(dict(term='missing', blocked=True))[0], 404)
        self.assertEqual(policy.reachable(self.db), {'root', 'child'})


if __name__ == '__main__':
    unittest.main()
