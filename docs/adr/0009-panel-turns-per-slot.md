# ADR-0009: The panel reads each slot's turns from a `turn` table and ties saved rows to the turn's terms

- **Status:** Superseded by [ADR-0011](0011-telemetry-outside-the-repository.md): the panel block, its API and the `turn` table are removed (issue #44)
- **Date:** 2026-12-07
- **Decided by:** Ars, plan in issue #28 ("подготовь систему к выходу в многопоток"); issue #33. Accepted when Ars merges the PR.

## Context

The panel (issue #25) built its feed and «Сейчас» from slot 0's `worker.log`. It credited a turn with every row saved inside the turn's time window. With N workers (ADR-0008), turns of different slots overlap in time, so the time window would credit one turn with another slot's series, related queries and new nodes. The traffic light and the failed share also saw one worker only.

## Decision

- **Turn table.** Each worker writes one row per turn: `turn(id, slot, number, pid, started, ended, phase, terms, wait, reason)`. `terms` is the JSON list of every term the turn reported on (`report()` collects them). The worker prunes rows older than two days.
- **Attribution.** A finished turn's rows are those timed inside the turn **and** about its own terms: a batch, comparison or related response for one of them, a new node whose parent is one of them, a query of them that finished. Claims (ADR-0006) keep two slots off one term, so the sets do not overlap.
- **Turn under way.** Its terms are the slot owner's live claims and its `running` query (`owner = 'w<slot>'`).
- **Per slot.** `/api/collection/live` returns `slots`: the state of each configured slot (turn, waiting, between, stopped, silent, absent), with the slot's own `gateway:w<slot>` pause (pool_busy, ADR-0007), and one feed of all slots' turns, each with its slot. `now` stays slot 0 for older pages. `/api/collection` returns `slots` with liveness, attempts, failed share and pause per slot.
- **Traffic light.** Red when no slot answers. Yellow `slot_down` when some configured slot is stopped, silent or never started.
- **Stuck running.** A claimed `running` query is stuck only when its lease has run out.
- **Fallback.** A database without turn rows, from a worker of an older version, is read from slot 0's log as before.

## Alternatives

- **One log per slot, time windows per slot.** Windows of different slots still overlap on the shared tables. Rejected.
- **An owner column on every saved row.** This changes the schema of `batch`, `comparison`, `related_response` and `query` and their writers. Terms already identify the work. Rejected.

## Consequences

- **Pros:**
  - Parallel turns do not mix.
  - Every slot is visible.
  - The panel needs no log parsing once workers write turns.
- **Costs:**
  - One small write per turn, at start, end and wait.
  - A turn that saves rows about a term it never reported is not credited with them.
  - The feed is kept for two days.

## Verification

The checks were removed with the panel block ([ADR-0011](0011-telemetry-outside-the-repository.md), issue #44). They were tests/branches/test_collection_slots.py, tests/branches/test_live_js.cjs and tests/branches/test_collection_js.cjs; the files are in the Git history.

What they checked:

- test_collection_slots.py:
  - two slots with overlapping turns keep their own rows;
  - a turn under way counts only its own terms;
  - per-slot states and pauses;
  - per-slot failed share;
  - yellow when one slot is down, red when all are;
  - stuck only after the lease;
  - the worker records terms and waits, and prunes old turns.
- test_live_js.cjs and test_collection_js.cjs: the page renders one line per slot, the slot in the feed and the per-slot share.
