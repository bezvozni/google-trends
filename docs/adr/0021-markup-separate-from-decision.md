# ADR-0021: Markup separate from the tier decision

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, project thread 07.12 («разметка это основа для решения, а не само решение», «+»); issue #80

## Context

ADR-0012 put everything the analyst produces in one row of `verdict`: the
embedding cosine, Jev's answer and the tier the collector may expand. Facts and
the rule that turns them into a tier are glued together: changing a rule or a
topic description deletes Jev's answers and asks them again, and new facts
(Google results page, CPC, volume; #79) have nowhere to go but more columns of
the analyst's own table.

## Decision

- **Markup** is data: one shared table `mark(term, root, name, value, label,
  detail, source, version, at)`, schema in `mark_store.py` (standard library
  only). One row per (term, root, name), the latest measurement; `root=''` for
  facts that do not depend on a root. Whoever measures a fact writes it: the
  analyst writes `embed`, `overlap`, `jev`, `jev_neighbour`; the SERP/CPC
  collectors write `serp_*`, `cpc`, `volume`, … (source `dataforseo`, version
  `serp-v1`, #79). Raw answers stay in the measurers' own tables.
- A fact is never deleted because a rule or description changed. `version` says
  under what it was measured (for Jev: question version and a hash of the root's
  description), and readers tell stale from current by it.
- **Decision** is a thin rule over marks that sets the tier and the open tier.
  It loads no model and calls no network: `analyst/decide.py` writes
  `decision(term, root, tier, rule, decided_at)` at the end of every analyst
  run; the collector (`tiers.py`) and the open-tier check read only
  `decision`. The first rule,
  `cascade-b`, is the rule of ADR-0012/0017 unchanged; Jev's own current
  answer wins over a neighbour's, both over embeddings. A new rule is measured
  on the Jev-labelled sets before it is switched on.
- The cascade picks nodes to measure from marks (no embedding, or grey without a
  current Jev answer) and writes no tiers (#85). A changed description or question makes answers
  stale and decides again at once, so the collector stops expanding by them.
- The old table `verdict` is not kept (Ars, 07.12: «старое не нужно»; #87): the
  migration (`python -m analyst migrate`, also at the start of every run) moves
  its facts to `mark` and its tiers to `decision`, then drops it. The collector
  never reads it.

## Alternatives

- A typed table per measurer (`embed_mark`, `jev_answer`, `serp_feature`):
  clearer types, but every new feature is a schema change and a reader must
  know every table; rejected for now, a typed view can be added for reading.
- More columns in `verdict`: keeps facts tied to the rule's lifecycle, the
  problem this ADR removes.
- Full history of every measurement: not needed yet; a history table can be
  added without changing `mark`.

## Consequences

- **Pros:** a rule can change and be recomputed in seconds without asking Jev
  again; new measurers add facts without migrations; stale answers stay for
  comparison.
- **Costs:** values are untyped (REAL/TEXT); a wide view is needed to look at
  a query's facts in one row; Jev errors are no longer stored per node (only
  counted per run); a database from before #80 must be migrated by the analyst
  before the collector expands deeper than depth 1 again.

## Verification

- `tests/analyst/test_marks.py` — a run writes its facts to `mark`; waiting and judge errors leave none; a changed description keeps the old Jev answer as a stale fact; old verdicts are copied once without loss; `query_mark` shows one row per query; `trends/db/mark_store.py` uses only the standard library.
- `tests/analyst/test_decide.py` — the rule over marks; the decision of a run; the old table is moved once and dropped; a stale Jev answer does not decide; a new rule needs no new measurements; migration seeds decision from verdict.
- `tests/queue/test_tiers.py` — the collector expands only by `decision`, never by an old `verdict` table.
- `tests/analyst/test_boundaries.py` — the analyst writes only its own tables and the shared `mark`.
