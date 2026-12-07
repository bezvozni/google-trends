# ADR-0013: The collector expands only open analyst tiers

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, issue #46 (cut off-topic branches before they reach the queue, «второй сорт», tiers until the cloud is collected) and issue #48

## Context

Expanding every node lets branches drift off the root's topic (#46). The
analyst (ADR-0012) now writes a tier per node in `verdict`. The collector must
act on it without evaluating anything itself and without importing `analyst/`.

## Decision

- Suggestions (`graph_queue.pick`) and related queries (`related_queue.next_job`,
  `related_queue.batch_jobs`) are asked only for nodes that pass `tiers.gate`:
  - depth 0-1 always pass;
  - deeper nodes pass when `verdict` gives them a tier (main = 1, lower = 2) no
    higher than `analyst_state.open_tier` (default 1);
  - a deeper node without a verdict, or `grey` (waiting for the judge), waits.
- **Default without the analyst:** when there is no `verdict` table, only depth
  0-1 expand. The rest of the queue waits for the first analyst run.
- Order inside the open tiers is unchanged. `enqueue()` still stores every node
  and edge, so a later tier can be opened without asking Google again for the
  parents.
- The analyst opens the next tier only after a complete run (no `--limit`,
  budget not spent, judge not switched off) and only when no node the collector
  could still expand holds the open tier. A node holds it while it has
  suggestions or related queries not `done` (`maintenance_pending` included)
  and is at depth 0-1, has no final verdict (no row, or `grey`), or belongs to an
  open tier. Blocked nodes and nodes behind a blocked branch do not count; the
  analyst repeats the collector's reachability condition over `branch_policy`,
  `edge` and `branch_root` without importing it. The final check and the write
  of `open_tier` share one write transaction. It never closes a tier; that is a
  manual change of `analyst_state.open_tier`.
- `verdict` is keyed by `(term, root)`, while the gate and the exhaustion check
  read any row of the term. A term's root can change: `branch_delete.py`
  re-parents kept shared nodes after a branch is deleted, possibly under another
  root or none. Each analyst run therefore first deletes, in one transaction,
  the rows whose node is gone or whose root is no longer the node's current
  root; the node is then judged again for its new root. Until the first run
  after a branch deletion, an old row may still let a node through or hold a tier.

## Conditions of operation

- **Deployment order:** a full analyst run over the live base (with the Jev
  key, after Ars's approval) comes before the collector is updated; then the
  collector; then the regular run.
- **The analyst must run regularly.** Each new generation of children waits for
  a verdict, so without repeated runs collection stalls one generation later.
  `analyst/install_analyst.ps1` registers an hourly scheduled task on the PC
  (same pattern as `install_queue.ps1`; one instance at a time). Each run
  appends its result or error to `data/analyst.log`; a missing key is recorded
  in `analyst_state.judge_key_missing`. A manual run next to the task would pay
  Jev twice for the same grey nodes.

## Alternatives

- Drop off-topic nodes from the queue: rejected, Ars wants them kept as a
  second tier and reviewed when the main one is exhausted.
- Fixed depth limit: rejected in #46; depth does not tell on-topic from
  off-topic.
- Expand nodes without a verdict as before: rejected, it would keep drifting
  whenever the analyst lags.

## Consequences

- **Pros:** expansion stays near the root's cloud; tiers open automatically.
- **Costs:** if the analyst does not run, collection beyond depth 1 stops; a
  related job that never succeeds, or a grey node the judge never answers,
  keeps its tier from being exhausted. Spending is capped per run only.

## Verification

- `tests/queue/test_tiers.py` — without the analyst only depth 0-1 expand; main open by default; lower after opening; grey and unjudged wait; `enqueue` keeps every node.
- `tests/analyst/test_open_tier.py` — the next tier opens only when the open ones are exhausted (unjudged, grey and maintenance-paused nodes hold it; blocked and unreachable ones do not), only after a complete run, never beyond the last tier, never closes; the reachability condition equals the collector's; verdicts of moved or deleted nodes are dropped before the run.
- `tests/analyst/test_schedule.py` — the hourly task runs the analyst from its own venv, one instance at a time, replaces only its own task, logs every run and records a missing key; it never handles the key.
