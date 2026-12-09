"""Tests open only their own new databases; the live queue database is never opened.

Same guard as bezvozni/fl-curiosity ``tests/database_guard.py`` (ADR-0004 there), installed by
``tests/conftest.py`` (ADR-0026 here). It hooks ``sqlite3.connect`` through ``sys.addaudithook``,
so it sees every connection the test process opens, whatever module opens it. A subprocess
started by a test has no hook: such tests pass a database path of their own in its environment.
"""

import sys
from pathlib import Path
from urllib.parse import unquote


class DatabaseGuard:
    def __init__(self, allowed):
        self.allowed = [Path(path).resolve() for path in allowed]
        self.current = None
        self.owners = {}

    def check(self, database):
        if self.current is None:
            return
        value = str(database)
        if value in (':memory:', ''):
            return
        if value.startswith('file:'):
            value, _, query = value[5:].partition('?')
            value = unquote(value)
            # A named in-memory database (file:x?mode=memory&cache=shared) is no file at all.
            if value.startswith(':memory:') or 'mode=memory' in query.split('&'):
                return
            # file:///D:/x and file:/D:/x both name the Windows path D:/x.
            if value.lstrip('/')[1:2] == ':':
                value = value.lstrip('/')
        path = Path(value).resolve()
        if not any(path.is_relative_to(root) for root in self.allowed):
            raise RuntimeError(f'test opened a database outside test folders: {path}')
        # The same test may reopen its database; another test may not inherit it.
        if self.owners.setdefault(path, self.current) != self.current:
            raise RuntimeError(f"test reused another test's database: {path}")

    def install(self):
        def hook(event, arguments):
            if event == 'sqlite3.connect':
                self.check(arguments[0])

        sys.addaudithook(hook)
