"""ADR-0002: no state, databases, secrets or logs are tracked in the repository."""

import re
import subprocess
import unittest

from tests.paths import ROOT

# Paths that are runtime state or secrets wherever they appear.
FORBIDDEN = [
    (r'(^|/)data/', 'runtime data folder'),
    (r'(^|/)state/', 'runtime state folder'),
    (r'(^|/)\.venv/', 'virtual environment'),
    (r'(^|/)__pycache__/|\.py[cod]$', 'Python cache'),
    (r'\.(sqlite3?|db)(-[a-z]+)?$', 'database'),
    (r'\.(log)(\.\d+)?$', 'log'),
    (r'(^|/)\.env(\.(?!example$)[^/]+)?$', 'environment secrets'),
    (r'\.(pem|key|p12|pfx|dpapi)$', 'key or certificate'),
    (r'(^|/)(worker|branch-ui)\.lock$', 'runtime lock'),
    (r'\.(exe|dll|so|zip|tar\.gz|xpi)$', 'binary or archive'),
]
# Text that only appears in credentials.
SECRET = re.compile(
    rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{30,}|\bsk-[A-Za-z0-9]{32,}'
    rb'|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9-]{20,}'
)


def tracked():
    result = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, capture_output=True, check=True)
    return [name for name in result.stdout.decode('utf-8').split('\0') if name]


class TrackedFilesTests(unittest.TestCase):
    def test_no_state_databases_secrets_or_logs_are_tracked(self):
        files = tracked()
        self.assertIn('tests/repo/test_tracked_files.py', files)
        for name in files:
            for pattern, kind in FORBIDDEN:
                self.assertIsNone(re.search(pattern, name), f'{name} is a tracked {kind}')

    def test_tracked_files_carry_no_credentials(self):
        for name in tracked():
            path = ROOT / name
            if path.is_file():
                self.assertIsNone(SECRET.search(path.read_bytes()), f'{name} looks like it holds a credential')

    def test_rules_catch_what_they_forbid(self):
        samples = [
            'data/queue/trends.sqlite',
            'x/trends.sqlite-wal',
            'data/queue/worker.log',
            '.env',
            'deploy/.env.prod',
            'keys/bot.pem',
            'state/session.json',
            'worker.lock',
            'queue.db',
            'a/__pycache__/m.cpython-311.pyc',
            'tool.exe',
        ]
        for sample in samples:
            self.assertTrue(any(re.search(p, sample) for p, _ in FORBIDDEN), sample)
        for allowed in (
            '.env.example',
            'tests/fixtures/collector/api-live-response.json',
            'docs/adr/README.md',
            'database.py',
            'trends/panel/branch_delete.py',
        ):
            self.assertFalse(any(re.search(p, allowed) for p, _ in FORBIDDEN), allowed)
        self.assertIsNone(SECRET.search(b'token=REDACTED password=<hidden>'))


if __name__ == '__main__':
    unittest.main()
