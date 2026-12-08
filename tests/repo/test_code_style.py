"""#104: one formatter and one set of lint rules for all Python code."""

import shutil
import subprocess
import tomllib
import unittest

from tests.paths import ROOT

RULES = {'E', 'W', 'F', 'B', 'UP', 'I'}


class CodeStyleTests(unittest.TestCase):
    def setUp(self):
        self.config = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['tool']['ruff']

    def test_the_rules_are_not_weakened(self):
        self.assertLessEqual(RULES, set(self.config['lint']['select']))
        self.assertEqual(self.config['line-length'], 120)
        # Per-file exceptions stay narrow: no file switches off a whole rule family.
        for path, codes in self.config['lint'].get('per-file-ignores', {}).items():
            self.assertFalse(set(codes) & RULES, path)

    def test_ci_checks_lint_and_format(self):
        workflow = (ROOT / '.github' / 'workflows' / 'tests.yml').read_text(encoding='utf-8')
        self.assertIn('ruff check .', workflow)
        self.assertIn('ruff format --check .', workflow)

    @unittest.skipUnless(shutil.which('ruff'), 'ruff is installed in CI, not in requirements')
    def test_the_code_is_formatted_and_clean(self):
        for command in (['ruff', 'check', '.', '-q'], ['ruff', 'format', '--check', '.', '-q']):
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
