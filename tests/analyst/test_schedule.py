"""Issue #48: the analyst must run regularly; its scheduled task is checked as text (no Windows needed)."""

import json
import os
import pathlib
import tempfile
import unittest

from analyst import __main__ as cli
from analyst import cascade
from analyst.graph import Graph
from tests.analyst import test_cascade

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / 'analyst' / 'install_analyst.ps1'


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text(encoding='utf-8')

    def test_runs_the_analyst_from_its_own_venv(self):
        self.assertIn(r"analyst\.venv\Scripts\pythonw.exe", self.text)
        self.assertIn('-m analyst --db', self.text)
        self.assertNotIn(r"'.venv\Scripts", self.text)  # never the collector's venv

    def test_repeats_and_never_doubles_a_run(self):
        self.assertIn('-RepetitionInterval', self.text)
        self.assertIn('-MultipleInstances IgnoreNew', self.text)
        self.assertIn('--budget-usd', self.text)

    def test_never_handles_the_key(self):
        code = [line for line in self.text.splitlines() if not line.lstrip().startswith('#')]
        self.assertFalse(any('TYPESAFE_API_KEY' in line for line in code))

    def test_replaces_only_its_own_task(self):
        self.assertIn("$existing.Actions.Arguments -notlike '-B -m analyst --db *'", self.text)
        self.assertTrue(self.text.split('$arguments = ', 1)[1].startswith('"-B -m analyst --db '))

    def test_hidden_runs_write_a_log_outside_git(self):
        # data\ by default, or TRENDS_DATA_DIR (issue #4): both outside git.
        self.assertIn(r"Join-Path $root 'data'", self.text)
        self.assertIn(r"Join-Path $data 'analyst.log'", self.text)
        self.assertIn('--log', self.text)

    def test_installs_only(self):
        self.assertNotIn('Start-ScheduledTask', self.text)


class HiddenRunTest(unittest.TestCase):
    """A hidden scheduled run must leave traces: a log line and analyst_state."""

    def test_log_line_per_run(self):
        with tempfile.TemporaryDirectory() as folder:
            log = os.path.join(folder, 'analyst.log')
            cli.report(log, 'first')
            cli.report(log, 'second')
            lines = open(log, encoding='utf-8').read().splitlines()
        self.assertEqual([line.split(' ', 1)[1] for line in lines], ['first', 'second'])

    def test_missing_key_is_recorded(self):
        db = test_cascade.database()
        cascade.run(db, Graph(db), test_cascade.FakeEmbedder(), None, key_missing=True)
        value = db.execute("SELECT value FROM analyst_state WHERE key='judge_key_missing'").fetchone()[0]
        self.assertIs(json.loads(value), True)


if __name__ == '__main__':
    unittest.main()
