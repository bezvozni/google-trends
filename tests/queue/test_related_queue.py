import unittest

from trends.collector import related_queue as r


class RelatedTests(unittest.TestCase):
    def test_types_and_breakout(self):
        p = {
            'default': {
                'rankedList': [
                    {'rankedKeyword': [{'query': 'vpn free', 'value': 100, 'formattedValue': '100'}]},
                    {'rankedKeyword': [{'query': 'vpn new', 'value': 6000, 'formattedValue': 'Breakout'}]},
                ]
            }
        }
        rows = r.parse(p)
        self.assertEqual(rows[0]['kind'], 'trends_top')
        self.assertEqual(rows[1]['kind'], 'trends_rising')
        self.assertEqual(rows[1]['formatted'], 'Breakout')

    def test_empty_valid(self):
        self.assertEqual(r.parse({'default': {'rankedList': [{}, {}]}}), [])

    def test_bad_response_not_empty(self):
        with self.assertRaises(ValueError):
            r.parse({})


class RelatedQueueTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        from trends.collector import queue_worker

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
            self.db.executemany(
                "INSERT INTO weight VALUES (?, ?, 1, 1, NULL, 0, 'measured')", [('weighted', 1), ('blocked', 2)]
            )
            self.db.execute("INSERT INTO branch_policy VALUES ('blocked',1,0)")
            # Deep nodes are expanded only in an open analyst tier (#48).
            self.db.execute('CREATE TABLE decision(term TEXT, root TEXT, tier TEXT)')
            self.db.executemany(
                "INSERT INTO decision VALUES(?, 'root', 'main')", [('deep',), ('weighted',), ('blocked',)]
            )
        self.assertEqual(r.batch_jobs(self.db, limit=1).fetchone()['term'], 'weighted')
        with self.db:
            self.db.execute(
                "INSERT INTO related_response(parent,geo,window) "
                "SELECT 'weighted','US',value FROM setting WHERE key='weight_window'"
            )
        self.assertEqual(r.batch_jobs(self.db, limit=1).fetchone()['term'], 'shallow')

    def test_top_and_rising_enqueue_unique_new_terms(self):
        with self.db:
            self.queue.enqueue(self.db, ['root', 'existing'])
            self.db.execute("INSERT INTO related_job(term) VALUES ('root')")
        payload = {
            'default': {
                'rankedList': [
                    {'rankedKeyword': [{'query': 'existing'}, {'query': 'shared'}]},
                    {'rankedKeyword': [{'query': 'shared'}, {'query': 'rising only'}]},
                ]
            }
        }
        found, added = r.save(self.db, self.queue, 'root', 0, 'test', payload)
        self.assertEqual((found, added), (4, ['shared', 'rising only']))
        self.assertEqual(self.db.execute("SELECT count(*) FROM related_edge WHERE child='shared'").fetchone()[0], 2)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM query WHERE state='pending' AND parent='root'").fetchone()[0], 2
        )
