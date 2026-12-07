# ADR-0012: Decisions separate from execution

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, issue #46 and #47 (card "Где жить модулю разбора" → folder `analyst/`; card "каскад B")

## Context

The collector expands every related query and suggestion, so branches drift
off the root's topic (#46: at depth 3, 83% of nodes share nothing with the
root's cloud). Deciding what is on topic needs embeddings and a paid judge
(TypeSafe Jev). Those bring heavy dependencies (sentence-transformers, torch),
a model download, an API key and spending, none of which the collector should
carry or fail on.

## Decision

- Topic decisions live in `analyst/`, with its own `analyst/requirements.txt`
  and its own venv. The collector never imports `analyst`, and the collector's
  `requirements.lock.txt` carries none of its dependencies.
- The analyst reads the queue database and writes only its own tables,
  `verdict` and `analyst_state`, created by its own migration
  (`analyst/schema.py`). It changes no collector table.
- The collector learns decisions only by reading `verdict` (#48, separate change).
- Cascade B: cosine of bge-base embeddings to the root cloud centroid;
  below 0.55 → lower tier, from 0.70 → main tier; the grey zone goes to Jev
  (yes/adjacent → main, no → lower). Depth 0-1 is always main.
- The Jev key comes only from `TYPESAFE_API_KEY` and is never logged or stored.
  Every run has a spending cap; without a key or past the cap, grey nodes stay
  `grey` and are retried later.

## Alternatives

- Inside the collector: rejected, it would load a model and call a paid API in
  the collection loop and make collection depend on them.
- A separate repository: chosen at first by mistake on the card, then the
  folder was picked; a folder keeps tests and CI shared.
- Local Jev alternatives as the judge (Laya, Von, SemIf): measured in #46,
  5-6× more cascade errors and too slow on this PC.

## Consequences

- **Pros:** the collector stays light and keeps working when the analyst, its
  model or Jev is unavailable; decisions can be recomputed without touching
  collection.
- **Costs:** two environments; decisions lag behind collection until the next
  analyst run; the collector needs #48 to act on them.

## Verification

- `tests/analyst/test_boundaries.py` — the collector does not import `analyst`, its lock has no analyst dependencies, the migration and writes touch only `verdict` and `analyst_state`.
- `tests/analyst/test_cascade.py` — thresholds, judge only for the grey zone, waiting without a key, spending cap, retries, the key never stored.
