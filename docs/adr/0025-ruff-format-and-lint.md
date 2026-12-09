# ADR-0025: One formatter and one lint rule set for all Python code

- **Status:** Proposed
- **Date:** 2026-12-08
- **Decided by:** Ars, project thread 08.12.2026 (plan «привести репозиторий к публикации», step R8); [issue #104](https://github.com/bezvozni/google-trends/issues/104). Accepted when Ars merges the PR.

## Context

The code was written by many agent sessions in different manners: several statements per line with `;` and `:`, SQL strings of 200–340 characters on one line, unsorted imports, `%` formatting next to f-strings. ADR-0023 added ruff with only syntax errors and pyflakes (E9, F).

## Decision

- `ruff format` formats all Python code; line length 120; quotes stay as written (`quote-style = "preserve"`), so the format step changes layout, not strings.
- `ruff check` runs pycodestyle (E, W), pyflakes (F), bugbear (B), pyupgrade (UP) and isort (I).
- CI runs `ruff check .` and `ruff format --check .` on every PR. ruff is pinned in the workflow (`ruff==0.17.6`), not in the runtime requirements.
- A file may ignore a single code with a reason, never a whole rule family.

## Alternatives

- **Black + isort + flake8.** Rejected: three tools for what ruff does alone, and ruff is already in CI.
- **Lint only, no formatter.** Rejected: layout keeps drifting with each session.
- **Double quotes everywhere (ruff default).** Rejected for now: it would rewrite thousands of string literals, mostly SQL, and hide real changes in the same diff.

## Consequences

- **Pros:** one layout; imports sorted the same way; bugbear catches late-binding closures and similar mistakes.
- **Costs:** one large formatting diff; open branches started before it need `ruff format` after merging main.

## Verification

- `tests/repo/test_code_style.py` — the rule set is not weakened, CI runs both checks, and the code is formatted and clean where ruff is installed.
- `.github/workflows/ci.yml` — `ruff check .` and `ruff format --check .` on every PR (the workflow was tests.yml and the pin lived there until ADR-0026; now the pin is the `dev` extra in `pyproject.toml`).
