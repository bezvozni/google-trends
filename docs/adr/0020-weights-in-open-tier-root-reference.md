# ADR-0020: Weights are measured only in the open tier; the reference is the database's own root

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, 07.12.2026, «+» to the independent code review (issue #70: «веса только для открытого яруса и опора от корня»). Accepted when Ars merges the PR. Extends [ADR-0013](0013-collector-expands-only-open-tiers.md) to weights.

## Context

- ADR-0013 lets the collector expand (suggestions, related queries) only nodes of the analyst's open tier, but `weights.next_jobs` measured every reachable node. It takes the newest related children first; one related answer brings up to 50, a comparison measures 4. Comparisons went to nodes the analyst had already put in `lower`.
- `weights.initialize` inserted `vpn` as the reference weight in every database. In an «ai video» database every first try was compared with `vpn`; a long-tail query against it is mostly zero, «below joint resolution», and the try is charged.

## Decision

- `weights.next_jobs` applies `tiers.gate`, the same condition as suggestions and related queries: depth 0–1 always, deeper nodes only with a verdict in the open tier; without the analyst's tables only depth 0–1.
- No hard-coded reference. A new database takes its first root as the reference (value 1) when the first query is enqueued (`branch_delete.ensure_reference`). An existing database keeps its reference; its weights stay on that scale.
- A first try (no attempts yet) is compared on the anchor closest to its parent's measured weight (`weights.parent_target`); without one, on the reference, as before. Retries keep `retry_target`.

## Alternatives

- **Rescale an existing database to its root.** Rewrites every stored weight and its bounds; the parent-based first anchor already removes most zeros. Rejected for now.
- **Keep measuring every node.** Spends the scarce Google budget on queries the analyst cut.
- **Measure only expanded parents.** Children's weights order related queries (`w.value DESC`) inside the open tier; they stay.

## Consequences

- **Pros:** comparisons follow the analyst's tiers; a new topic is measured on its own scale; fewer zero comparisons.
- **Costs:** a deep node waits for its verdict before it gets a weight; tests that compared on `vpn` now insert that reference themselves.

## Verification

- `tests/queue/test_weights_scope.py` — the first root becomes the reference, an existing one is kept; only open-tier nodes are measured; a first try is compared near its parent's weight.
- `tests/branches/test_branch_policy.py` — comparisons skip cut branches and use the parent's anchor.
