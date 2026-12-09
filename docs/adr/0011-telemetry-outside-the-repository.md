# ADR-0011: Observing the collection lives outside this repository

- **Status:** Superseded in part by [ADR-0022](0022-opentelemetry-in-the-worker.md): the worker reports itself through OpenTelemetry (issue #78); the panel block, the `turn` table and the old monitor stay removed
- **Date:** 2026-12-07
- **Decided by:** Ars, 07.12.2026: «о том что происходит с сам сборщиком там не надо отображать для этого будет отдельная телеметрия», «мы можем сейчас просто снести всё что связано с телеметрией вообще в репозитории?» → «оба»; [issue #44](https://github.com/bezvozni/google-trends/issues/44). Accepted when Ars merges the PR. Supersedes [ADR-0009](0009-panel-turns-per-slot.md) and the panel parts of [ADR-0010](0010-gateway-outcomes-and-its-pauses.md).

## Context

The repository observed its own collector in two ways:

1. The panel on 8766 had a «Состояние сбора» block: a traffic light, «Сейчас» per worker slot, a feed of turns, progress and failed share. It was computed by `collection_health.py` and `collection_live.py` from the queue database, `worker.log` and a `turn` table written by every worker on every turn (ADR-0009).
2. The worker and the one-off collector sent stages, counters and waits to the shared monitor through the shared monitor kit (`track.py`, outside this repository) (`report()`, `start_reporting()`, `waiting()`, `telemetry.py`). Tests used an offline stand-in, `tests/queue/monitor_stub.py`.

Both grew with every change to the worker: issues #25, #33, #40 and #42 were mostly about keeping them right. Ars decided that observing the collector belongs to a separate telemetry outside this repository.

## Decision

- This repository has no code that observes the collector. It has no panel block for the collector's state, no `/api/collection*`, no `turn` table writes and no sends to the shared monitor. The SDK, its stub and the `observe` hooks of `trends_api.py` are gone too.
- What stays:
  - the panel's data summary (nodes, links, growth per hour and day) and branch control;
  - the `worker` table (the heartbeat branch deletion and the branch policy need);
  - `worker.log` as the worker's own journal;
  - `gateway-cases.jsonl` as the record of pages for the gateway's issues (ADR-0010);
  - `queue_worker.py --status` as a one-off status print;
  - `recovery/` as history.
- External telemetry may read the queue database read-only, `worker.log` and `gateway-cases.jsonl`. It must not need code in this repository.
- The shared `web-monitors/kit` is not changed here.

## Alternatives

- **Keep the monitor sends, remove only the panel block.** Rejected by Ars («оба»).
- **Move the panel block to another repository as is.** Not done now. It would carry the `turn` table writes with it, and the external telemetry is to be designed separately.

## Consequences

- **Pros:**
  - The worker loop is shorter, with no extra writes per turn.
  - Changes to the worker no longer need panel changes.
  - CI no longer needs a monitor stub.
- **Costs:**
  - Until the external telemetry exists, the collector's state is seen only in `worker.log`, `--status` and the database.
  - Existing databases keep a `turn` table that nothing writes or reads any more. It is left in place, so a worker of the previous version running during an update does not fail; it can be dropped by hand (`DROP TABLE turn`).

## Verification

- `tests/repo/test_no_telemetry.py`:
  - no product code names the shared monitor, a reporter, the collection panel or the `turn` table;
  - the removed files stay removed;
  - worker tables are only `worker`.
