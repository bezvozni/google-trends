from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import pandas as pd
from trends.db import branch_policy as policy
from trends.collector import graph_queue
from trends.collector import queue_worker as queue
from trends.collector import weights


class BranchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.path = Path(self.tmp.name)/'queue.sqlite'
        self.db = queue.connect(self.path)
        with self.db:
            # The reference weight is the first root of a new database (#70); these tests compare on 'vpn'.
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            queue.enqueue(self.db, ['root a', 'root b'])
            queue.enqueue(self.db, ['cut'], 'root a', 1)
            queue.enqueue(self.db, ['private', 'shared'], 'cut', 2)
            queue.enqueue(self.db, ['shared'], 'root b', 1)
            queue.enqueue(self.db, ['loop'], 'private', 3)
            queue.enqueue(self.db, ['private'], 'loop', 4)
            # Deeper nodes are compared only in the analyst's open tier (#70, ADR-0013).
            self.db.execute('CREATE TABLE decision(term TEXT, root TEXT, tier TEXT)')
            self.db.execute("INSERT INTO decision SELECT term, 'root a', 'main' FROM query")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_cut_preserves_other_parent_and_handles_cycle(self):
        self.assertEqual(len(policy.reachable(self.db)), 6)
        policy.set_blocked(self.db, 'cut', True)
        self.assertEqual(policy.reachable(self.db), {'root a','root b','cut','shared'})
        self.assertEqual(policy.node(self.db, 'cut')['descendants'], 3)
        self.assertEqual(policy.node(self.db, 'cut')['reachable_descendants'], 1)
        policy.set_blocked(self.db, 'cut', False)
        self.assertEqual(len(policy.reachable(self.db)), 6)

    def test_preview_is_exact_and_read_only(self):
        before = self.db.total_changes
        self.assertEqual(policy.node(self.db, 'cut')['cut_pauses'], 2)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.db.execute('SELECT count(*) FROM branch_policy').fetchone()[0], 0)

    def compare(self, during=None):
        """One weights turn; returns the terms Google was asked to compare."""
        asked = []
        def events(http, terms, window, geo, pending, timeline=True):
            asked.append(list(terms))
            if during:
                during()
            if timeline:
                yield 'timeline', None, pd.DataFrame({term: [50]*5 for term in terms})
        with patch('trends.google.trends_api.comparison_events', events):
            self.assertEqual(weights.step(self.db, queue, session=SimpleNamespace(route='test')), 'saved')
        return asked[0]

    def measure(self, terms):
        with self.db:
            self.db.executemany("INSERT INTO weight VALUES(?,1,1,1,'vpn',0,'measured')", [(t,) for t in terms])

    def test_comparison_skips_unreachable_but_collects_shared(self):
        policy.set_blocked(self.db, 'cut', True)
        self.measure(['root a', 'root b', 'cut'])
        # A first try is compared on the anchor closest to its parent's weight (#70).
        self.assertEqual(self.compare(), ['cut', 'shared'])
        self.assertIsNone(self.db.execute("SELECT 1 FROM weight WHERE term='private'").fetchone())
        self.assertEqual(self.db.execute("SELECT state FROM query WHERE term='private'").fetchone()[0], 'pending')

    def test_discovery_skips_cut_and_orphans_then_resumes(self):
        policy.set_blocked(self.db, 'cut', True)
        with self.db:
            self.db.execute("UPDATE discovery SET state='done' WHERE term IN ('root a','root b','shared')")
        fetches = []
        def fetch(term):
            fetches.append(term)
            return []
        self.assertEqual(graph_queue.step(self.db, queue, fetch), 'idle')
        policy.set_blocked(self.db, 'cut', False)
        self.assertEqual(graph_queue.step(self.db, queue, fetch), 'saved')
        self.assertEqual(fetches, ['cut'])

    def test_restore_keeps_done_failed_attempts_and_results(self):
        with self.db:
            self.db.execute("UPDATE query SET state='failed',attempts=5,ready_at=123 WHERE term='private'")
            self.db.execute("UPDATE discovery SET state='done',attempts=1 WHERE term='shared'")
            self.db.execute("INSERT INTO batch VALUES(1,'shared','test',123,'US','today 12-m',1,NULL)")
            self.db.execute("INSERT INTO series VALUES(1,'2026-01-01',30,0)")
        before = {table:list(map(tuple,self.db.execute('SELECT * FROM '+table))) for table in ['query','edge','discovery','batch','series']}
        policy.set_blocked(self.db, 'cut', True)
        policy.set_blocked(self.db, 'cut', False)
        with self.db: queue.enqueue(self.db, ['shared'],'loop',10)
        for table in ['query','discovery','batch','series']:
            self.assertEqual(list(map(tuple,self.db.execute('SELECT * FROM '+table))),before[table])
        self.assertEqual(len(list(self.db.execute('SELECT * FROM edge'))),len(before['edge'])+1)

    def test_root_with_incoming_cycle_stays_a_root(self):
        with self.db:
            queue.enqueue(self.db, ['root a'], 'loop', 9)
        policy.set_blocked(self.db, 'root a', True)
        self.assertIn('root a', policy.reachable(self.db))
        self.assertNotIn('cut', policy.reachable(self.db))
        self.assertIn('shared', policy.reachable(self.db))

    def test_inflight_result_survives_cut(self):
        self.measure(['root a', 'root b', 'cut', 'shared', 'loop'])
        def cut():
            other = policy.open_db(self.path)
            policy.set_blocked(other, 'cut', True)
            other.close()
        self.assertEqual(self.compare(cut), ['cut', 'private'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM series s JOIN batch b ON b.id=s.batch_id "
                                         "WHERE b.term='private'").fetchone()[0], 5)
        self.assertNotIn('private',policy.reachable(self.db))

    def test_search_literal_and_runtime_gate(self):
        with self.db: queue.enqueue(self.db, ['quote % _ <tag>', 'проверка'])
        self.assertEqual(policy.search(self.db,'%')['total'],1)
        self.assertFalse(policy.runtime(self.db)['ready'])
        policy.heartbeat(self.db)
        self.assertTrue(policy.runtime(self.db)['ready'])
        self.assertEqual(policy.search(self.db, mode='roots')['total'],4)
        self.assertEqual(policy.search(self.db, 'ПРОВЕРКА')['total'],1)
        with self.assertRaises(ValueError): policy.set_blocked(self.db,'cut',1)
        with self.assertRaises(KeyError): policy.set_blocked(self.db,'missing',True)

    def test_online_wal_backup_and_additive_migration(self):
        with self.db:
            self.db.execute('DROP TABLE branch_policy')
            self.db.execute('DROP TABLE branch_root')
            self.db.execute("DELETE FROM setting WHERE key='branch_policy_version'")
        tables=['query','edge','discovery','batch','series','route_pause','setting']
        before={t:list(map(tuple,self.db.execute('SELECT * FROM '+t))) for t in tables}
        backup=policy.prepare(self.path)
        self.assertTrue(backup.is_file())
        with closing(sqlite3.connect(backup)) as saved:
            self.assertEqual(saved.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            for t in tables:self.assertEqual(list(saved.execute('SELECT * FROM '+t)),before[t])
        for t in tables[:-1]:self.assertEqual(list(map(tuple,self.db.execute('SELECT * FROM '+t))),before[t])
        self.assertIsNone(policy.prepare(self.path))
        policy.initialize(self.db)
        self.assertEqual(len(policy.reachable(self.db)),6)


if __name__ == '__main__': unittest.main()
