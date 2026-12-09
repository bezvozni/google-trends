"""Issue #4: TRENDS_DATA_DIR and TRENDS_DB move the working data; defaults are unchanged."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.paths import ROOT
from trends import paths


class PathsTests(unittest.TestCase):
    def test_defaults_stay_in_the_repository_data_folder(self):
        self.assertEqual(paths.data_dir({}), ROOT / 'data')
        self.assertEqual(paths.database(environ={}), paths.QUEUE / 'trends.sqlite')
        self.assertEqual(paths.database(Path('x'), environ={}), Path('x') / 'trends.sqlite')

    def test_environment_moves_data_and_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(paths.data_dir({'TRENDS_DATA_DIR': tmp}), Path(tmp).resolve())
            db = Path(tmp) / 'dev.sqlite'
            self.assertEqual(paths.database(environ={'TRENDS_DB': str(db)}), db.resolve())
        self.assertEqual(paths.data_dir({'TRENDS_DATA_DIR': '  '}), ROOT / 'data')

    def test_a_dev_copy_uses_other_files_than_the_stable_one(self):
        # Every entry point reads the same variables: the worker's folder, database and
        # the panel's default database all move together.
        with tempfile.TemporaryDirectory() as tmp:
            code = (
                'from trends import paths; from trends.collector import queue_worker as q; '
                'from trends.panel import branch_service as s; '
                'print(q.STATE); print(q.database()); print(s.paths.DATA)'
            )
            env = dict(os.environ, TRENDS_DATA_DIR=tmp)
            env.pop('TRENDS_DB', None)
            out = subprocess.run(
                [sys.executable, '-B', '-c', code],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            ).stdout.split()
            base = Path(tmp).resolve()
            self.assertEqual([Path(p) for p in out], [base / 'queue', base / 'queue' / 'trends.sqlite', base])

    def test_tests_ignore_the_working_database_settings(self):
        # A user's TRENDS_DB / TRENDS_DATA_DIR point at the working database: importing the
        # tests package drops them, so no test writes there (review of #97).
        self.assertNotIn('TRENDS_DB', os.environ)
        self.assertNotIn('TRENDS_DATA_DIR', os.environ)
        with tempfile.TemporaryDirectory() as tmp:
            code = 'import tests; from trends.collector import queue_worker as q; print(q.STATE); print(q.database())'
            env = dict(os.environ, TRENDS_DATA_DIR=tmp, TRENDS_DB=str(Path(tmp) / 'working.sqlite'))
            out = subprocess.run(
                [sys.executable, '-B', '-c', code],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            ).stdout.split()
            self.assertEqual(
                [Path(p) for p in out], [ROOT / 'data' / 'queue', ROOT / 'data' / 'queue' / 'trends.sqlite']
            )
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == '__main__':
    unittest.main()
