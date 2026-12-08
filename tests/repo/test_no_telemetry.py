"""ADR-0011: the old monitor and the collection panel stay removed.

No code here sends to the shared monitor (web-monitors, track.py) or serves the
collection's own state; the panel keeps the data summary and branch control only.
OpenTelemetry of the worker (ADR-0022, observability.py) is the one way it is observed.
"""

import re
import sqlite3
import unittest

from tests.paths import ROOT
from tests.repo.test_tracked_files import tracked

# Historical files and manual experiments are not product code.
SKIP = ('recovery/', 'manual-api/', 'docs/', 'tests/repo/test_no_telemetry.py')
CODE = re.compile(r'\.(py|js|cjs|html|ps1|cmd)$')
FORBIDDEN = [
    (re.compile(r'web-monitors|track\.py|monitor_stub'), 'shared monitor'),
    (re.compile(r'\bReporter\(|\bstart_reporting\b|\b_reporter\b'), 'monitor reporter'),
    (
        re.compile(r'/api/collection|collection_health|collection_live|branch_live|branch_collection'),
        'collection panel',
    ),
    (re.compile(r'\bturn_(start|end|wait)\b|\bprune_turns\b|TABLE IF NOT EXISTS turn\b'), 'turn table'),
]
GONE = [
    'telemetry.py',
    'collection_health.py',
    'collection_live.py',
    'branch_live.js',
    'branch_collection.js',
    'tests/queue/monitor_stub.py',
]


class NoTelemetryTests(unittest.TestCase):
    def test_no_monitor_or_collection_panel_in_code(self):
        for name in tracked():
            if name.startswith(SKIP) or not CODE.search(name) or not (ROOT / name).exists():
                continue
            text = (ROOT / name).read_text(encoding='utf-8', errors='replace')
            for pattern, kind in FORBIDDEN:
                match = pattern.search(text)
                self.assertIsNone(match, f'{name}: {kind} ({match.group(0) if match else ""})')

    def test_removed_files_stay_removed(self):
        for name in GONE:
            self.assertFalse((ROOT / name).exists(), name)

    def test_documented_test_commands_name_existing_tests(self):
        # The guides' commands must run: no test removed with the telemetry may stay in them.
        for name in tracked():
            if '/' in name or not name.endswith('.md'):
                continue
            text = (ROOT / name).read_text(encoding='utf-8')
            for module in re.findall(r'tests(?:\.\w+)+', text):
                path = ROOT / (module.replace('.', '/') + '.py')
                self.assertTrue(path.exists() or (ROOT / module.replace('.', '/')).is_dir(), f'{name}: {module}')
            for script in re.findall(r'tests/[\w/]+\.(?:cjs|py)', text):
                self.assertTrue((ROOT / script).exists(), f'{name}: {script}')

    def test_worker_tables_have_no_turn_table(self):
        from trends.db import schema

        db = sqlite3.connect(':memory:')
        try:
            schema.migrate(db)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            worker = [r[1] for r in db.execute('PRAGMA table_info(worker)')]
        finally:
            db.close()
        self.assertFalse({t for t in tables if 'turn' in t or 'telemetry' in t})
        self.assertEqual(worker, ['slot', 'pid', 'version', 'started', 'seen', 'phase'])


if __name__ == '__main__':
    unittest.main()
