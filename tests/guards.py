"""Repository guards: rules a grep can check, run by tests/repo/test_check_guards.py (ADR-0026).

Taken from bezvozni/fl-curiosity ``tests/guards.py`` (ADR-0004 and ADR-0015 there), keeping the
rules that apply here: every test lives under tests/, no secrets in tracked text, and the retired
VPN Hub path (its session provider module, direct port 18889) stays out of the code (ADR-0001).
Personal data and tracked state files have their own tests in tests/repo/.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {'.git', 'data', 'recovery', 'state', '__pycache__', 'node_modules', '.venv', '.pytest_cache'}
TEXT_SUFFIXES = {'.py', '.js', '.cjs', '.mjs', '.json', '.toml', '.yml', '.yaml', '.ps1', '.md', '.html'}
TEST_SUFFIXES = {'.py', '.js', '.cjs', '.mjs'}

DIRECT_HUB_RE = re.compile(r'\b18889\b')
# Built from parts: tests/gateway/test_gateway.py forbids the bare module name in any test file.
RETIRED_MODULE = 'session' + '_provider'
SESSION_PROVIDER_RE = re.compile(rf'\b{RETIRED_MODULE}\b')
SECRET_PATTERNS = (
    ('private_key', re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----')),
    ('github_token', re.compile(r'\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b')),
    ('aws_access_key', re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ('api_secret_key', re.compile(r'\bsk-(?:proj-|live-|ant-)?[A-Za-z0-9_-]{24,}\b')),
    ('google_api_key', re.compile(r'\bAIza[0-9A-Za-z_-]{35}\b')),
)
PROXY_CREDS_RE = re.compile(r'https?://[^:@/\s"\'<>]+:[^@/\s"\'<>]+@([^:/\s"\'<>]+)')
LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', 'example.com', 'proxy', 'gateway'}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    detail: str

    def format(self):
        place = f'{self.path}:{self.line}' if self.line else self.path
        return f'[{self.rule}] {place}: {self.detail}'


def iter_repo_files(root):
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith('tmp'))
        for name in sorted(files):
            yield Path(dirpath) / name


def run_guards(root=ROOT):
    violations = []
    for path in iter_repo_files(root):
        rel = path.relative_to(root)
        rel_posix = rel.as_posix()
        in_tests = rel.parts[:1] == ('tests',)
        in_fixtures = rel.parts[:2] == ('tests', 'fixtures')

        if not in_tests and path.name.startswith('test_') and path.suffix in TEST_SUFFIXES:
            violations.append(Violation('stray_test_file', rel_posix, 0, 'test files live under tests/'))

        if path.suffix not in TEXT_SUFFIXES:
            continue
        text = path.read_text(encoding='utf-8', errors='replace')
        is_guard_self = rel_posix == 'tests/guards.py'

        for lineno, line in enumerate(text.splitlines(), 1):
            # Code only: the docs and ADRs may tell the history of the retired path.
            if not in_tests and path.suffix not in {'.md', '.html'}:
                if DIRECT_HUB_RE.search(line):
                    violations.append(
                        Violation('direct_vpn_hub', rel_posix, lineno, 'port 18889 is retired; use request-gateway')
                    )
                if SESSION_PROVIDER_RE.search(line):
                    violations.append(
                        Violation(RETIRED_MODULE, rel_posix, lineno, f'{RETIRED_MODULE} is retired (ADR-0001)')
                    )
            if is_guard_self:
                continue
            for name, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    violations.append(Violation(f'secret_{name}', rel_posix, lineno, f'possible {name}'))
            if not in_tests or in_fixtures:
                match = PROXY_CREDS_RE.search(line)
                if match and match.group(1).lower() not in LOOPBACK_HOSTS:
                    violations.append(
                        Violation(
                            'secret_proxy_credentials',
                            rel_posix,
                            lineno,
                            f'credentials in a URL to {match.group(1)}',
                        )
                    )
    return violations


if __name__ == '__main__':
    found = run_guards()
    for violation in found:
        print(violation.format())
    raise SystemExit(1 if found else 0)
