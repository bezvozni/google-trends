"""Issue #5: scheduled tasks start their module through trends.launch with the data folder set."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.paths import ROOT

WINDOWS = ROOT / 'scripts' / 'windows'
PROBE = '''
import json, os, sys
from trends import paths
print(json.dumps({"env": os.environ.get("TRENDS_DATA_DIR"), "data": str(paths.DATA),
                  "argv": sys.argv, "name": __name__}))
'''


class LaunchTests(unittest.TestCase):
    def run_launch(self, *args, extra_path):
        env = dict(os.environ)
        env.pop('TRENDS_DATA_DIR', None)
        env.pop('TRENDS_DB', None)
        env['PYTHONPATH'] = os.pathsep.join([str(extra_path), str(ROOT)])
        return subprocess.run(
            [sys.executable, '-B', '-m', 'trends.launch', *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_module_and_its_children_see_the_data_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'probe_module.py').write_text(PROBE, encoding='utf-8')
            data = Path(tmp) / 'google-trends.data'
            done = self.run_launch('--data', str(data), 'probe_module', '--port', '8766', extra_path=tmp)
            self.assertEqual(done.returncode, 0, done.stderr)
            seen = json.loads(done.stdout)
            self.assertEqual(seen['env'], str(data.resolve()))
            self.assertEqual(seen['data'], str(data.resolve()))
            self.assertEqual(seen['argv'][1:], ['--port', '8766'])
            self.assertEqual(seen['name'], '__main__')
            self.assertTrue(data.is_dir())

    def test_data_is_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            done = self.run_launch('probe_module', extra_path=tmp)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('--data', done.stderr)


class InstallerTests(unittest.TestCase):
    """The installers are checked as text (no Windows needed)."""

    def check(self, name, module):
        text = (WINDOWS / name).read_text(encoding='utf-8-sig')
        self.assertIn('[string]$DataDir', text)
        self.assertIn(f'-m trends.launch --data `"$DataDir`" {module}', text)
        # Without -DataDir the task keeps its earlier action (data\\ inside the copy).
        self.assertIn(f'-m {module}', text)

    def test_queue_installer_takes_a_data_folder(self):
        self.check('install_queue.ps1', 'trends.collector.queue_supervisor')

    def test_branch_installer_takes_a_data_folder(self):
        self.check('install_branch_ui.ps1', 'trends.panel.branch_service')


if __name__ == '__main__':
    unittest.main()
