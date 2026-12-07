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
- The analyst opens the next tier when no node of the open tiers (or depth 0-1)
  has pending suggestions or related queries. It never closes a tier; that is a
  manual change of `analyst_state.open_tier`.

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
  related job that never succeeds keeps its tier from being exhausted.

## Verification

- `tests/queue/test_tiers.py` — without the analyst only depth 0-1 expand; main open by default; lower after opening; grey and unjudged wait; `enqueue` keeps every node.
- `tests/analyst/test_open_tier.py` — the next tier opens only when the open ones are exhausted, never beyond the last tier, never closes.
