# ADR-0015: A grey node takes the answer of a judged near-duplicate

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, issue #54 («ну давай вектора тоже попробуем как дополнение»; decision to build it recorded on the issue, 2026-12-07)

## Context

Every grey node costs one Jev request (about 490 input tokens). Many grey nodes
are near-duplicates of each other (word order, «free», «app», plurals). On the
Jev-labelled sets of the #55 bench (labelled from the study copy, backup
2026-12-07) a node at bge cosine ≥ 0.95 to a Jev-answered node
of the same root got the same Jev answer in all but one case for «ai video»
(32% of questions saved) and in all cases for the old roots (6% saved). Letting
copied answers serve as neighbours again (chains) joined a group of 466 different
queries and drifted off topic.

## Decision

- The analyst stores each node's embedding in its own table `node_vector`
  (term, model, unit vector as float16 BLOB) and reuses it on later runs; a
  different embedding model's vectors are encoded again. Judge answers given
  before their vector was stored get it encoded at the start of a run, so they
  serve as neighbours too. Search is numpy over
  the root's answers; no vector database or new dependency.
- Before asking the judge, a grey node takes the label of the closest node of
  the same root whose verdict reason is `judge`, if their cosine is ≥ 0.95
  (`analyst/neighbours.py`, `--neighbour`). Its reason is
  `neighbour: <term> (<cosine>)`; `judge_label`, `judge_p`, `judge` are copied.
- Only direct neighbours: verdicts with reason `neighbour…` are never used as
  neighbours. Other roots never count.
- Neighbour verdicts depend on the root description like judge verdicts: a
  changed description forgets them, and a run does not write them if the
  description changed during the run (ADR-0014).
- `python -m analyst similar` lists the closest stored nodes read-only.

## Alternatives

- Ask Jev for every grey node: simplest, 32% more requests on «ai video».
- Chains / clustering of neighbours: drift into large mixed groups.
- A vector database (sqlite-vec, FAISS): not needed at tens of thousands of
  nodes; numpy is already a dependency.
- Neighbours from embedding-decided verdicts (`embed_high`/`embed_low`): those
  are not answers about the topic; left out.

## Consequences

- **Pros:** fewer paid requests; neighbour answers also work without a key or
  after the budget is spent; vectors are not recomputed every hour.
- **Costs:** a Jev mistake is copied to its near-duplicates; about 1.5 KB per
  node in the queue database; the first run after this change encodes and
  stores vectors for all pending nodes.

## Verification

- `tests/analyst/test_neighbours.py` — threshold, same root only, no chains,
  reason names the neighbour, works without a judge, stored vectors reused,
  float16 storage, a changed description forgets neighbour answers, the
  `similar` command reads only.
- `tests/analyst/test_boundaries.py` — `node_vector` is one of the analyst's own tables.
