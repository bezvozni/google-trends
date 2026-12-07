"""Issue #48: the analyst must run regularly; its scheduled task is checked as text (no Windows needed)."""
import pathlib
import unittest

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

    def test_installs_only(self):
        self.assertNotIn('Start-ScheduledTask', self.text)


if __name__ == '__main__':
    unittest.main()
