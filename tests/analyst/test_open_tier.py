"""Issue #48: the analyst opens the next tier when the open ones are exhausted."""
import json
import sqlite3
import unittest

import branch_policy
from analyst import cascade, tiers
from analyst.graph import Graph
from analyst.judge import JevJudge
from analyst.schema import migrate
from tests.analyst.test_cascade import KEY, FakeEmbedder, FakeJev, Flaky
from tests.analyst import test_cascade


def database(pending):
    """root(0) - first(1) - main node, lower node (2); `pending` = terms with pending discovery."""
    db = sqlite3.connect(':memory:', isolation_level=None)
    db.execute('CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER)')
    db.executemany('INSERT INTO query VALUES(?,?,?)', [('root', None, 0), ('first', 'root', 1),
                                                        ('main node', 'first', 2), ('lower node', 'first', 2)])
    db.execute("CREATE TABLE discovery(term TEXT PRIMARY KEY, state TEXT)")
    db.execute("CREATE TABLE related_job(term TEXT PRIMARY KEY, state TEXT)")
    for term in ('root', 'first', 'main node', 'lower node'):
        state = 'pending' if term in pending else 'done'
        db.execute('INSERT INTO discovery VALUES(?,?)', (term, state))
        db.execute("INSERT INTO related_job VALUES(?, 'done')", (term,))
    migrate(db)
    judged(db, 'main node', 'root', 'main')
    judged(db, 'lower node', 'root', 'lower')
    return db


def judged(db, term, root, tier):
    """A node's tier, as the analyst leaves it: in verdict and in decision (#80), which tiers read."""
    db.execute("INSERT INTO verdict(term,root,tier,reason,judged_at) VALUES(?,?,?,'t',0)", (term, root, tier))
    db.execute("INSERT INTO decision VALUES(?,?,?,'t',0)", (term, root, tier))


def add_node(db, term, parent, depth, state='pending', tier=None):
    db.execute('INSERT INTO query VALUES(?,?,?)', (term, parent, depth))
    db.execute('INSERT INTO discovery VALUES(?,?)', (term, state))
    db.execute("INSERT INTO related_job VALUES(?, 'done')", (term,))
    if tier:
        judged(db, term, 'root', tier)


def with_branches(db):
    """The collector's reachability tables over the same tree."""
    db.execute('CREATE TABLE edge(parent TEXT, child TEXT)')
    db.execute('CREATE TABLE branch_root(term TEXT PRIMARY KEY)')
    db.execute('CREATE TABLE branch_policy(term TEXT PRIMARY KEY, blocked INTEGER, updated REAL)')
    db.execute("INSERT INTO branch_root VALUES('root')")
    db.execute('INSERT INTO edge SELECT parent, term FROM query WHERE parent IS NOT NULL')
    return db


