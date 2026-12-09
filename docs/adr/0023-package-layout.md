# ADR-0023: Product code lives in the `trends` package

- **Status:** Proposed
- **Date:** 2026-12-08
- **Decided by:** Ars, project thread 08.12.2026 (plan «привести репозиторий к публикации», step R1); [issue #93](https://github.com/bezvozni/google-trends/issues/93). Accepted when Ars merges the PR.

## Context

The collector grew as 24 modules side by side in the repository root, next to the panel's HTML, JavaScript and icons, the Windows scripts and the documents. Nothing showed which module belongs to the database, the Google client, the collector loop or the panel, and every new file landed in the root. The analyst (ADR-0012) already lives in its own package.

## Decision

- Product code is the package `trends/`, by area:
  - `trends/db/` — queue tables, claims, marks, SERP observations, tiers, branch policy;
  - `trends/google/` — Request Gateway client, response checks, the Explore client;
  - `trends/collector/` — the queue worker, its turn steps, worker slots, supervisor, telemetry;
  - `trends/panel/` — the local branch panel; its HTML, JavaScript and icons in `trends/panel/static/`;
  - `trends/tools/` — one-off collection, browser CSV import, SERP checks;
  - `trends/paths.py` — the repository folder and its `data/` folder.
- Programs start as modules from the repository folder: `python -m trends.collector.queue_supervisor`, `python -m trends.panel.branch_service` and so on. Windows scripts live in `scripts/windows/` and start those modules.
- No Python module in the repository root. `analyst/` stays a separate package with its own dependencies; it may import `trends.db.mark_store` (standard library only), and `trends` never imports `analyst` (ADR-0012).
- `pyproject.toml` holds the project metadata and the ruff settings; CI runs ruff on every PR.

## Alternatives

- **`src/` layout.** Rejected for now: the analyst's own virtual environment and the PC's scheduled tasks run from the repository folder, and a `src/` layout would need an install step in both.
- **Keep the flat root and only add folders for new code.** Rejected: the root stays unreadable and the boundaries stay implicit.
- **Rename the modules while moving them.** Deferred: this step only moves files, so the diff can be checked line by line; names change in the later steps that rework each area.

## Consequences

- **Pros:** each area has one folder; imports name the area; the root holds only documents and configuration.
- **Costs:** the PC copy must re-register its scheduled tasks once (`scripts/windows/install_queue.ps1`, `scripts/windows/install_branch_ui.ps1`); commands in older notes that run `queue_worker.py` directly no longer work.

## Verification

- `tests/repo/test_layout.py` — no module in the root, every area is a package, panel assets in the static folder, entry points start with `-m`, Windows scripts start modules.
- `tests/analyst/test_boundaries.py` — the `trends` package never imports `analyst`.
- `.github/workflows/ci.yml` — ruff runs on every PR (the workflow was tests.yml until ADR-0026).
