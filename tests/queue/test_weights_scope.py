"""Weights only for the analyst's open tier; the reference is the database's own root (issue #70)."""

import unittest
from pathlib import Path

from trends.collector import queue_worker as q
from trends.collector import weights


class WeightScopeTests(unittest.TestCase):
    def setUp(self):
        self.db = q.connect(Path(':memory:'))
        self.addCleanup(self.db.close)

    def reference(self):
        return [tuple(r) for r in self.db.execute("SELECT term, value FROM weight WHERE status='reference'")]

    def test_a_new_database_takes_its_first_root_as_reference(self):
        self.assertEqual(self.reference(), [])
        with self.db:
            q.enqueue(self.db, ['ai video', 'ai ugc'])
        self.assertEqual(self.reference(), [('ai video', 1.0)])
        self.assertIsNone(self.db.execute("SELECT 1 FROM weight WHERE term='vpn'").fetchone())

    def test_an_existing_reference_is_kept(self):
        with self.db:
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            q.enqueue(self.db, ['ai video'])
        self.assertEqual(self.reference(), [('vpn', 1.0)])

    def jobs(self):
        return {row['term'] for row in weights.next_jobs(self.db, limit=64)}

    def test_only_nodes_of_the_open_tier_are_measured(self):
        with self.db:
            q.enqueue(self.db, ['ai video'])
            q.enqueue(self.db, ['ai video editor'], 'ai video', 1)
            q.enqueue(self.db, ['hire ai video editor', 'ai video meme'], 'ai video editor', 2)
        # The analyst never ran: depth 0-1 only, as for expansion (ADR-0013).
        self.assertEqual(self.jobs(), {'ai video editor'})
        with self.db:
            self.db.execute('CREATE TABLE decision(term TEXT, root TEXT, tier TEXT)')
            self.db.execute('CREATE TABLE analyst_state(key TEXT PRIMARY KEY, value TEXT, updated REAL)')
            self.db.executemany(
                "INSERT INTO decision VALUES(?, 'ai video', ?)",
                [('hire ai video editor', 'main'), ('ai video meme', 'lower')],
            )
        self.assertEqual(self.jobs(), {'ai video editor', 'hire ai video editor'})
        with self.db:
            self.db.execute("INSERT INTO analyst_state VALUES('open_tier', '2', 0)")
        self.assertEqual(self.jobs(), {'ai video editor', 'hire ai video editor', 'ai video meme'})

    def test_first_try_is_compared_near_its_parents_weight(self):
        with self.db:
            q.enqueue(self.db, ['ai video'])
            q.enqueue(self.db, ['ai video editor'], 'ai video', 1)
            q.enqueue(self.db, ['hire ai video editor'], 'ai video editor', 2)
            self.db.executemany(
                "INSERT INTO weight VALUES(?,?,?,?,'ai video',0,'measured')",
                [('ai video editor', 0.01, 0.009, 0.011), ('big', 5, 4.5, 5.5)],
            )
            self.db.execute('CREATE TABLE decision(term TEXT, root TEXT, tier TEXT)')
            self.db.execute("INSERT INTO decision VALUES('hire ai video editor', 'ai video', 'main')")
        self.assertEqual(weights.parent_target(self.db, 'hire ai video editor'), 0.01)
        self.assertIsNone(weights.parent_target(self.db, 'ai video'))
        rows, anchor = weights.plan_batch(self.db)
        self.assertEqual(([r['term'] for r in rows], anchor['term']), (['hire ai video editor'], 'ai video editor'))


if __name__ == '__main__':
    unittest.main()
