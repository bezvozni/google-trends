# ADR-0024: The queue schema lives in one module with numbered migrations

- **Status:** Proposed
- **Date:** 2026-12-08
- **Decided by:** Ars, project thread 08.12.2026 (plan «привести репозиторий к публикации», step R3); [issue #98](https://github.com/bezvozni/google-trends/issues/98), part of [#73](https://github.com/bezvozni/google-trends/issues/73). Accepted when Ars merges the PR.

## Context

Nine modules created their own tables, indexes, triggers and the `query_mark` view in `initialize`/`prepare` functions that ran on every connection: the worker, the graph, weights, related queries, claims, worker slots, branch policy, SERP checks and marks. Two of them made their own "first run" backup. Nothing recorded which shape a database had, so every change had to be written as an idempotent patch over every earlier shape, and the VPN Hub's tables (`hub_busy_route`, `route_health`, per-route rows in `route_pause`) stayed forever.

## Decision

- `trends/db/schema.py` holds every table, index, trigger and view of the queue database.
- `PRAGMA user_version` is the schema version. `MIGRATIONS` is an ordered list; `migrate(db)` runs the missing ones in one `BEGIN IMMEDIATE` transaction and sets the version, so a database is never half migrated and two processes starting together migrate once.
- Migration 1 is the baseline: idempotent statements that bring an empty file and any database made before R3 to the same schema (it carries the earlier one-off backfills under their old flags). Migration 2 drops the Hub tables and per-route pauses; the gateway's `gateway` and `gateway:w<N>` pauses stay.
- A shipped migration is never edited; a change is a new migration at the end.
- Before migrating an existing database, `backup(path)` makes one online copy (committed WAL included, integrity checked) in `backups/before-schema-<N>-<ns>.sqlite`. The worker's `connect`, the panel's start and the SERP checks (`serp_worker`) use it.
- The analyst's tables stay in `analyst/schema.py` (separate, swappable module, ADR-0012). It gets the shared `mark` table and `query_mark` view through `schema.ensure_mark` and creates no queue table.
- The maintenance-pause triggers are runtime state, not schema: `query_store.write_pause` still adds and drops them.
- ADR-0005's counter triggers and index are now created by migration 1 instead of `branch_policy.ensure_graph_version`.

## Alternatives

- **Keep `initialize` per module.** Rejected: the schema stays scattered, and its version stays unknown.
- **A migration library (Alembic, yoyo).** Rejected: a new dependency and an ORM model for ~20 tables of plain SQLite; a list of functions and `user_version` do the same.
- **Keep the Hub tables "with their data".** Rejected (#73): nothing reads them since the gateway migration (#1).

## Consequences

- **Pros:** one place to read the schema; a version per database; a failed migration leaves the database as it was; no repeated backfills on each start.
- **Costs:** the first start after the update copies the database once (`data/queue/backups/`); the Hub-era rows are gone (they stay in that copy).

## Verification

- `tests/queue/test_schema.py` — new file at the latest version with every table, trigger, index and view; an old database is backed up and migrated without losing data; only missing migrations run; a failed migration rolls back; parallel starts migrate once; the analyst gets only `mark`.
- `tests/analyst/test_boundaries.py` — the analyst creates only its own tables.
