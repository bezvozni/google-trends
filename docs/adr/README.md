# Architecture Decision Records (ADR)

Consequential decisions of this repository, in [MADR](https://adr.github.io/madr/) form, each tied to the tests that enforce it. Carousel core rules, `bezvozni/agentic-carousel` `protocols/CORE_RULES.md`.

## Index

| ID | Status | Decision | Verification |
|---|---|---|---|
| [ADR-0001](0001-network-only-through-request-gateway.md) | Accepted | Network only through the Request Gateway; direct only with an explicit `--transport direct` | `tests/gateway/test_gateway.py`, `tests/collector/test_collect_trends.py` |
| [ADR-0002](0002-no-state-or-secrets-in-repository.md) | Accepted | No state, databases, secrets or logs in the repository | `tests/repo/test_tracked_files.py` |
| [ADR-0003](0003-rate-limiting-by-gateway-pause.md) | Superseded by ADR-0007 | Gateway replaces sessions; global pause ≥300 s after a limit, 60 s when unavailable; collector cooldown ≥300 s | `tests/queue/test_queue_worker.py`, `tests/gateway/test_gateway.py` |
| [ADR-0004](0004-browser-csv-import-rules.md) | Accepted | Browser CSV import: weekly 0–100, matching query order, no `<1` guesses, partial week excluded | `tests/collector/test_import_csv.py` |
| [ADR-0005](0005-graph-change-counter-for-reachable-cache.md) | Accepted | Triggers bump a graph change counter; `reachable()` is cached per file and counter | `tests/branches/test_branch_stats.py` |
| [ADR-0006](0006-task-claims-with-owner-and-lease.md) | Proposed; timeline query claims superseded by ADR-0016 | Tasks are claimed with owner and 30-min lease before Google is asked; recovery only of own/expired claims; writes via `BEGIN IMMEDIATE`, `busy_timeout` 30 s | `tests/queue/test_claims.py` |
| [ADR-0007](0007-gateway-pauses-and-keys-for-worker-slots.md) | Accepted; pauses after a limit superseded by ADR-0010 | Global gateway pause written by maximum (≥300 s after a limit, 60 s unavailable); `pool_busy` pauses only its slot 20–30 s; one key per slot, rotated only when the session is at fault | `tests/gateway/test_gateway.py`, `tests/queue/test_maintenance.py` |
| [ADR-0008](0008-worker-slots-and-supervisor.md) | Proposed | N workers in slot locks (slot 0 keeps `worker.lock`), N from setting `worker_slots` (1..8), worker table for every live worker, supervisor keeps N | `tests/queue/test_worker_slots.py` |
| [ADR-0009](0009-panel-turns-per-slot.md) | Superseded by ADR-0011 | Panel per worker slot: `turn` table per turn, saved rows tied to the turn's terms, slot states, per-slot failed share and slot_down light | — (removed with the panel block) |
| [ADR-0010](0010-gateway-outcomes-and-its-pauses.md) | Proposed | Client follows the gateway's outcomes (D-135): unavailable waits `retry_after` (rate_limited: same figure for all slots, no own minimum), failed 502 retries the task in 60 s × 2^n up to 24 h; no own protection recognition, unexpected pages recorded for the gateway; `replaced` restarts the token chain | `tests/gateway/test_gateway.py`, `tests/queue/test_google_response.py` |
| [ADR-0011](0011-telemetry-outside-the-repository.md) | Proposed | Observing the collection lives outside this repository: no panel block for the collector, no `turn` table, no sends to the shared monitor; the data summary, branch control, `worker` table, `worker.log` and `gateway-cases.jsonl` stay | `tests/repo/test_no_telemetry.py` |
| [ADR-0012](0012-decisions-separate-from-execution.md) | Proposed | Topic decisions in `analyst/` (own requirements and venv, own tables `verdict`/`analyst_state`); the collector never imports it; cascade B: bge-base 0.55/0.70, grey zone to Jev under a spending cap | `tests/analyst/test_boundaries.py`, `tests/analyst/test_cascade.py` |
| [ADR-0013](0013-collector-expands-only-open-tiers.md) | Proposed | Suggestions and related queries only for depth 0-1 and nodes whose `verdict` tier ≤ `analyst_state.open_tier`; without `verdict` only depth 0-1; the analyst opens the next tier when the open ones are exhausted | `tests/queue/test_tiers.py`, `tests/analyst/test_open_tier.py` |
| [ADR-0014](0014-root-topic-descriptions.md) | Proposed | Each root has a general topic description in the analyst's `root_topic`, put into the Jev question; a changed description re-asks that root's judge verdicts; the root cloud is depth 1 | `tests/analyst/test_cascade.py`, `tests/analyst/test_boundaries.py` |
| [ADR-0015](0015-judged-neighbour-reuse.md) | Proposed | A grey node takes the answer of a Jev-judged node of the same root at bge cosine ≥ 0.95, direct neighbours only; node vectors are stored float16 in `node_vector` | `tests/analyst/test_neighbours.py`, `tests/analyst/test_boundaries.py` |
| [ADR-0016](0016-turns-only-weights-and-suggestions.md) | Proposed | A worker turn is `weights.step` (comparison, timeline, weights, related queries) or `graph_queue.step` (suggestions); no single-term timeline or related step; tests of shared behaviour run through these turns | `tests/queue/test_queue_worker.py`, `tests/gateway/test_gateway.py` |
| [ADR-0017](0017-grey-zone-bound-and-place-in-question.md) | Proposed | Grey-zone lower bound 0.40 (was 0.55, ADR-0012); embedding verdicts in the new grey zone are asked again; the Jev question names the query's parent and siblings; a new question version re-asks Jev answers; neighbours pass on only yes/adjacent (ADR-0015) | `tests/analyst/test_grey_bound.py`, `tests/analyst/test_cascade.py` |
| [ADR-0018](0018-google-refusal-page-pauses-not-charges.md) | Proposed | A Google 403/429 page is a refusal: no attempt spent, key rotated, every slot pauses 60 s × 2^n up to 30 min, a saved turn resets n; supersedes ADR-0010 on pauses after a page | `tests/queue/test_google_block.py`, `tests/gateway/test_gateway.py` |
| [ADR-0019](0019-own-pace-and-one-warmup-per-key.md) | Proposed | A turn that asked Google starts the next at least `TRENDS_TURN_INTERVAL` (20 s) later, per slot; the warmup page is loaded once per sticky gateway key; supersedes ADR-0010 on «no pause of our own» | `tests/queue/test_pace.py`, `tests/collector/test_warmup.py`, `tests/gateway/test_gateway.py` |

## Rules

1. A new ADR starts from [0000-template.md](0000-template.md) as `NNNN-short-title.md` and gets a row above.
2. An accepted ADR is not rewritten. A changed decision is a new ADR marked `Supersedes ADR-XXXX`; the old one becomes `Superseded by ADR-YYYY`.
3. `## Verification` names, in backticks, the tests or checks that fail when the decision is broken. An ADR without one stays `Proposed`. CI (`.github/scripts/check_adr.py`) fails when an ADR is missing from this index or names a file that does not exist.