class OpenTierTest(unittest.TestCase):
    def test_starts_at_main(self):
        self.assertEqual(tiers.current(database(set())), 1)

    def test_stays_while_main_has_work(self):
        db = database({'main node', 'lower node'})
        self.assertEqual(tiers.advance(db), 1)

    def test_opens_lower_when_main_is_exhausted(self):
        db = database({'lower node'})
        self.assertEqual(tiers.advance(db), 2)
        self.assertEqual(json.loads(db.execute("SELECT value FROM analyst_state WHERE key='open_tier'").fetchone()[0]), 2)

    def test_depth_0_1_work_keeps_main_open_only(self):
        db = database({'first', 'lower node'})
        self.assertEqual(tiers.advance(db), 1)

    def test_never_beyond_the_last_tier_and_never_closes(self):
        db = database(set())
        self.assertEqual(tiers.advance(db), 2)
        self.assertEqual(tiers.advance(db), 2)
        db.execute("UPDATE discovery SET state='pending' WHERE term='main node'")
        self.assertEqual(tiers.advance(db), 2)

    def test_manual_setting_is_kept_by_migration(self):
        db = database({'main node'})
        db.execute("UPDATE analyst_state SET value='2' WHERE key='open_tier'")
        migrate(db)
        self.assertEqual(tiers.current(db), 2)

    def test_without_collector_tables_nothing_opens(self):
        db = sqlite3.connect(':memory:', isolation_level=None)
        db.execute('CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER)')
        migrate(db)
        self.assertEqual(tiers.advance(db), 1)

    # Review of #50, A: children of the last main nodes arrive during the run without a verdict.
    def test_unjudged_child_keeps_the_tier(self):
        db = database({'lower node'})
        add_node(db, 'new child', 'main node', 3)
        self.assertEqual(tiers.advance(db), 1)

    # B: a grey node (no key, budget spent, judge off) is not decided yet.
    def test_grey_node_keeps_the_tier(self):
        db = database({'lower node'})
        add_node(db, 'grey node', 'first', 2, tier='grey')
        self.assertEqual(tiers.advance(db), 1)

    def test_only_final_verdicts_above_the_tier_release_a_node(self):
        db = database({'lower node'})
        add_node(db, 'two roots', 'first', 2, tier='lower')
        judged(db, 'two roots', 'other', 'grey')
        self.assertEqual(tiers.advance(db), 1)

    # C: a maintenance pause turns pending into maintenance_pending.
    def test_maintenance_pause_keeps_the_tier(self):
        db = database({'lower node'})
        db.execute("UPDATE discovery SET state='maintenance_pending' WHERE term='main node'")
        self.assertEqual(tiers.advance(db), 1)
        db.execute("UPDATE discovery SET state='running' WHERE term='main node'")
        self.assertEqual(tiers.advance(db), 1)

    # D: the collector never expands blocked or unreachable nodes, so they cannot hold the tier.
    def test_blocked_node_does_not_hold_the_tier(self):
        db = with_branches(database({'main node', 'lower node'}))
        db.execute("INSERT INTO branch_policy VALUES('main node', 1, 0)")
        self.assertEqual(tiers.advance(db), 2)

    def test_node_behind_a_blocked_branch_does_not_hold_the_tier(self):
        db = with_branches(database({'lower node'}))
        add_node(db, 'deep main', 'main node', 3, tier='main')
        db.execute("INSERT INTO edge VALUES('main node', 'deep main')")
        self.assertEqual(tiers.advance(db), 1)
        db.execute("INSERT INTO branch_policy VALUES('main node', 1, 0)")
        self.assertEqual(tiers.advance(db), 2)

    def test_reachable_node_still_holds_the_tier(self):
        db = with_branches(database({'main node', 'lower node'}))
        db.execute("INSERT INTO branch_policy VALUES('main node', 0, 0)")
        self.assertEqual(tiers.advance(db), 1)

    # E (second review of #50): branch_delete.py re-parents kept nodes, so the root can change.
    def test_moved_node_drops_its_old_verdict(self):
        db = database({'lower node'})
        add_node(db, 'moved', 'first', 2, tier='grey')
        self.assertEqual(tiers.advance(db), 1)
        db.execute("INSERT INTO query VALUES('root2', NULL, 0)")
        db.execute("INSERT INTO discovery VALUES('root2', 'done')")
        db.execute("INSERT INTO related_job VALUES('root2', 'done')")
        db.execute("UPDATE query SET parent='root2' WHERE term='moved'")
        judged(db, 'moved', 'root2', 'lower')
        self.assertEqual(tiers.advance(db), 1)  # the stale grey row still holds the tier
        self.assertEqual(cascade.drop_stale(db, Graph(db)), 1)
        self.assertEqual(db.execute("SELECT root,tier FROM verdict WHERE term='moved'").fetchall(), [('root2', 'lower')])
        self.assertEqual(db.execute("SELECT root,tier FROM decision WHERE term='moved'").fetchall(), [('root2', 'lower')])
        self.assertEqual(tiers.advance(db), 2)

    def test_deleted_node_drops_its_verdict(self):
        db = database(set())
        db.execute("DELETE FROM query WHERE term='main node'")
        self.assertEqual(cascade.drop_stale(db, Graph(db)), 1)
        self.assertIsNone(db.execute("SELECT 1 FROM verdict WHERE term='main node'").fetchone())

    def test_run_drops_stale_rows_first(self):
        db = collected(test_cascade.database())
        migrate(db)
        db.execute("INSERT INTO verdict(term,root,tier,reason,judged_at) VALUES('ugc examples','old root','grey','t',0)")
        result = cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=FakeJev(LABELS)))
        self.assertEqual(result['open_tier'], 2)
        self.assertIsNone(db.execute("SELECT 1 FROM verdict WHERE root='old root'").fetchone())

    def test_reachability_matches_the_collector(self):
        self.assertEqual(tiers.REACHABLE, branch_policy.REACHABLE)

    def test_failed_check_leaves_no_open_transaction(self):
        db = database(set())
        db.execute('DROP TABLE analyst_state')
        with self.assertRaises(sqlite3.OperationalError):
            tiers.advance(db)
        self.assertFalse(db.in_transaction)


def collected(db):
    """Cascade fixture with every collector job done, so only the run decides."""
    db.execute('CREATE TABLE discovery(term TEXT PRIMARY KEY, state TEXT)')
    db.execute('CREATE TABLE related_job(term TEXT PRIMARY KEY, state TEXT)')
    db.execute("INSERT INTO discovery SELECT term, 'done' FROM query")
    db.execute("INSERT INTO related_job SELECT term, 'done' FROM query")
    return db


LABELS = {'capcut pro': 'no', 'fiverr app': 'yes'}


class PartialRunTest(unittest.TestCase):
    """Only a complete run may open the next tier."""

    def test_complete_run_opens(self):
        db = collected(test_cascade.database())
        result = cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=FakeJev(LABELS)))
        self.assertEqual(result['open_tier'], 2)

    def test_limited_run_does_not_open(self):
        db = collected(test_cascade.database())
        result = cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=FakeJev(LABELS)), limit=3)
        self.assertEqual(result['open_tier'], 1)
        self.assertEqual(tiers.current(db), 1)

    def test_budget_hit_does_not_open(self):
        db = collected(test_cascade.database())
        result = cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1e-12, session=FakeJev(LABELS)))
        self.assertTrue(result['budget_hit'])
        self.assertEqual(result['open_tier'], 1)

    def test_judge_switched_off_does_not_open(self):
        db = collected(test_cascade.database())
        fake = Flaky(LABELS, {'capcut pro': 500, 'fiverr app': 500})
        result = cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake, sleep=lambda s: None),
                             max_judge_errors=2)
        self.assertTrue(result['judge_off'])
        self.assertEqual(result['open_tier'], 1)


if __name__ == '__main__':
    unittest.main()
