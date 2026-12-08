"""Issue #95: the public repository carries no paths of the owner's PC and no personal addresses."""
import re
import unittest

from tests.paths import ROOT
from tests.repo.test_tracked_files import tracked

# AGENTS.md carries the shared agent rules block, copied verbatim from another repository.
SKIP = ('AGENTS.md', 'tests/repo/test_no_personal_data.py')
PERSONAL = [
    (re.compile(r'[A-Za-z]:[\\/]+(coding-agents|captcha|Users)\b', re.I), 'path on the PC'),
    (re.compile(r'[A-Za-z0-9._%+-]+@(gmail|yandex|mail|ukr|outlook|proton)\.[a-z]+', re.I), 'personal e-mail'),
]


class NoPersonalDataTests(unittest.TestCase):
    def test_tracked_text_has_no_pc_paths_or_personal_addresses(self):
        for name in tracked():
            path = ROOT / name
            if name in SKIP or not path.is_file():
                continue
            text = path.read_bytes().decode('utf-8', errors='ignore')
            for pattern, kind in PERSONAL:
                match = pattern.search(text)
                self.assertIsNone(match, f'{name}: {kind} ({match.group(0) if match else ""})')

    def test_recovery_folder_stays_removed(self):
        self.assertFalse((ROOT / 'recovery').exists())
        self.assertFalse(any(name.startswith('recovery/') for name in tracked()))

    def test_patterns_catch_what_they_forbid(self):
        for sample in ('<PC>/earnings', '<PC>/x', '<PC>/someone', 'someone@gmail.com'):
            self.assertTrue(any(p.search(sample) for p, _ in PERSONAL), sample)
        for sample in ('data/queue/trends.sqlite', 'noreply@anthropic.com', 'https://example.com/a:b'):
            self.assertFalse(any(p.search(sample) for p, _ in PERSONAL), sample)


if __name__ == '__main__':
    unittest.main()
