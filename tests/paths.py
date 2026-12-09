"""Paths shared by the tests: the repository root and the fixture folders.

Tests never reach outside the repository: no D:/ paths, no network, no secrets.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / 'tests'
FIXTURES = TESTS / 'fixtures'


def fixture(area, name):
    """A committed test input, ``tests/fixtures/<area>/<name>``."""
    return FIXTURES / area / name
