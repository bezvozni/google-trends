"""ADR-0026: the repository guards pass here and catch synthetic violations."""

import tempfile
import unittest
from pathlib import Path

from tests.guards import ROOT, run_guards

# Built from parts, so this file itself holds no matching text.
SECRET = 'gh' + 'p_' + 'A' * 36
PORT = '1888' + '9'
RETIRED = 'session' + '_provider'


def rules_in(files):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        return {violation.rule for violation in run_guards(root)}


class GuardTests(unittest.TestCase):
    def test_the_repository_passes(self):
        found = run_guards(ROOT)
        self.assertEqual([], [violation.format() for violation in found])

    def test_a_test_outside_tests_is_caught(self):
        self.assertEqual({'stray_test_file'}, rules_in({'trends/test_x.py': '', 'test_ui.cjs': ''}))
        self.assertEqual(set(), rules_in({'tests/queue/test_x.py': '', 'tests/branches/test_ui.cjs': ''}))

    def test_secrets_are_caught_anywhere(self):
        self.assertEqual({'secret_github_token'}, rules_in({'tests/test_x.py': f'TOKEN = "{SECRET}"\n'}))
        self.assertEqual(
            {'secret_proxy_credentials'},
            rules_in({'trends/a.py': 'URL = "http://user:pw@proxy.example.net:8080"\n'}),
        )
        self.assertEqual(set(), rules_in({'trends/a.py': 'URL = "http://user:pw@127.0.0.1:8080"\n'}))

    def test_the_retired_hub_path_is_caught_in_code_only(self):
        code = f'import {RETIRED}\nPORT = {PORT}\n'
        self.assertEqual({RETIRED, 'direct_vpn_hub'}, rules_in({'trends/a.py': code}))
        self.assertEqual(set(), rules_in({'docs/history.md': code, 'tests/gateway/test_x.py': code}))


if __name__ == '__main__':
    unittest.main()
