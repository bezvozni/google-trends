# ADR-0006: Queue tasks are claimed with an owner and a lease before Google is asked

- **Status:** Proposed; the claim of single timeline queries is superseded by ADR-0016
- **Date:** 2026-12-07
- **Decided by:** Ars, the plan in issue #28 ("подготовь систему к выходу в многопоток"). Design per the audit in #28 and issue #30. Becomes Accepted when Ars merges this PR.

## Context

Until now the queue had exactly one worker, guarded by `worker.lock`. Several parts depended on that:

- A timeline query was read and then marked running in two separate statements.
- Comparisons, related queries and suggestions were not claimed at all: the planned batch lived in memory for the whole 9–40 s turn.
- `recover_interrupted` reset every `running` row.
- Writes used deferred transactions with the default 5 s timeout.

With two workers, the same term would be sent to Google twice, rows would be duplicated (`batch`, `comparison`, `related_response`), a starting worker would take a live neighbour's task, and read-then-write transactions would fail with `database is locked`.

## Decision

- **Timeline queries** (`query`) — superseded by ADR-0016: no turn asks for a single timeline any more, and `recover_interrupted` only returns `running` rows left by older versions. They were claimed by one guarded `UPDATE … SET state='running', owner=?, lease_until=? WHERE term=? AND state='pending' AND ready_at<=?`. Every final `UPDATE` (done, back to pending, failed) requires `owner=? AND state='running'`. A result whose claim was lost is not written.
- **Comparisons, related queries and suggestions** are claimed in the table `claim(kind, term, owner, lease_until)`, with kinds `weight`, `related` and `discovery`. A claim is taken with one upsert. It succeeds only when the term is free, its lease has expired or the claim is already the owner's.
  - Right after claiming, in the same transaction, the worker checks that the task is still needed and unchanged since planning: no weight yet and the same retry state; no related response yet and the same job; discovery still pending. A term that fails the check leaves the batch.
  - Candidate selection skips terms with another owner's live claim.
  - Claims are released after the result or the retry time is committed.
- **Lease:** `LEASE_SECONDS` = 30 min. This is longer than the 20-min stall watchdog, so a live worker never holds a claim past its lease. An expired claim belongs to a dead worker.
- **Recovery:** `recover_interrupted(owner)` returns only that owner's rows, rows whose lease has expired and rows from before this change (no owner). A live neighbour's work is left alone.
- **Transactions:** connections use `timeout=30` and `PRAGMA busy_timeout=30000`. Writes that read first use `claims.write()`, which starts with `BEGIN IMMEDIATE`. The shared `discovery_priority_tick` counter is advanced with `UPDATE … RETURNING`.
- **Owner id:** `queue_worker.OWNER`, default `w0`. With one worker, every claim is granted and the picks are the same as before. Worker slots (#31) will give each process its own id.

Forbidden:
- reading a task and marking it in separate unguarded statements;
- sending a term to Google without the claim;
- resetting another owner's `running` row while its lease is live.

## Alternatives

- **Owner and lease columns on every task table.** Weight candidates have no row of their own: `weight_retry` exists only after a failure. That would mean a new state on `discovery` and `related_job`, which the panel and health checks count. One claim table covers all three kinds without changing their states.
- **Hold `BEGIN IMMEDIATE` from planning through the claim.** This keeps the write lock for the whole planning query: the reachable-graph CTE takes seconds on the live base. The optimistic claim plus a re-check in the same transaction holds the lock only for the claim.
- **A `UNIQUE(parent, geo, window)` index on `related_response`.** The live base may already contain duplicates, so creating the index could fail. Claims prevent new duplicates at the source.

## Consequences

- **Pros:**
  - N workers can share one database file without double Google requests or duplicate rows.
  - A restart no longer steals a neighbour's task.
  - Writers wait for the lock instead of crashing a turn.
- **Costs:**
  - Two to four extra small writes per turn (claim and release).
  - Every worker must pass its owner id. Two processes with the same id are not separated: #31 must assign distinct slots.

## Verification

- `tests/queue/test_claims.py`: two threads, each with its own connection to one file.
  - Every suggestion, comparison and related query is asked once, with no duplicate `batch`, `comparison` or `related_response` rows and no `database is locked`.
  - A live neighbour's claim survives `recover_interrupted`.
  - A writer waits for the lock instead of failing.
