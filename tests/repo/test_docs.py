"""#106: links and paths named in the documentation exist."""

import re
import subprocess
import unittest

from tests.paths import ROOT

LINK = re.compile(r'\]\(([^)\s]+)\)')
# Paths in backticks that name a file or folder of this repository.
NAMED = re.compile(r'`((?:trends|analyst|scripts|docs|tests)/[\w./-]*)`')


def documents():
    tracked = subprocess.run(['git', 'ls-files', '*.md'], cwd=ROOT, capture_output=True, text=True, check=True)
    return [ROOT / name for name in tracked.stdout.splitlines() if not name.startswith(('recovery/', 'manual-api/'))]


class DocsTests(unittest.TestCase):
    def test_relative_links_point_to_existing_files(self):
        broken = []
        for doc in documents():
            for target in LINK.findall(doc.read_text(encoding='utf-8')):
                if re.match(r'^[a-z]+:|^#', target):
                    continue
                path = target.split('#', 1)[0]
                if path and not (doc.parent / path).exists():
                    broken.append(f'{doc.relative_to(ROOT)}: {target}')
        self.assertEqual(broken, [])

    def test_named_repository_paths_exist(self):
        missing = []
        for doc in documents():
            if doc.parent.name == 'adr' or doc.name == 'system-design-2026-10.md':
                continue  # accepted decisions and the historical design keep the paths of their time
            for name in NAMED.findall(doc.read_text(encoding='utf-8')):
                if not (ROOT / name.rstrip('.')).exists():
                    missing.append(f'{doc.relative_to(ROOT)}: {name}')
        self.assertEqual(missing, [])

    def test_the_root_holds_only_the_entry_documents(self):
        root_docs = sorted(p.name for p in documents() if p.parent == ROOT)
        self.assertEqual(root_docs, ['AGENTS.md', 'CLAUDE.md', 'README.md'])


if __name__ == '__main__':
    unittest.main()
