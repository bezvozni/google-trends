"""Tree API regression cases; no collector, Hub or production database calls."""

import http.client
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from tests.paths import ROOT
from trends.collector import weights
from trends.db import branch_policy, query_store, schema
from trends.panel import branch_delete, branch_tree, branch_ui


def make_database(path, uri=False):
    db = sqlite3.connect(path, uri=uri)
    db.row_factory = sqlite3.Row
    # Disposable UI fixtures verify graph semantics, not disk-flush durability.
    db.execute('PRAGMA journal_mode=MEMORY')
    db.execute('PRAGMA synchronous=OFF')
    schema.migrate(db)
    with db:
        for term, parent, depth in [
            ('vpn', None, 0),
            ('b', None, 0),
            ('branch', 'vpn', 1),
            ('shared', 'vpn', 1),
            ('leaf', 'branch', 2),
            ('loop', 'branch', 2),
            ('orphan', 'orphan2', 1),
            ('orphan2', 'orphan', 2),
        ]:
            db.execute('INSERT INTO query(term,parent,depth) VALUES(?,?,?)', (term, parent, depth))
            db.execute('INSERT INTO discovery(term) VALUES(?)', (term,))
        db.executemany(
            'INSERT INTO edge VALUES(?,?,0)',
            [
                ('vpn', 'branch'),
                ('vpn', 'shared'),
                ('b', 'shared'),
                ('branch', 'leaf'),
                ('branch', 'loop'),
                ('loop', 'branch'),
                ('orphan', 'orphan2'),
                ('orphan2', 'orphan'),
            ],
        )
    with db:
        db.executemany('INSERT INTO branch_root VALUES(?)', [('vpn',), ('b',)])
        db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
        db.execute("INSERT INTO weight VALUES('branch',0.5,0.4,0.6,'vpn',1,'measured')")
    return db


def _retry_locked(call, attempts=40, delay=0.01):
    """Retry a background-thread SQLite call while shared-cache table locks clear.

    Shared-memory SQLite has reader table locks unlike production WAL, so reads
    and writes from a second connection can fail with "database table is locked".
    """
    for attempt in range(attempts):
        try:
            return call()
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc) or attempt == attempts - 1:
                raise
            time.sleep(delay)


