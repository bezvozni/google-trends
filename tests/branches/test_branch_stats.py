"""Issue #17: /api/stats reuses the reachable set until the graph changes."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trends.db import branch_policy as policy
from trends.collector import queue_worker as queue


class CachedReachableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.path = Path(self.tmp.name)/'queue.sqlite'
        self.db = queue.connect(self.path)
        with self.db:
            queue.enqueue(self.db, ['root'])
            queue.enqueue(self.db, ['cut'], 'root', 1)
            queue.enqueue(self.db, ['leaf'], 'cut', 2)
        self.calls = 0
        original = policy._compute_reachable

        def counted(db):
            self.calls += 1
            return original(db)
        patcher = patch.object(policy, '_compute_reachable', counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def fresh(self):
        return set(r[0] for r in self.db.execute(policy.REACHABLE + 'SELECT term FROM reachable'))

    def stable(self, value):
        without = {k: v for k, v in value.items() if k not in ('updated', 'runtime')}
        return without

    def test_repeated_stats_do_not_recompute_graph(self):
        first = policy.stats(self.db)
        self.assertEqual(self.calls, 1)
        for _ in range(3):
            self.assertEqual(self.stable(policy.stats(self.db)), self.stable(first))
        self.assertEqual(self.calls, 1)
        self.assertEqual(first['reachable'], 3)
        self.assertEqual(first['paused'], 0)

    def test_every_graph_change_invalidates(self):
        policy.stats(self.db)
        changes = [
            lambda: policy.set_blocked(self.db, 'cut', True),        # policy insert
            lambda: policy.set_blocked(self.db, 'cut', False),       # policy update
            lambda: queue.enqueue(self.db, ['new'], 'leaf', 3),      # edge insert
            lambda: self.db.execute("DELETE FROM edge WHERE child='leaf'"),
            lambda: self.db.execute("DELETE FROM branch_root WHERE term='root'"),
            lambda: self.db.execute("INSERT INTO branch_root VALUES('cut')"),
            lambda: self.db.execute("DELETE FROM branch_policy"),
        ]
        for number, change in enumerate(changes, 2):
            with self.db:
                change()
            value = policy.stats(self.db)
            self.assertEqual(self.calls, number)
            self.assertEqual(value['reachable'], len(self.fresh()))
            self.assertEqual(set(policy.reachable(self.db)), self.fresh())
            self.assertEqual(self.calls, number)

    def test_unrelated_writes_keep_cache(self):
        policy.stats(self.db)
        with self.db:
            self.db.execute("UPDATE query SET state='done' WHERE term='root'")
            self.db.execute("INSERT INTO batch(term,fetched) VALUES('root',1)")
        self.assertEqual(policy.stats(self.db)['queries'].get('done'), 1)
        self.assertEqual(self.calls, 1)

    def uncommitted_block(self, term):
        self.db.execute('BEGIN')
        self.db.execute('INSERT INTO branch_policy VALUES(?,1,0)', (term,))
        value = set(policy.reachable(self.db))
        self.db.rollback()
        return value

    def test_rolled_back_graph_change_is_not_cached(self):
        original = set(policy.reachable(self.db))
        self.assertEqual(self.uncommitted_block('cut'), {'root', 'cut'})
        self.assertEqual(self.calls, 2)
        # The committed set is still cached: the transaction did not replace it.
        self.assertEqual(set(policy.reachable(self.db)), original)
        self.assertEqual(self.calls, 2)
        # Next commit reuses the rolled-back version number and counts, other content.
        self.uncommitted_block('cut')
        with self.db:
            self.db.execute("INSERT INTO branch_policy VALUES('root',1,0)")
        self.assertEqual(self.fresh(), {'root'})
        self.assertEqual(set(policy.reachable(self.db)), {'root'})

    def test_read_transaction_on_fresh_connection_is_cached(self):
        # Issue #20: every panel GET opens a connection and runs inside BEGIN.
        for number in range(3):
            db = policy.open_db(self.path)
            try:
                with db:
                    db.execute('BEGIN')
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(set(policy.reachable(db)), {'root', 'cut', 'leaf'})
            finally:
                db.close()
            self.assertEqual(self.calls, 1)
        self.assertEqual(set(policy.reachable(self.db)), {'root', 'cut', 'leaf'})
        self.assertEqual(self.calls, 1)

    def test_same_change_count_after_restore_still_detected(self):
        policy.reachable(self.db)
        # A restored file with an equal counter but other content: counts differ.
        with self.db:
            self.db.execute("DELETE FROM edge WHERE child='leaf'")
            self.db.execute("UPDATE setting SET value=CAST(value AS INTEGER)-1 WHERE key='branch_graph_version'")
        self.assertEqual(set(policy.reachable(self.db)), {'root', 'cut'})

    def test_database_without_counter_is_computed_every_time(self):
        with self.db:
            for name, in self.db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'branch_graph_%'").fetchall():
                self.db.execute(f'DROP TRIGGER {name}')
            self.db.execute("DELETE FROM setting WHERE key LIKE 'branch_graph_%'")
        policy.reachable(self.db)
        policy.reachable(self.db)
        self.assertEqual(self.calls, 2)
        self.assertEqual(set(policy.reachable(self.db)), {'root', 'cut', 'leaf'})

    def test_prepare_installs_counter_and_index_on_existing_database(self):
        with self.db:
            for name, in self.db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'branch_graph_%' OR name='batch_term'").fetchall():
                kind = 'INDEX' if name == 'batch_term' else 'TRIGGER'
                self.db.execute(f'DROP {kind} {name}')
            self.db.execute("DELETE FROM setting WHERE key LIKE 'branch_graph_%'")
        self.assertIsNone(policy.prepare(self.path))  # no backup for an existing policy table
        names = {r[0] for r in self.db.execute('SELECT name FROM sqlite_master')}
        self.assertIn('batch_term', names)
        self.assertEqual(len({n for n in names if n.startswith('branch_graph_')}), 9)
        plan = ' '.join(str(tuple(r)) for r in self.db.execute(
            'EXPLAIN QUERY PLAN SELECT count(*) FROM batch WHERE term=?', ('root',)))
        self.assertIn('batch_term', plan)

    def test_two_databases_do_not_share_cache(self):
        other_path = Path(self.tmp.name)/'other.sqlite'
        other = queue.connect(other_path)
        try:
            with other:
                queue.enqueue(other, ['solo'])
            self.assertEqual(set(policy.reachable(self.db)), {'root', 'cut', 'leaf'})
            self.assertEqual(set(policy.reachable(other)), {'solo'})
            self.assertEqual(set(policy.reachable(self.db)), {'root', 'cut', 'leaf'})
        finally:
            other.close()


if __name__ == '__main__':
    unittest.main()
