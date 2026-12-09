"""Issue #95: the public repository carries no paths of the owner's PC and no personal addresses."""

import re
import unittest

from tests.paths import ROOT
from tests.repo.test_tracked_files import tracked

SKIP = ('tests/repo/test_no_personal_data.py',)
# AGENTS.md carries the shared agent rules block, copied verbatim from another repository:
# only the text around it is this repository's own.
SHARED_BLOCK = re.compile(r'<!-- carousel-core-rules .*?<!-- /carousel-core-rules -->', re.S)
PERSONAL = [
    (re.compile(r'[A-Za-z]:[\\/]+(coding-agents|captcha|Users)\b', re.I), 'path on the PC'),
    (re.compile(r'[A-Za-z0-9._%+-]+@(gmail|yandex|mail|ukr|outlook|proton)\.[a-z]+', re.I), 'personal e-mail'),
]
PRIVATE_PROJECT = (re.compile(r'github\.com/users/[^/\s]+/projects/'), 'private GitHub Project')


class NoPersonalDataTests(unittest.TestCase):
    def test_tracked_text_has_no_pc_paths_or_personal_addresses(self):
        for name in tracked():
            path = ROOT / name
            if name in SKIP or not path.is_file():
                continue
            text = SHARED_BLOCK.sub('', path.read_bytes().decode('utf-8', errors='ignore'))
            for pattern, kind in PERSONAL + [PRIVATE_PROJECT]:
                match = pattern.search(text)
                self.assertIsNone(match, f'{name}: {kind} ({match.group(0) if match else ""})')

    def test_recovery_folder_stays_untracked(self):
        # recovery/ may exist on the PC with private files; .gitignore keeps it out of Git.
        self.assertFalse(any(name.startswith('recovery/') for name in tracked()))
        self.assertIn('recovery/', (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines())

    def test_patterns_catch_what_they_forbid(self):
        for sample in ('X:\\coding-agents\\x', 'x:/coding-agents/x', 'C:/Users/someone', 'someone@gmail.com'):
            self.assertTrue(any(p.search(sample) for p, _ in PERSONAL), sample)
        for sample in ('data/queue/trends.sqlite', 'noreply@anthropic.com', 'https://example.com/a:b'):
            self.assertFalse(any(p.search(sample) for p, _ in PERSONAL), sample)


if __name__ == '__main__':
    unittest.main()
