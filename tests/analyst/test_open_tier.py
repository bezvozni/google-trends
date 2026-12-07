"""Issue #48: the analyst opens the next tier when the open ones are exhausted."""
import json
import sqlite3
import unittest

from analyst import tiers
from analyst.schema import migrate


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
    db.executemany("INSERT INTO verdict(term,root,tier,reason,judged_at) VALUES(?, 'root', ?, 't', 0)",
                   [('main node', 'main'), ('lower node', 'lower')])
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


if __name__ == '__main__':
    unittest.main()
