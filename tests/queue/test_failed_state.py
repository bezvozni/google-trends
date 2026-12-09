"""Issue #71: a task that keeps failing by its own fault ends as 'failed'.

Suggestions (discovery) and related queries (related_job) used to retry forever,
so the analyst never saw the open tier exhausted and tier 2 never opened.
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from trends.collector import graph_queue
from trends.collector import queue_worker as q
from trends.collector import related_queue
from trends.collector import weights
from analyst import tiers
from trends.db.query_store import FAILED_AFTER
from tests.analyst.test_open_tier import database


def broken(term):
    raise ValueError('unexpected suggestions response')


class DiscoveryFailedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(tmp.cleanup)
        self.db = q.connect(Path(tmp.name) / 'test.sqlite')
        self.addCleanup(self.db.close)
        with self.db:
            q.enqueue(self.db, ['vpn'])

    def discovery(self):
        return tuple(self.db.execute("SELECT state, attempts FROM discovery WHERE term='vpn'").fetchone())

    def test_last_charged_attempt_ends_the_task(self):
        with self.db:
            self.db.execute("UPDATE discovery SET attempts=? WHERE term='vpn'", (FAILED_AFTER - 2,))
        self.assertEqual(graph_queue.step(self.db, q, broken), 'error')
        self.assertEqual(self.discovery(), ('pending', FAILED_AFTER - 1))
        with self.db:
            self.db.execute("UPDATE discovery SET ready_at=0 WHERE term='vpn'")
        self.assertEqual(graph_queue.step(self.db, q, broken), 'error')
        self.assertEqual(self.discovery(), ('failed', FAILED_AFTER))
        with self.db:
            self.db.execute("UPDATE discovery SET ready_at=0 WHERE term='vpn'")
        self.assertEqual(graph_queue.step(self.db, q, lambda term: self.fail('asked again')), 'idle')

    def test_network_failures_never_end_the_task(self):
        with self.db:
            self.db.execute("UPDATE discovery SET attempts=? WHERE term='vpn'", (FAILED_AFTER - 1,))

        def offline(term):
            raise ConnectionError('simulated outage')

        self.assertEqual(graph_queue.step(self.db, q, offline), 'deferred')
        self.assertEqual(self.discovery(), ('pending', FAILED_AFTER - 1))


class RelatedFailedTests(unittest.TestCase):
    def setUp(self):
        self.db = q.connect(Path(':memory:'))
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            q.enqueue(self.db, ['vpn', 'one'])
            self.db.execute('INSERT INTO related_job(term) SELECT term FROM query')
            # vpn's related queries are already saved: 'one' is the parent that fails.
            self.db.execute("INSERT INTO related_response(parent,geo,window) "
                            "SELECT 'vpn','US',value FROM setting WHERE key='weight_window'")
            self.db.execute("UPDATE related_job SET attempts=? WHERE term='one'", (FAILED_AFTER - 1,))

    def test_last_charged_attempt_ends_the_job_and_it_is_not_planned_again(self):
        frame = pd.DataFrame({'vpn': [50] * 5, 'one': [25] * 5})

        def events(*args, **kwargs):
            yield 'timeline', None, frame
            raise ValueError('unexpected related queries response')

        with patch('trends.google.trends_api.comparison_events', side_effect=events):
            self.assertEqual(weights.step(self.db, q, session=SimpleNamespace(route='test')), 'saved')
        row = self.db.execute("SELECT state, attempts FROM related_job WHERE term='one'").fetchone()
        self.assertEqual(tuple(row), ('failed', FAILED_AFTER))
        with self.db:
            self.db.execute("UPDATE related_job SET ready=0")
        self.assertEqual([r['term'] for r in related_queue.batch_jobs(self.db)], [])


class TierOpensPastFailedTasks(unittest.TestCase):
    def test_failed_discovery_does_not_hold_the_tier(self):
        db = database({'main node'})
        self.assertEqual(tiers.advance(db), 1)
        db.execute("UPDATE discovery SET state='failed' WHERE term='main node'")
        self.assertEqual(tiers.advance(db), 2)

    def test_failed_related_job_does_not_hold_the_tier(self):
        db = database(set())
        db.execute("UPDATE related_job SET state='failed' WHERE term='main node'")
        self.assertEqual(tiers.advance(db), 2)


if __name__ == '__main__':
    unittest.main()
