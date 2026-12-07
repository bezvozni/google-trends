# ADR-0017: Lower bound 0.40 and the query's place in the Jev question

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, issue #67 («делай» on the proposal to send borderline queries to Jev instead of dropping them by similarity, 2026-12-07); his rule for «ai video»: better more water than one lost needed query
- **Changes:** ADR-0012 (cascade thresholds: lower bound 0.55 → 0.40); ADR-0015 (only `yes`/`adjacent` answers pass to neighbours)

## Context

ADR-0012 dropped nodes below bge cosine 0.55 to the root cloud without asking
Jev. The first «ai video» run dropped capcut (0.545) and dreamina (0.517) that
way, and Jev said «no» to fresh tool names it does not know (google flow, nano
banana, perchance) when it saw only the query and the topic. On the
Jev-labelled `ai_video_v1` set the bound 0.55 lost 11 of 467 kept queries, 0.40
lost none and sent 18% more nodes to Jev (about $0.004 per 1000 nodes). Asked
with the query's place in the graph, Jev kept google flow, perchance, capcut and
dreamina and still said «no» to the off-topic ones (analyst/experiments/LOG.md).

## Decision

- Lower bound of the grey zone 0.40 (`cascade.LO`); upper bound stays 0.70.
- Verdicts decided by embeddings under other thresholds that now fall in the
  grey zone are not final: the next run asks Jev about them.
- The Jev question also names where Google showed the query: its parent and up to
  10 other queries under that parent (`Graph.place`, `judge.question`). No word
  lists: the place is general for every root.
- `judge.QUESTION_VERSION` marks the question; a run under another version forgets
  earlier Jev answers (and neighbour copies) and asks again, as a changed topic
  description does for one root (ADR-0014). A run without a judge (no key)
  does not forget them: they stay until a run that can ask again.
- Neighbours (ADR-0015) pass on only answers that keep a node (`yes`,
  `adjacent`); a near-duplicate of a `no` is asked itself.

## Alternatives

- Keep 0.55 and wait for tier 2: needed queries such as capcut wait a whole tier.
- Bound 0.45: loses one adjacent query on the eval, saves 4% of questions.
- Keyword lists of tools: rejected by Ars (they lose queries that use other words).
- Keep a node in main when its parent is in main: keeps junk too (shop lc and
  medvi sit under «video ai generator»).

## Consequences

- **Pros:** fresh tools are kept at tier 1; costs stay at cents per run.
- **Costs:** more noise in main (name collisions such as «american pika»; Jev
  moves claude ai or google cloud to adjacent); about 60 more tokens per
  question; one re-asking of all Jev answers after this change. Jev still
  answers some fresh names inconsistently (google flow, nano banana); those come
  back when tier 2 opens.

## Verification

- `tests/analyst/test_grey_bound.py` — the bound sits below the fresh tools,
  old `embed_low`/`embed_high` verdicts in the new grey zone are asked again, the
  question names parent and siblings and a run sends them, answers to an older
  question version are asked again and kept by a run without a key, a `no`
  is not passed to a neighbour while a `yes` is.
- `tests/analyst/test_cascade.py` — zones at 0.40 / 0.70.
