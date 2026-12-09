"""Issue #34: the panel marks branches a worker runs a task on right now."""

import json
import time
import unittest

from tests.branches import test_branch_ui
from trends.db import claims


class WorkingMarkTests(unittest.TestCase):
    # The panel server fixture of test_branch_ui, without its tests.
    setUp = test_branch_ui.APITests.setUp
    tearDown = test_branch_ui.APITests.tearDown
    request = test_branch_ui.APITests.request

    def get(self, path):
        status, body, _headers = self.request(path)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_claimed_node_is_marked_everywhere_and_others_are_not(self):
        self.assertEqual(claims.take(self.db, 'related', ['child'], 'w1'), ['child'])
        node = self.get('/api/node?term=child')
        self.assertEqual(node['working'], [{'kind': 'related', 'owner': 'w1'}])
        self.assertEqual(self.get('/api/node?term=root')['working'], [])
        found = self.get('/api/nodes?mode=working')
        self.assertEqual([item['term'] for item in found['items']], ['child'])
        tree = {n['term']: n['working'] for n in self.get('/api/tree?parent=root')['nodes']}
        self.assertEqual(tree, {'child': [{'kind': 'related', 'owner': 'w1'}]})

    def test_mark_goes_away_when_the_task_is_saved(self):
        claims.take(self.db, 'discovery', ['child'], 'w0')
        claims.release(self.db, 'w0', 'discovery', ['child'])
        self.assertEqual(self.get('/api/node?term=child')['working'], [])
        self.assertEqual(self.get('/api/nodes?mode=working')['total'], 0)

    def test_dead_worker_claim_stops_counting_after_its_lease(self):
        with self.db:
            self.db.execute("INSERT INTO claim VALUES('weight','child','w2',?)", (time.time() - 1,))
        self.assertEqual(self.get('/api/node?term=child')['working'], [])

    def test_several_workers_are_named(self):
        claims.take(self.db, 'weight', ['child'], 'w0')
        claims.take(self.db, 'discovery', ['child'], 'w1')
        self.assertEqual(
            claims.working(self.db)['child'], [{'kind': 'discovery', 'owner': 'w1'}, {'kind': 'weight', 'owner': 'w0'}]
        )


if __name__ == '__main__':
    unittest.main()
