"""Issue #48 / ADR-0013: the collector expands only nodes of an open analyst tier."""
import json
import tempfile
import unittest
from pathlib import Path

import graph_queue
import queue_worker
import related_queue
import tiers

VERDICT = 'CREATE TABLE verdict(term TEXT, root TEXT, overlap REAL, embed REAL, judge_label TEXT, judge_p REAL, tier TEXT, reason TEXT, judge TEXT, judged_at REAL)'
STATE = 'CREATE TABLE analyst_state(key TEXT PRIMARY KEY, value TEXT, updated REAL)'


class TierGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=queue_worker.ROOT)
        self.addCleanup(tmp.cleanup)
        self.db = queue_worker.connect(Path(tmp.name) / 'trends.sqlite')
        self.addCleanup(self.db.close)
        with self.db:
            queue_worker.enqueue(self.db, ['root'])
            queue_worker.enqueue(self.db, ['first'], 'root', 1)
            queue_worker.enqueue(self.db, ['on topic', 'off topic', 'grey', 'unjudged'], 'first', 2)
            self.db.execute('INSERT OR IGNORE INTO related_job(term) SELECT term FROM query')
            self.db.execute('INSERT OR IGNORE INTO discovery(term) SELECT term FROM query')

    def judge(self, open_tier=None):
        with self.db:
            self.db.execute(VERDICT)
            self.db.executemany("INSERT INTO verdict(term,root,tier,reason,judged_at) VALUES(?, 'root', ?, 'test', 0)",
                                [('on topic', 'main'), ('off topic', 'lower'), ('grey', 'grey')])
            if open_tier is not None:
                self.db.execute(STATE)
                self.db.execute("INSERT INTO analyst_state VALUES('open_tier', ?, 0)", (json.dumps(open_tier),))

    def allowed(self):
        return {t for (t,) in self.db.execute('SELECT term FROM query') if tiers.allowed(self.db, t)}

    def related_terms(self):
        return {row['term'] for row in related_queue.batch_jobs(self.db, limit=100)}

    def discovery_terms(self):
        terms = set()
        while True:
            row = graph_queue.pick(self.db, 5, 'w0')
            if row is None:
                return terms
            terms.add(row['term'])
            with self.db:
                self.db.execute("UPDATE discovery SET state='done' WHERE term=?", (row['term'],))

    def test_without_analyst_only_depth_0_1_expand(self):
        self.assertEqual(self.allowed(), {'root', 'first'})
        self.assertEqual(self.related_terms(), {'root', 'first'})
        self.assertEqual(self.discovery_terms(), {'root', 'first'})
        self.assertEqual(tiers.open_tier(self.db), 1)

    def test_main_tier_is_open_by_default(self):
        self.judge()
        self.assertEqual(self.allowed(), {'root', 'first', 'on topic'})
        self.assertEqual(self.related_terms(), {'root', 'first', 'on topic'})
        self.assertEqual(related_queue.batch_jobs(self.db, limit=1).fetchone()['term'] in {'root', 'first', 'on topic'}, True)
        self.assertEqual(self.discovery_terms(), {'root', 'first', 'on topic'})

    def test_open_lower_tier_adds_lower_but_never_grey_or_unjudged(self):
        self.judge(open_tier=2)
        self.assertEqual(self.allowed(), {'root', 'first', 'on topic', 'off topic'})
        self.assertEqual(self.discovery_terms(), {'root', 'first', 'on topic', 'off topic'})

    def test_bad_open_tier_falls_back_to_main(self):
        self.judge(open_tier='x')
        self.assertEqual(tiers.open_tier(self.db), 1)

    def test_decision_wins_over_verdict_once_the_analyst_writes_it(self):
        # #80, ADR-0021: the tier comes from decision; verdict only on a database not migrated yet.
        self.judge()
        with self.db:
            self.db.execute('CREATE TABLE decision(term TEXT, root TEXT, tier TEXT, rule TEXT, decided_at REAL)')
            self.db.executemany("INSERT INTO decision VALUES(?, 'root', ?, 'test', 0)",
                                [('on topic', 'lower'), ('grey', 'main')])
        self.assertEqual(self.allowed(), {'root', 'first', 'grey'})
        self.assertEqual(self.discovery_terms(), {'root', 'first', 'grey'})

    def test_enqueue_still_stores_every_node(self):
        self.judge()
        with self.db:
            queue_worker.enqueue(self.db, ['child of off topic'], 'off topic', 3)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='child of off topic'").fetchone())
        self.assertNotIn('child of off topic', self.allowed())


if __name__ == '__main__':
    unittest.main()
