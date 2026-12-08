"""Actual UI crash/restart with disposable WAL data; no collector or Hub."""

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tests.branches.test_branch_tree import make_database
from tests.paths import ROOT
from trends.db import branch_policy
from trends.panel import branch_delete


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = make_database(':memory:')

    def tearDown(self):
        self.db.close()

    def pending(self, term='vpn', **changes):
        from trends.db import query_store

        state = dict(
            request_id=str(uuid.uuid4()),
            term=term,
            started=time.time(),
            state='waiting',
            fingerprint=branch_delete.plan(self.db, term)['fingerprint'],
            owned_pause=True,
            prior_pause='0',
        )
        state.update(changes)
        with self.db:
            query_store.write_pause(self.db, True)
            self.db.execute('INSERT INTO setting VALUES(?,?)', (branch_delete.OPERATION, json.dumps(state)))
        return state

    def test_confirmed_plan_recovers_and_releases_only_its_pause(self):
        state = self.pending()
        value = branch_delete.recover(self.db)
        self.assertEqual(value['state'], 'completed')
        self.assertEqual(value['request_id'], state['request_id'])
        self.assertIsNone(branch_delete.operation(self.db))
        self.assertEqual(self.db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()[0], '0')
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='shared'").fetchone())

    def test_old_unconfirmed_scope_is_not_deleted_and_foreign_pause_stays(self):
        self.pending(fingerprint=None, owned_pause=False, prior_pause='1')
        value = branch_delete.recover(self.db)
        self.assertEqual(value['state'], 'failed')
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())
        self.assertEqual(self.db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()[0], '1')

    def test_already_committed_result_is_not_executed_again(self):
        state = self.pending()
        with self.db:
            branch_delete._receipt(self.db, state, 'completed', removed_count=4, preserved_count=1)
        with patch.object(branch_delete, 'execute') as execute:
            self.assertEqual(branch_delete.recover(self.db)['state'], 'completed')
        execute.assert_not_called()
        self.assertIsNone(branch_delete.operation(self.db))

    def test_changed_scope_after_crash_requires_new_confirmation(self):
        self.pending()
        from trends.db import query_store

        with self.db:
            query_store.enqueue(self.db, ['extra'], 'vpn', 1)
        self.assertEqual(branch_delete.recover(self.db)['state'], 'failed')
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())


@unittest.skipUnless(os.name == 'nt', 'Windows service recovery')
class ServiceTests(unittest.TestCase):
    def test_one_instance_restarts_crashed_ui_and_finishes_confirmed_delete(self):
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='ui-service-test-') as directory:
            folder = Path(directory)
            database = folder / 'test.sqlite'
            with closing(make_database(database)) as db:
                db.execute('PRAGMA journal_mode=WAL')
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            origin = f'http://127.0.0.1:{port}'
            command = [
                sys.executable,
                '-X',
                'utf8',
                '-B',
                '-m',
                'trends.panel.branch_service',
                '--database',
                str(database),
                '--port',
                str(port),
                '--state-dir',
                str(folder / 'runtime'),
            ]
            process = subprocess.Popen(command, cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)

            def health():
                try:
                    with urllib.request.urlopen(origin + '/api/health', timeout=0.5) as response:
                        return json.load(response)
                except OSError:
                    return None

            def until(check):
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    value = check()
                    if value:
                        return value
                    time.sleep(0.05)
                self.fail('UI did not recover within 20 seconds')

            client = None
            try:
                first = until(health)
                self.assertEqual(first['service'], 'google-trends-branches')
                duplicate = subprocess.run(command, cwd=ROOT, timeout=5, capture_output=True)
                self.assertEqual(duplicate.returncode, 0)
                self.assertEqual(health()['pid'], first['pid'])
                with closing(sqlite3.connect(database, timeout=5)) as db:
                    db.row_factory = sqlite3.Row
                    branch_policy.heartbeat(db)
                    plan = branch_delete.plan(db, 'vpn')
                    request_id = str(uuid.uuid4())
                    with branch_delete.worker_slot(db) as lock_owned:
                        self.assertTrue(lock_owned)

                        def confirm():
                            try:
                                with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=20)) as client:
                                    client.request(
                                        'POST',
                                        '/api/delete',
                                        json.dumps(
                                            dict(term='vpn', fingerprint=plan['fingerprint'], request_id=request_id)
                                        ),
                                        {'Origin': origin, 'Content-Type': 'application/json'},
                                    )
                                    client.getresponse().read()
                            except (OSError, http.client.HTTPException):
                                pass  # Deliberately killed connection.

                        client = threading.Thread(target=confirm, daemon=True)
                        client.start()
                        until(lambda: branch_delete.operation(db))
                        subprocess.run(['taskkill', '/PID', str(first['pid']), '/F'], check=True, capture_output=True)
                        restored = until(
                            lambda: value if (value := health()) and value['pid'] != first['pid'] else None
                        )
                        self.assertNotEqual(restored['pid'], first['pid'])
                        time.sleep(0.15)
                        branch_policy.heartbeat(db)
                        until(
                            lambda: db.execute(
                                'SELECT value FROM setting WHERE key=?', (branch_delete.RECEIPT + request_id,)
                            ).fetchone()
                        )
                        until(lambda: not branch_delete.operation(db))
                        self.assertEqual(branch_delete.status(db, request_id)['state'], 'completed')
                        self.assertIsNone(db.execute("SELECT 1 FROM query WHERE term='vpn'").fetchone())
                        self.assertIsNotNone(db.execute("SELECT 1 FROM query WHERE term='shared'").fetchone())
                        self.assertIsNone(
                            db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()
                        )
            finally:
                subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
                process.wait(timeout=10)
                if client:
                    client.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
