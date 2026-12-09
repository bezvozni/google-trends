"""ADR-0026: a test opens only its own database in the test folders, never the working one."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from tests.database_guard import DatabaseGuard
from tests.paths import ROOT


class DatabaseGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.guard = DatabaseGuard([self.folder])
        self.guard.current = 'test_a'

    def test_the_working_database_is_refused(self):
        for live in (ROOT / 'data' / 'queue' / 'trends.sqlite', 'D:/earnings/google-trends.sqlite'):
            with self.assertRaisesRegex(RuntimeError, 'outside test folders'):
                self.guard.check(live)
        with self.assertRaisesRegex(RuntimeError, 'outside test folders'):
            self.guard.check('file:///D:/earnings/google-trends.sqlite?mode=ro')

    def test_memory_databases_pass(self):
        for name in (':memory:', '', 'file::memory:?cache=shared', 'file:tree-1?mode=memory&cache=shared'):
            self.guard.check(name)

    def test_a_database_belongs_to_the_test_that_opened_it(self):
        own = self.folder / 'queue.sqlite'
        self.guard.check(own)
        self.guard.check(own)
        self.guard.current = 'test_b'
        with self.assertRaisesRegex(RuntimeError, "another test's database"):
            self.guard.check(own)

    def test_the_session_guard_is_installed(self):
        # tests/conftest.py installs it for pytest: sqlite3.connect outside data/tmp/tests fails.
        try:
            from tests.conftest import GUARD
        except ImportError:
            self.skipTest('pytest is not installed')
        if GUARD.current is None:
            self.skipTest('run without pytest: the guard is not watching this test')
        with tempfile.TemporaryDirectory(dir=ROOT / 'data') as outside:
            with self.assertRaisesRegex(RuntimeError, 'outside test folders'):
                sqlite3.connect(Path(outside) / 'live.sqlite')


if __name__ == '__main__':
    unittest.main()
