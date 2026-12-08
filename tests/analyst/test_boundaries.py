"""ADR-0012: the analyst is separate from the collector."""

import re
import sqlite3
import unittest

from analyst.schema import LEGACY, TABLES, migrate
from tests.paths import ROOT


class BoundaryTest(unittest.TestCase):
    def test_collector_never_imports_the_analyst(self):
        for path in (ROOT / 'trends').rglob('*.py'):
            text = path.read_text(encoding='utf-8')
            self.assertIsNone(re.search(r'^\s*(from|import)\s+analyst\b', text, re.M), path.name)

    def test_collector_requirements_do_not_carry_analyst_dependencies(self):
        lock = (ROOT / 'requirements.lock.txt').read_text(encoding='utf-8').lower()
        self.assertNotIn('sentence-transformers', lock)
        self.assertNotIn('torch', lock)
        self.assertIn('sentence-transformers', (ROOT / 'analyst' / 'requirements.txt').read_text(encoding='utf-8'))

    def test_migration_creates_only_its_own_tables(self):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER)')
        before = db.execute("SELECT sql FROM sqlite_master WHERE name='query'").fetchone()
        migrate(db)
        migrate(db)  # idempotent
        tables = {n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables, {'query', *TABLES})
        self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='query'").fetchone(), before)

    def test_analyst_writes_only_its_own_tables(self):
        for path in (ROOT / 'analyst').rglob('*.py'):  # experiments/ included
            for table in re.findall(
                r'(?:INSERT(?: OR \w+)? INTO|UPDATE|DELETE FROM|ALTER TABLE|DROP TABLE)\s+(\w+)',
                path.read_text(encoding='utf-8'),
                re.I,
            ):
                self.assertIn(table, TABLES + LEGACY, f'{path.name} writes {table}')

    def test_analyst_text_has_no_tab_characters(self):
        # A tab here once came from a "\t" in a Windows path (data\queue\trends.sqlite) and broke the command.
        for path in [
            *(ROOT / 'analyst').rglob('*.md'),
            *(ROOT / 'analyst').rglob('*.py'),
            *(ROOT / 'docs').rglob('*.md'),
        ]:
            self.assertNotIn(chr(9), path.read_text(encoding='utf-8'), path.relative_to(ROOT).as_posix())


if __name__ == '__main__':
    unittest.main()
