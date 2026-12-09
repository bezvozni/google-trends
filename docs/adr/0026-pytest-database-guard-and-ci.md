# ADR-0026: pytest with a database guard, repository guards and one CI workflow

- **Status:** Proposed
- **Date:** 2026-12-09
- **Decided by:** Ars, project thread 09.12.2026 («Ты тесты не хочешь организовать нормально как у нас уже делал какой то репозиторий?»); [issue #6](https://github.com/bezvozni/google-trends/issues/6). Accepted when Ars merges the PR.

## Context

Ars's standard for tests is the one of `bezvozni/fl-curiosity`: its ADR-0004 (every test under
`tests/`, offline CI) and ADR-0015 (pytest, `tests/conftest.py`, `tests/guards.py`, `ci.yml`).
This repository already had `tests/<area>/`, `tests/fixtures/<area>/`, `tests/paths.py` and an
offline suite, but ran it with `unittest discover`, kept no guard against opening a real
database, created 24 temporary folders in the repository root (`TemporaryDirectory(dir=ROOT)`),
had no check for stray test files or secrets, and ran CI as one job on one Python.

## Decision

- **Runner.** Tests run with `python -m pytest` (`[tool.pytest.ini_options]` in
  `pyproject.toml`). The test files stay `unittest.TestCase` classes; pytest runs them as they are.
  pytest and ruff are pinned in the `dev` extra: `pip install -e ".[dev]"`.
- **Session setup.** `tests/conftest.py` puts every temporary file in `data/tmp/tests` (ignored
  by Git) and installs `tests/database_guard.py`: an `sqlite3.connect` audit hook refuses a
  database outside `data/tmp/tests` and a database another test already opened. In-memory and
  `mode=memory` URIs pass. Tests do not pass `dir=ROOT` to temporary folders.
- **Repository guards.** `tests/guards.py` (from fl-curiosity, rules that apply here): a `test_*`
  file outside `tests/`, secret patterns and URL credentials, the retired `session_provider` and
  port 18889 in code. `tests/repo/test_check_guards.py` runs them on the repository and on
  synthetic violations. Personal data and tracked state stay in their own tests in `tests/repo/`.
- **CI.** `.github/workflows/ci.yml` replaces `tests.yml`: push to main, pull requests and manual
  runs; job `quick` (ruff check and format) then job `python-tests` (pytest on Python 3.11 and
  3.13). `adr.yml` and `agent-rules.yml` stay separate, as in fl-curiosity.
- **Fixtures.** `tests/fixtures/README.md` names the origin of every fixture.

## Alternatives

- **Keep unittest discover.** Rejected: no session hooks for the database guard, and it differs
  from the reference repository, so agents switching repositories run different commands.
- **Rewrite tests as pytest functions.** Rejected: a large diff with no gain; pytest runs
  `TestCase` classes.
- **Black and mypy as in fl-curiosity.** Not now: ruff format is the formatter here (ADR-0025),
  and the code has no type hints yet, so mypy would check nothing. A separate issue if wanted.
- **Network-only-in-gateway guard from fl-curiosity.** Not now: here the network is reached from
  several modules (`trends/google`, `trends/tools`, `analyst`), so the rule needs its own
  decision first.

## Consequences

- **Pros:** one command (`python -m pytest`) and one layout in both repositories; a test cannot
  touch the working `trends.sqlite`; no temporary folders in the checkout root; CI runs two
  Python versions and stops early on lint.
- **Costs:** pytest is a development dependency; `python -m unittest` still runs the tests, but
  without the database guard.

## Verification

- `tests/repo/test_database_guard.py` — the guard refuses a database outside the test folders and another test's database, and is installed for the pytest session.
- `tests/repo/test_check_guards.py` — the guards pass on the repository and catch synthetic violations.
- `tests/conftest.py` — temporary folders and the database guard for every test.
- `tests/repo/test_code_style.py` — CI runs ruff; ruff's pin is the `dev` extra.
- `.github/workflows/ci.yml` — lint, then pytest on Python 3.11 and 3.13 on every PR.
