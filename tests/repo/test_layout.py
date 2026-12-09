"""ADR-0023: product code lives in the trends package, not in the repository root."""

import subprocess
import sys
import unittest

from tests.paths import ROOT

AREAS = ('db', 'google', 'collector', 'panel', 'tools')


class LayoutTests(unittest.TestCase):
    def test_no_python_modules_in_the_root(self):
        self.assertEqual(sorted(p.name for p in ROOT.glob('*.py')), [])

    def test_every_area_is_a_package(self):
        for area in AREAS:
            self.assertTrue((ROOT / 'trends' / area / '__init__.py').is_file(), area)

    def test_panel_assets_are_static_files_of_the_panel(self):
        for name in (
            'branch_ui.html',
            'branch_ui.js',
            'branch_tree.js',
            'branch_ancestors.js',
            'branch_icon.ico',
            'branch_icon.svg',
        ):
            self.assertTrue((ROOT / 'trends' / 'panel' / 'static' / name).is_file(), name)

    def test_entry_points_start_as_modules_from_the_root(self):
        # The supervisor has no options: it is only imported (running it would start workers).
        done = subprocess.run(
            [sys.executable, '-B', '-c', 'import trends.collector.queue_supervisor'],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        for module in (
            'trends.collector.queue_worker',
            'trends.panel.branch_ui',
            'trends.panel.branch_service',
            'trends.tools.collect_trends',
            'trends.tools.import_csv',
            'trends.tools.serp_worker',
        ):
            with self.subTest(module=module):
                done = subprocess.run(
                    [sys.executable, '-B', '-m', module, '--help'], cwd=ROOT, capture_output=True, text=True, timeout=60
                )
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_working_data_paths_come_from_trends_paths(self):
        # A module that builds data/ next to its own file would write inside the package.
        for path in (ROOT / 'trends').rglob('*.py'):
            text = path.read_text(encoding='utf-8')
            self.assertNotRegex(text, r"Path\(__file__\)[^\n]*'data", path.relative_to(ROOT).as_posix())

    def test_windows_scripts_start_modules_not_root_files(self):
        for path in (ROOT / 'scripts' / 'windows').iterdir():
            text = path.read_text(encoding='utf-8-sig')
            self.assertNotRegex(text, r"Join-Path \$root '[a-z_]+\.py'\)\s*$", path.name)
            self.assertNotIn('%~dp0' + 'collect_trends.py', text)


if __name__ == '__main__':
    unittest.main()