class TreeTests(unittest.TestCase):
    def setUp(self):
        self.uri = 'file:tree-' + uuid.uuid4().hex + '?mode=memory&cache=shared'
        self.path = Path('isolated-tree.sqlite')
        self.db = make_database(self.uri, uri=True)

        def open_fixture(path):
            connection = sqlite3.connect(self.uri, uri=True)
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA synchronous=OFF')
            return connection

        self.open_patch = patch.object(branch_policy, 'open_db', side_effect=open_fixture)
        self.open_patch.start()
        self.addCleanup(self.open_patch.stop)

    def tearDown(self):
        self.db.close()

    def use_wal_file(self):
        """A temporary WAL file database, as in production (issue #24).

        Shared-cache memory databases take table locks for readers, so the UI
        server's threads could fail with "database table is locked"; WAL readers
        never block the writer.
        """
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'tree.sqlite'
        self.db.close()
        self.db = make_database(str(path))
        self.db.execute('PRAGMA journal_mode=WAL')
        self.open_patch.stop()

        def open_file(_path):
            connection = sqlite3.connect(path, timeout=10)
            connection.row_factory = sqlite3.Row
            return connection

        self.open_patch = patch.object(branch_policy, 'open_db', side_effect=open_file)
        self.open_patch.start()
        self.addCleanup(self.open_patch.stop)

    def test_roots_and_siblings_reuse_weights_unknown_is_null(self):
        roots = branch_tree.children(self.db)['nodes']
        self.assertEqual([node['term'] for node in roots], ['vpn', 'b'])
        children = branch_tree.children(self.db, 'vpn')['nodes']
        self.assertEqual([node['term'] for node in children], ['branch', 'shared'])
        self.assertEqual(children[0]['weight'], weights.values(self.db)['branch'])
        self.assertIsNone(children[1]['weight'])
        self.assertEqual(children[1]['parents'], 2)

    def test_deep_path_stops_cycles_and_finds_shortest_root(self):
        self.assertEqual(branch_tree.path_to_root(self.db, 'leaf'), ['vpn', 'branch', 'leaf'])
        self.assertEqual(branch_tree.path_to_root(self.db, 'loop'), ['vpn', 'branch', 'loop'])
        self.assertEqual(branch_tree.path_to_root(self.db, 'vpn'), ['vpn'])
        self.assertEqual(branch_tree.path_to_root(self.db, 'shared'), ['b', 'shared'])

    def test_cut_preserves_visible_edges_and_alternative_parent(self):
        branch_policy.set_blocked(self.db, 'vpn', True)
        children = {node['term']: node for node in branch_tree.children(self.db, 'vpn')['nodes']}
        self.assertFalse(children['branch']['reachable'])
        self.assertTrue(children['shared']['reachable'])
        self.assertEqual(children['branch']['children'], 2)
        self.assertTrue(branch_tree.children(self.db)['nodes'][0]['blocked'])

    def test_disconnected_cycle_can_be_opened_with_real_metadata(self):
        result = branch_tree.children(self.db, focus='orphan')
        self.assertEqual(result['path'], ['orphan'])
        node = next(node for node in result['nodes'] if node['term'] == 'orphan')
        self.assertEqual(node['children'], 1)
        self.assertFalse(node['reachable'])

    def test_missing_node_fails_and_reads_do_not_change_database(self):
        changes = self.db.total_changes
        branch_tree.children(self.db, 'branch', focus='leaf')
        self.assertEqual(self.db.total_changes, changes)
        with self.assertRaises(KeyError):
            branch_tree.children(self.db, 'missing')
        with self.assertRaises(KeyError):
            branch_tree.children(self.db, focus='missing')

    def test_permanent_delete_preserves_shared_results_and_blocks_rediscovery(self):
        with self.db:
            self.db.execute("INSERT INTO batch(id,term,fetched,geo,timeframe,rows) VALUES(1,'vpn',1,'US','test',1)")
            self.db.execute("INSERT INTO batch(id,term,fetched,geo,timeframe,rows) VALUES(2,'shared',1,'US','test',1)")
            self.db.execute("INSERT INTO series VALUES(1,'2026-01-01',20,0)")
            self.db.execute("INSERT INTO series VALUES(2,'2026-01-01',10,0)")
        plan = branch_delete.plan(self.db, 'vpn')
        self.assertEqual(set(plan['remove']), {'vpn', 'branch', 'loop', 'leaf'})
        self.assertEqual(plan['preserved'], ['shared'])
        result = branch_delete.execute(self.db, 'vpn', plan['fingerprint'], str(uuid.uuid4()))
        self.assertEqual(result['counts']['series'], 1)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='shared'").fetchone())
        self.assertEqual(self.db.execute('SELECT batch_id FROM series').fetchone()[0], 2)
        self.assertIsNone(self.db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())
        from trends.db import query_store

        with self.db:
            self.assertEqual(query_store.enqueue(self.db, ['vpn']), [])
        self.assertIsNone(self.db.execute("SELECT 1 FROM branch_root WHERE term='vpn'").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM discovery WHERE term='vpn'").fetchone())
        # The schema's delete gate stops any writer from putting it back.
        with self.db:
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
        self.assertIsNone(self.db.execute("SELECT 1 FROM weight WHERE term='vpn'").fetchone())
        self.assertIsNone(branch_delete.operation(self.db))

    def test_exclusive_cycle_is_deleted_while_ancestors_stay(self):
        plan = branch_delete.plan(self.db, 'branch')
        self.assertEqual(set(plan['remove']), {'branch', 'loop', 'leaf'})
        self.assertIn('vpn', plan['ancestors'])
        branch_delete.execute(self.db, 'branch', plan['fingerprint'], str(uuid.uuid4()))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())

    def test_all_result_layers_are_removed_only_for_deleted_nodes(self):
        with self.db:
            self.db.executemany('INSERT INTO related_job(term) VALUES(?)', [('vpn',), ('shared',)])
            self.db.executemany(
                'INSERT INTO related_response(id,parent,payload) VALUES(?,?,?)', [(1, 'vpn', '{}'), (2, 'shared', '{}')]
            )
            self.db.executemany(
                'INSERT INTO related_edge(response_id,parent,child,kind) VALUES(?,?,?,\'top\')',
                [(1, 'vpn', 'shared'), (2, 'shared', 'vpn'), (2, 'shared', 'b')],
            )
            self.db.executemany(
                'INSERT INTO comparison(term,anchor) VALUES(?,?)', [('vpn', 'b'), ('shared', 'vpn'), ('shared', 'b')]
            )
            self.db.executemany('INSERT INTO weight_retry VALUES(?,0,1)', [('vpn',), ('shared',)])
            self.db.executemany(
                "INSERT INTO calibration VALUES(?,1,'searches_per_month','US','test','fixture',1)",
                [('vpn',), ('shared',)],
            )
        plan = branch_delete.plan(self.db, 'vpn')
        branch_delete.execute(self.db, 'vpn', plan['fingerprint'], str(uuid.uuid4()))
        self.assertEqual([tuple(row) for row in self.db.execute('SELECT parent FROM related_response')], [('shared',)])
        self.assertEqual(
            [tuple(row) for row in self.db.execute('SELECT parent,child FROM related_edge')], [('shared', 'b')]
        )
        self.assertEqual(
            [tuple(row) for row in self.db.execute('SELECT term,anchor FROM comparison')], [('shared', 'b')]
        )
        for table in ['related_job', 'weight_retry', 'calibration']:
            self.assertEqual([row[0] for row in self.db.execute('SELECT term FROM ' + table)], ['shared'])

    def test_changed_plan_is_rejected_without_deletion(self):
        plan = branch_delete.plan(self.db, 'branch')
        from trends.db import query_store

        with self.db:
            query_store.enqueue(self.db, ['new child'], 'branch', 3)
        with self.assertRaises(branch_delete.DeleteConflict):
            branch_delete.execute(self.db, 'branch', plan['fingerprint'], str(uuid.uuid4()))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='branch'").fetchone())
        self.assertIsNone(branch_delete.operation(self.db))

    def test_delete_waits_for_completed_request_and_preserves_prior_pause(self):
        branch_policy.heartbeat(self.db)
        with self.db:
            self.db.execute("INSERT INTO setting VALUES('maintenance_pause','1')")
        plan = branch_delete.plan(self.db, 'branch')

        @contextmanager
        def busy(db):
            yield False

        def finish_request(delay):
            self.assertEqual(
                self.db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()[0], '1'
            )
            with self.db:
                self.db.execute(
                    "INSERT INTO batch(id,term,fetched,geo,timeframe,rows) VALUES(1,'branch',1,'US','test',0)"
                )
            # Model a later worker boundary without depending on wall-clock resolution.
            runtime = branch_delete._runtime(self.db)
            runtime['seen'] += 1
            with self.db:
                self.db.execute("UPDATE setting SET value=? WHERE key='branch_policy_runtime'", (json.dumps(runtime),))

        with (
            patch.object(branch_delete, 'worker_slot', busy),
            patch.object(branch_delete.time, 'sleep', side_effect=finish_request),
        ):
            result = branch_delete.execute(self.db, 'branch', plan['fingerprint'], str(uuid.uuid4()))
        self.assertEqual(result['counts']['batch'], 1)
        self.assertEqual(self.db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()[0], '1')

    def test_cancellation_prevents_late_commit_and_restores_own_pause(self):
        branch_policy.heartbeat(self.db)
        plan = branch_delete.plan(self.db, 'branch')
        request_id = str(uuid.uuid4())

        @contextmanager
        def busy(db):
            yield False

        def cancel_wait(delay):
            branch_delete.cancel(self.db, request_id)

        with (
            patch.object(branch_delete, 'worker_slot', busy),
            patch.object(branch_delete.time, 'sleep', side_effect=cancel_wait),
        ):
            with self.assertRaises(branch_delete.DeleteConflict):
                branch_delete.execute(self.db, 'branch', plan['fingerprint'], request_id)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='branch'").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM setting WHERE key='maintenance_pause'").fetchone())
        self.assertEqual(branch_delete.status(self.db, request_id)['state'], 'cancelled')

    def test_committed_receipt_survives_response_loss_and_blocks_request_replay(self):
        request_id = str(uuid.uuid4())
        plan = branch_delete.plan(self.db, 'vpn')
        branch_delete.execute(self.db, 'vpn', plan['fingerprint'], request_id)
        receipt = branch_delete.status(self.db, request_id)
        self.assertEqual(receipt['state'], 'completed')
        self.assertEqual(receipt['removed_count'], 4)
        self.assertEqual(receipt['preserved_count'], 1)
        self.assertIsNone(branch_delete.operation(self.db))
        from trends.db import query_store

        with self.db:
            query_store.enqueue(self.db, ['vpn'], revive=True)
        new_plan = branch_delete.plan(self.db, 'vpn')
        with self.assertRaises(branch_delete.DeleteConflict):
            branch_delete.execute(self.db, 'vpn', new_plan['fingerprint'], request_id)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())
        self.assertTrue(branch_delete.cancel(self.db, request_id))
        self.assertEqual(branch_delete.status(self.db, request_id)['state'], 'completed')

    def test_cancel_before_delayed_post_prevents_later_deletion(self):
        request_id = str(uuid.uuid4())
        self.assertFalse(branch_delete.cancel(self.db, request_id))
        plan = branch_delete.plan(self.db, 'vpn')
        with self.assertRaises(branch_delete.DeleteConflict):
            branch_delete.execute(self.db, 'vpn', plan['fingerprint'], request_id)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())

    def test_long_current_request_is_not_abandoned_after_three_minutes(self):
        branch_policy.heartbeat(self.db)
        plan = branch_delete.plan(self.db, 'branch')
        request_id = str(uuid.uuid4())

        @contextmanager
        def busy(db):
            yield False

        def complete_later(delay):
            runtime = branch_delete._runtime(self.db)
            runtime['seen'] += 1
            with self.db:
                self.db.execute("UPDATE setting SET value=? WHERE key='branch_policy_runtime'", (json.dumps(runtime),))

        with (
            patch.object(branch_delete, 'worker_slot', busy),
            patch.object(branch_delete.time, 'monotonic', side_effect=[0, 1000]),
            patch.object(branch_delete.time, 'sleep', side_effect=complete_later),
        ):
            branch_delete.execute(self.db, 'branch', plan['fingerprint'], request_id)
        self.assertEqual(branch_delete.status(self.db, request_id)['state'], 'completed')

    def test_real_ui_confirm_automatically_recovers_lost_http_response(self):
        self.use_wal_file()
        server = branch_ui.Server(('127.0.0.1', 0), self.path)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        branch_policy.heartbeat(self.db)
        stop = threading.Event()
        boundary = threading.Event()

        @contextmanager
        def busy(db):
            yield False

        def finish_current_request():
            with closing(branch_policy.open_db(self.path)) as worker:
                while not stop.wait(0.01):
                    if _retry_locked(
                        lambda: worker.execute(
                            "SELECT 1 FROM setting WHERE key='maintenance_pause' AND value='1'"
                        ).fetchone()
                    ):
                        # Leave enough time for the real UI status poll to observe waiting.
                        time.sleep(0.2)
                        runtime = _retry_locked(lambda: branch_delete._runtime(worker))
                        runtime['seen'] += 1

                        def bump(runtime=runtime):
                            with worker:
                                worker.execute(
                                    "UPDATE setting SET value=? WHERE key='branch_policy_runtime'",
                                    (json.dumps(runtime),),
                                )

                        _retry_locked(bump)
                        boundary.set()
                        return

        worker = threading.Thread(target=finish_current_request, daemon=True)
        worker.start()
        try:
            with patch.object(branch_delete, 'worker_slot', busy):
                result = subprocess.run(
                    ['node', '--test', str(Path(__file__).with_name('test_branch_tree_js.cjs'))],
                    cwd=ROOT,
                    env={**os.environ, 'TRENDS_UI_TEST_ORIGIN': server.origin},
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    timeout=30,
                )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('pass 7', result.stdout)
            self.assertTrue(boundary.is_set())
            self.assertIsNone(self.db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())
            self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='shared'").fetchone())
            self.assertFalse(query_store.is_paused(self.db))
            self.assertIsNone(branch_delete.operation(self.db))
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM setting WHERE key LIKE 'branch_delete_receipt:%'").fetchone()[0],
                1,
            )
        finally:
            stop.set()
            worker.join(timeout=2)
            server.shutdown()
            server.server_close()
            serving.join()

    def test_all_parent_routes_are_available(self):
        parents = branch_tree.children(self.db, 'shared', direction='parents')['nodes']
        self.assertEqual({node['term'] for node in parents}, {'vpn', 'b'})
        self.assertEqual(branch_tree.children(self.db, 'branch', direction='parents')['nodes'][0]['term'], 'vpn')

    def test_wait_timeout_deletes_nothing_and_restores_queue(self):
        branch_policy.heartbeat(self.db)
        plan = branch_delete.plan(self.db, 'branch')

        @contextmanager
        def busy(db):
            yield False

        with patch.object(branch_delete, 'worker_slot', busy):
            with self.assertRaises(branch_delete.DeleteConflict):
                branch_delete.execute(self.db, 'branch', plan['fingerprint'], str(uuid.uuid4()), timeout=0)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='branch'").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM query WHERE state='maintenance_pending'").fetchone())
        self.assertIsNone(branch_delete.operation(self.db))

    def test_external_resume_revokes_delete_permission(self):
        branch_policy.heartbeat(self.db)
        plan = branch_delete.plan(self.db, 'branch')

        @contextmanager
        def busy(db):
            yield False

        def resume_elsewhere(delay):
            from trends.db import query_store

            query_store.set_paused(self.db, False)
            branch_policy.heartbeat(self.db)

        with (
            patch.object(branch_delete, 'worker_slot', busy),
            patch.object(branch_delete.time, 'sleep', side_effect=resume_elsewhere),
        ):
            with self.assertRaises(branch_delete.DeleteConflict):
                branch_delete.execute(self.db, 'branch', plan['fingerprint'], str(uuid.uuid4()))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='branch'").fetchone())
        self.assertIsNone(branch_delete.operation(self.db))

    def test_live_http_tree_and_static_asset(self):
        server = branch_ui.Server(('127.0.0.1', 0), self.path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with closing(http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=60)) as client:
                client.request('GET', '/api/tree?parent=branch&focus=leaf')
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                value = json.load(response)
                self.assertEqual(value['path'], ['vpn', 'branch', 'leaf'])
                self.assertEqual({node['term'] for node in value['nodes']}, {'leaf', 'loop'})
                client.request('GET', '/branch_tree.js')
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b'ancestors.includes(node.term)', response.read())
                client.request('GET', '/favicon.ico')
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader('Content-Type'), 'image/vnd.microsoft.icon')
                self.assertTrue(response.read().startswith(bytes([0, 0, 1, 0])))
                client.request('GET', '/api/health')
                response = client.getresponse()
                self.assertEqual(json.load(response)['service'], 'google-trends-branches')
                client.request('GET', '/api/tree?parent=missing')
                response = client.getresponse()
                self.assertEqual(response.status, 404)
                response.read()
                headers = {'Content-Type': 'application/json', 'Origin': server.origin}
                client.request('POST', '/api/queries', json.dumps({'terms': [' NEW   Query ', 'new query']}), headers)
                response = client.getresponse()
                self.assertEqual(response.status, 201)
                self.assertEqual(json.load(response)['added'], ['new query'])
                with self.db:
                    self.db.execute("UPDATE query SET state='done' WHERE term='new query'")
                    self.db.execute("UPDATE discovery SET state='done' WHERE term='new query'")
                client.request('POST', '/api/queries', json.dumps({'terms': ['new query']}), headers)
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)['existing'], 1)
                self.assertEqual(
                    self.db.execute("SELECT state FROM query WHERE term='new query'").fetchone()[0], 'done'
                )
                self.assertEqual(
                    self.db.execute("SELECT state FROM discovery WHERE term='new query'").fetchone()[0], 'done'
                )
                self.assertEqual(
                    self.db.execute("SELECT count(*) FROM branch_root WHERE term='new query'").fetchone()[0], 1
                )
                client.request('POST', '/api/queries', json.dumps({'terms': ['']}), headers)
                response = client.getresponse()
                self.assertEqual(response.status, 400)
                response.read()
                client.request('GET', '/api/delete-plan?term=new%20query')
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                plan = json.load(response)
                client.request(
                    'POST',
                    '/api/delete',
                    json.dumps(dict(term='new query', fingerprint=plan['fingerprint'], request_id=str(uuid.uuid4()))),
                    headers,
                )
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)['removed'], ['new query'])
                client.request('GET', '/api/node?term=new%20query')
                response = client.getresponse()
                self.assertEqual(response.status, 404)
                response.read()
                client.request('POST', '/api/queries', json.dumps({'terms': ['new query']}), headers)
                response = client.getresponse()
                self.assertEqual(response.status, 201)
                response.read()
                self.assertEqual(
                    self.db.execute("SELECT state FROM query WHERE term='new query'").fetchone()[0], 'pending'
                )
                headers['Origin'] = 'https://example.com'
                client.request('POST', '/api/queries', json.dumps({'terms': ['forbidden']}), headers)
                response = client.getresponse()
                self.assertEqual(response.status, 403)
                response.read()
                self.assertIsNone(self.db.execute("SELECT 1 FROM query WHERE term='forbidden'").fetchone())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
