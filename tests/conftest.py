"""Test session setup: temporary folders inside the checkout and the database guard (ADR-0026).

Runs before any test module is imported, so no test reaches the working database: TRENDS_DB and
TRENDS_DATA_DIR are dropped (tests/__init__.py), temporary files go to data/tmp/tests, and the
guard refuses a sqlite connection outside the test folders or one another test already opened.
"""

import os
import tempfile
from pathlib import Path

import pytest

from tests.database_guard import DatabaseGuard

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPORARY = REPO_ROOT / 'data' / 'tmp' / 'tests'
TEMPORARY.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(TEMPORARY)
os.environ['TMPDIR'] = str(TEMPORARY)

GUARD = DatabaseGuard([TEMPORARY])
GUARD.install()


@pytest.fixture(autouse=True)
def own_databases(request):
    """Each test may open only databases no other test opened."""
    GUARD.current = request.node.nodeid
    yield
    GUARD.current = None
