# ADR-0014: Root topic descriptions in the judge question; cloud of depth 1

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, issue #52 (the topic description for «ai video» approved in the project thread on 2026-12-07; «описание общее, лучше больше воды, чем потерять нужный запрос»)

## Context

Jev saw only the root words and 20 depth-1 examples. Root words are ambiguous.
On the study copy of the base (backup 2026-12-07), 60 of 100 judged nodes under
«buy proxy» were MTG/Pokémon proxy cards and all were kept; under «ugc creator»
India's University Grants Commission and Roblox UGC were kept. The new
collection starts from one root, «ai video», with an explicit goal Ars set:
demand where someone might pay a person to make an AI video.

The root cloud used for the embedding centroid held depth 1-2. On 1000
Jev-labelled nodes of the study copy a depth-1 cloud gave the same separation
(AUC 0.969 vs 0.965) with a smaller grey zone (238 vs 374 nodes), because depth
2 already carries other meanings of the root words.

## Decision

- The analyst keeps one description per root in its own table `root_topic`
  (`analyst/schema.py`), set with `python -m analyst topic --db PATH ROOT TEXT`.
- The Jev question carries it as «The topic means: …» after the root and before
  the depth-1 examples. A root without a description gets the old question.
- A changed description deletes that root's judge verdicts (`judge`,
  `judge_error`) so they are asked again; depth and embedding verdicts stay.
- A description acts only while nodes are judged (once tier 2 is open, `lower`
  nodes are expanded too), so it is stored before the collector starts on a new
  root. A run does not write judge answers whose root description changed after
  the run read it; those nodes stay pending and are asked again.
- Descriptions stay general (what the topic is, what it is not); no word lists.
- The root cloud is the root plus its depth-1 nodes.
- `root_topic` joins `verdict` and `analyst_state` as the analyst's own tables
  (ADR-0012); the collector neither reads nor writes it.

## Alternatives

- Word lists or keyword filters per root: rejected by Ars; they lose needed
  queries that use other words.
- Description in a config file: the analyst already owns tables in the queue
  database; one place keeps the text next to the verdicts it produced.
- Keep depth 1-2 in the cloud: larger grey zone, more Jev spending, no gain.
- Per-root embedding thresholds: smaller grey zone on the study copy, but fitted
  on old roots; left for later.

## Consequences

- **Pros:** fewer off-topic meanings kept; the topic goal is stated once and
  visible; Jev questions grow by about 50 tokens.
- **Costs:** a changed description re-asks the root's grey nodes (paid);
  expansions already made under the old text are not undone.

## Verification

- `tests/analyst/test_cascade.py` — `TopicTest`: the question carries the
  description, a run sends the stored one, a change forgets judge answers only,
  a change during a run is not overwritten by answers under the old text, the
  cloud is depth 1, the `topic` command stores and shows the text read-only.
- `tests/analyst/test_boundaries.py` — the analyst still writes only its own tables.
