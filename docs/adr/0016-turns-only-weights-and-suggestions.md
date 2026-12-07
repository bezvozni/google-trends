# ADR-0016: A worker turn is a comparison or a suggestion; no single-term timeline or related steps

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, decision card in the thread «Отрефакторить код сборщика» (07.12: «Да, отдельным PR»), issue #61. Becomes Accepted when Ars merges the PR.

## Context

The worker loop (`queue_worker.main`) calls only `weights.step` and
`graph_queue.step`. One `weights.step` asks Google for a comparison of up to
five terms and, on the same sticky gateway key, their related queries; it saves
the weights, every term's timeline (`batch`, `series`) and marks the query
`done`. `graph_queue.step` asks for suggestions.

Two older single-term steps were still in the code and in about forty tests,
but no turn called them: `queue_worker.step` (one timeline per query, with
`fetch`, `claim_query`, `finish_query`, `LostClaim`) and `related_queue.step`
(one related-queries request, with `fetch`, `next_job`, `_run`). Tests of the
gateway's pauses, keys and outcomes ran through them, so they checked code the
live worker never runs, and a reader could take them for live paths.

## Decision

- A worker turn is `weights.step` (comparison, timeline, weights, related
  queries) or `graph_queue.step` (suggestions). There is no single-term
  timeline step and no separate related-queries step.
- The removed functions are not brought back. A new kind of Google request is
  added as its own turn in `main()`, with tests through that turn.
- Tests of shared behaviour (gateway pauses, key rotation, outcomes,
  maintenance, branch policy, claims) run through the live turns.
- The schema stays: `query.state`, `attempts`, `ready_at`, `owner`,
  `lease_until` and `related_job.state` keep their data.
  `recover_interrupted` still returns `running` rows left by older versions.
- ADR-0006's claim of single timeline queries (`state='running'` with owner and
  lease) has no user any more; its claims for comparisons, related queries and
  suggestions stay.

## Alternatives

- **Keep the single-term steps as a fallback.** Nothing calls them, so they
  would drift from the live path without anyone noticing; a fallback can be
  written when a need appears.
- **Keep them only for tests.** Tests would then check code that never runs
  instead of the turns that do.

## Consequences

- **Pros:** one path to Google per kind of data; tests check what runs; about
  160 lines less code.
- **Costs:** the gateway tests depend on the fixture answering Explore with one
  `RELATED_QUERIES` widget per keyword, as Google does.

## Verification

- `tests/queue/test_queue_worker.py` — `LiveLoopTests` fails if a removed function name comes back (it does not catch a single-term step under a new name; review does).
- `tests/gateway/test_gateway.py` — `QueueTests` run the gateway outcomes through the comparison and suggestion turns.
