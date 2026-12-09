"""The queue database schema in one place, with numbered migrations (refactoring R3, ADR-0024)."""

import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from trends.collector import queue_worker as queue
from trends.db import branch_policy, schema

# A database as the modules built it before R3 and before the worker leases (#30):
# no user_version, query without ready_at/owner/lease_until, the VPN Hub tables.
OLD = '''
CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER,
  state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, added REAL, updated REAL);
CREATE TABLE batch(id INTEGER PRIMARY KEY, term TEXT, provider TEXT,
  fetched REAL, geo TEXT, timeframe TEXT, rows INTEGER, discovery_error TEXT);
CREATE TABLE series(batch_id INTEGER, date TEXT, value REAL, partial INTEGER, PRIMARY KEY(batch_id,date));
CREATE TABLE setting(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE route_pause(key TEXT PRIMARY KEY, until REAL);
CREATE TABLE hub_busy_route(key TEXT PRIMARY KEY, until REAL);
CREATE TABLE route_health(key TEXT PRIMARY KEY, strikes INTEGER DEFAULT 0,
  last_ok REAL, last_fail REAL, ok INTEGER DEFAULT 0);
INSERT INTO query(term,parent,depth,added) VALUES('vpn',NULL,0,1),('vpn price','vpn',1,2),('vpn deal','vpn price',2,3);
INSERT INTO batch(id,term,fetched,rows) VALUES(1,'vpn',1,52);
INSERT INTO series VALUES(1,'2026-01-04',40,0);
INSERT INTO route_pause VALUES('gateway',9999999999),('gateway:w1',9999999999),('psiphon-de-2',9999999999);
INSERT INTO route_health(key,strikes) VALUES('psiphon-de-2',3);
INSERT INTO hub_busy_route VALUES('psiphon-de-2',1);
'''


def names(db, kind):
    return {r[0] for r in db.execute('SELECT name FROM sqlite_master WHERE type=?', (kind,))}


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'queue' / 'trends.sqlite'
        self.path.parent.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def old_database(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(OLD)

    def test_a_new_file_gets_the_whole_schema_at_the_latest_version(self):
        with closing(sqlite3.connect(':memory:')) as db:
            self.assertEqual(schema.migrate(db), list(range(1, schema.LATEST + 1)))
            self.assertEqual(schema.version(db), schema.LATEST)
            tables = names(db, 'table')
            for table in (
                'query',
                'batch',
                'series',
                'setting',
                'claim',
                'worker',
                'route_pause',
                'network_streak',
                'edge',
                'discovery',
                'branch_root',
                'branch_policy',
                'weight',
                'comparison',
                'weight_retry',
                'calibration',
                'related_job',
                'related_response',
                'related_edge',
                'serp_check',
                'mark',
            ):
                self.assertIn(table, tables)
            self.assertFalse({'hub_busy_route', 'route_health'} & tables)
            self.assertIn('query_mark', names(db, 'view'))
            self.assertEqual(len({n for n in names(db, 'trigger') if n.startswith('branch_graph_')}), 9)
            self.assertEqual(len({n for n in names(db, 'trigger') if n.startswith('deleted_')}), 7)
            self.assertTrue(
                {'batch_term', 'edge_child', 'comparison_term_latest', 'related_response_parent', 'mark_name'}
                <= names(db, 'index')
            )
            # Nothing to do on the second call.
            self.assertEqual(schema.migrate(db), [])

    def test_an_old_database_is_backed_up_then_migrated_without_losing_data(self):
        self.old_database()
        backup = schema.prepare(self.path)
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.parent, self.path.parent / 'backups')
        with closing(sqlite3.connect(backup)) as saved:
            self.assertEqual(saved.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(schema.version(saved), 0)
            self.assertEqual(saved.execute('SELECT count(*) FROM route_health').fetchone()[0], 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(schema.version(db), schema.LATEST)
            self.assertEqual(
                db.execute('SELECT term FROM query ORDER BY added').fetchall(),
                [('vpn',), ('vpn price',), ('vpn deal',)],
            )
            self.assertEqual(db.execute('SELECT count(*) FROM series').fetchone()[0], 1)
            self.assertTrue(
                {'ready_at', 'owner', 'lease_until'} <= {r[1] for r in db.execute('PRAGMA table_info(query)')}
            )
            # The graph and its roots start from the queries.
            self.assertEqual(
                set(db.execute('SELECT parent,child FROM edge')), {('vpn', 'vpn price'), ('vpn price', 'vpn deal')}
            )
            self.assertEqual(db.execute('SELECT term FROM branch_root').fetchall(), [('vpn',)])
            self.assertEqual(db.execute('SELECT count(*) FROM discovery').fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT state FROM discovery WHERE term='vpn'").fetchone()[0], 'done')
            # Hub tables and per-route pauses are gone; the gateway's own pauses stay.
            self.assertFalse({'hub_busy_route', 'route_health'} & names(db, 'table'))
            self.assertEqual({r[0] for r in db.execute('SELECT key FROM route_pause')}, {'gateway', 'gateway:w1'})
            self.assertEqual(len(branch_policy.reachable(db)), 3)
        # Already migrated: no second backup.
        self.assertIsNone(schema.prepare(self.path))

    def test_the_worker_connection_migrates_an_old_database(self):
        self.old_database()
        db = queue.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(schema.version(db), schema.LATEST)
        self.assertEqual(len(list((self.path.parent / 'backups').iterdir())), 1)
        self.assertTrue(queue.gateway_ready(db) is False)  # the 'gateway' pause row is kept

    def test_only_the_missing_migrations_run(self):
        with closing(sqlite3.connect(self.path)) as db:
            schema.migrate(db)
            db.execute('PRAGMA user_version=1')
            db.execute('CREATE TABLE route_health(key TEXT PRIMARY KEY)')
            db.execute("INSERT INTO route_pause VALUES('psiphon-de-2',1)")
            db.commit()
            self.assertEqual(schema.migrate(db), [2])
            self.assertNotIn('route_health', names(db, 'table'))
            self.assertEqual(db.execute('SELECT count(*) FROM route_pause').fetchone()[0], 0)

    def test_a_failed_migration_leaves_the_database_as_it_was(self):
        self.old_database()
        original = schema.MIGRATIONS

        def broken(db):
            raise RuntimeError('broken migration')

        schema.MIGRATIONS = original[:1] + (broken,)
        try:
            with closing(sqlite3.connect(self.path)) as db:
                with self.assertRaises(RuntimeError):
                    schema.migrate(db)
                self.assertEqual(schema.version(db), 0)
                self.assertNotIn('edge', names(db, 'table'))
                self.assertIn('route_health', names(db, 'table'))
        finally:
            schema.MIGRATIONS = original

    def test_two_processes_starting_together_migrate_once(self):
        self.old_database()
        ran, errors = [], []

        def start():
            try:
                with closing(sqlite3.connect(self.path, timeout=30)) as db:
                    ran.append(schema.migrate(db))
            except Exception as error:  # pragma: no cover - reported below
                errors.append(error)

        threads = [threading.Thread(target=start) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(ran, key=len), [[], [], [], list(range(1, schema.LATEST + 1))])

    def test_the_analyst_gets_only_the_mark_table(self):
        with closing(sqlite3.connect(':memory:')) as db:
            schema.ensure_mark(db)
            self.assertEqual(names(db, 'table'), {'mark'})
            self.assertEqual(schema.version(db), 0)


if __name__ == '__main__':
    unittest.main()
