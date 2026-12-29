# analyst — topic decisions for the queue

Decides which queue nodes stay on their root's topic (issue #46, #47, ADR-0012).
Separate from the collector: own requirements and venv; reads the queue
database; writes only its facts in the shared table `mark` and its own tables
`decision`, `analyst_state`, `root_topic`, `node_vector` (#80, ADR-0021). The
collector does not import it; it reads `decision` and `analyst_state.open_tier`
and expands only nodes of an open tier (#48, ADR-0013). The old table `verdict`
(before #80) is moved to `mark` and `decision` and dropped by the migration (#87).

## Marks (#80)

Facts are kept apart from the tier. The cascade writes what it measured to the
shared table `mark` (schema in `trends/db/mark_store.py`): `embed` (cosine
to the root cloud, source = embedding model), `overlap`, `jev` (Jev's label,
value = its probability, version = question version and a hash of the root's
description) and `jev_neighbour` (label taken from a near-duplicate, value =
cosine, detail = that node). A changed description does not delete a `jev` fact:
its version shows it is stale until Jev answers again. Which nodes still need a measurement
is read from marks: no embedding yet, or in the grey zone without a current Jev
answer (own or a neighbour's). Other measurers write their own names to the same
table with `root=''`: `python -m analyst.checks` (#20) checks the main tier, Jev's «yes»
first, with an outside service (DataForSEO first; one interface in
`analyst/checks/providers.py`) and stores `serp_person_share`, `serp_tool_share`,
`serp_jobs_share`, `serp_score`, `cpc`, `cpc_high_bid`, `volume`, `ads_competition`
(source = the service, version = the method). Manual, within `--budget-usd`.
The view `query_mark` shows each query with its facts side by side in one row
(embed, overlap, jev, neighbour, cpc, volume, serp_score); links between queries
stay in `edge`/`related_edge`. ## Decision (#80)

`analyst/decide.py` turns marks into tiers by an explicit rule and writes
`decision(term, root, tier, rule, decided_at)`; the collector and the open-tier
check read only `decision`. It runs at the end of every analyst run, loads no
model and asks nobody. Rule `cascade-b` (unchanged): depth 0-1 main; Jev's
current answer, else a neighbour's: yes/adjacent main, no lower; else embeddings
≥ 0.70 main, < 0.40 lower, between grey. A Jev answer given under another
description or question does not decide (the node is grey until Jev answers
again).

After an update from a version before #80, migrate the base at once (no model,
key or network): `python -m analyst migrate --db data\queue\trends.sqlite`. It
moves the old table `verdict` to `mark` and `decision` and drops it; until then
the collector expands only depth 0-1. Every analyst run migrates too.

## Cascade B

1. Cosine of the node to the root cloud centroid (bge-base-en-v1.5; cloud = the
   root and its nodes at depth 1, from both sources: related queries and
   autocomplete; #52).
2. Below 0.40 → `lower` tier, from 0.70 → `main` tier, depth 0-1 always `main`.
   (0.55 until #67: it dropped capcut and dreamina for «ai video».) Verdicts made
   by embeddings under other thresholds that now fall in the grey zone are asked
   again.
3. Between them the node goes to TypeSafe Jev: yes/adjacent → `main`, no → `lower`.
   The question names the root, its topic description (see below), up to 20
   depth-1 queries as examples, and where Google showed the node: its parent and
   up to 10 other queries under that parent (#67). When the question changes
   (`judge.QUESTION_VERSION`), earlier Jev answers are asked again; a run
   without a key leaves them as they are until a run that can ask.
   Without `TYPESAFE_API_KEY`, or once the run's `--budget-usd` is spent, the node
   stays `grey` (`awaiting_judge`) and is asked on a later run.
4. A Jev error on one node (HTTP error, timeout) leaves no answer: the node stays
   `grey` and is asked again next time (the run's `judge_errors` counts them). After 5
   errors in a row the judge is switched off for the rest of the run. Answers
   already received and the real spending are written even when a run stops.
5. Up to `--parallel` (default 8) grey nodes are asked at once (#51). Answers are
   applied in node order, and the budget is reserved in node order before a wave
   goes out, so the same nodes get the last of the budget every time. A node that
   may be a near-duplicate of one still being asked waits for that answer. Two
   differences from one at a time: the error streak is counted per answer, so
   a wave already sent is finished before the judge switches off (with 5 errors
   in a row and `--parallel 8` up to 8 failed requests); and Ctrl+C waits for the
   answers in flight and writes them, since they are paid for.
   `--parallel 1` asks one at a time, as before.

`--budget-usd` caps one run only; there is no overall cap. With the hourly
task below that is at most 24 × the per-run budget a day; a run spends only on
new grey nodes.

## Topic descriptions (#52)

Root words are often ambiguous: «buy proxy» also means printed proxy cards for
Magic: The Gathering, «ugc» also India's University Grants Commission. One or
two general sentences on what the topic means and what it is not go into the Jev
question:

    python -m analyst topic --db data\queue\trends.sqlite "ai video" "demand around AI-made video where ..."
    python -m analyst topic --db data\queue\trends.sqlite "ai video"     # shows the stored text

Descriptions live in the analyst's table `root_topic`. A root without one gets
the question without it, as before. Changing a description makes the answers
Jev gave for that root stale (their marks stay with the old version): those nodes
are grey at once and asked again on the next run; tiers by depth or embeddings stay.
A tier the collector already expanded is not taken back, and a description acts
only while nodes are judged: once tier 2 is open, a node Jev puts in `lower` is
expanded anyway. So write the description **before** the collector starts on a
new root (see «Deployment order»). A description changed during a run is safe:
answers given under the old text are stored with its version, so they are stale
at once and those nodes are asked again. Keep the text general:
on the study copy a word list in the description lost needed queries, while a
general description with exclusions removed MTG/Pokémon proxy cards and the
University Grants Commission and kept the real topic.

## Neighbours (#54)

Many grey nodes are near-duplicates of a node Jev has already answered
(«ai video generator free» next to «ai video generator»). The analyst keeps each
node's bge vector in its table `node_vector` (unit length, float16 BLOB; another
embedding model's vectors are encoded again) and reuses stored vectors on later
runs. Before asking Jev about a grey node it looks for a node of the **same
root** that Jev itself answered `yes` or `adjacent` (a current `jev` mark) with
cosine ≥ 0.95 and takes that answer; a near-duplicate of a `no` is asked itself
(#67: a lost query costs more than some noise): mark `jev_neighbour` (detail = that node,
value = cosine, label and source copied from it). An answer taken from a neighbour is never a neighbour itself: chains
drift into groups of hundreds of different queries. Neighbour answers need no
key and work when the budget is spent. `--neighbour 1.01` switches it off.
A changed topic description makes neighbour answers stale with the judge's.

On the Jev-labelled eval sets at 0.95, with every other node already answered:
«ai video» — 32% of Jev questions saved, 1 mismatch (Jev's own inconsistency);
old roots — 6%, 0 mismatches. Through the real cascade, where only nodes asked
earlier count (shuffled order): «ai video» 19% (137 of 733), 2 mismatches, both
Jev answering «how to edit a posted tiktok video» differently by wording; old
roots 3%, 0 mismatches. The share grows as more of a root is answered.

    python -m analyst similar --db data\queue\trends.sqlite "ai video generator" --top 20

prints the closest stored nodes (cosine, term, root, tier, reason) for manual
review; it only reads the database.

## Experiments (#55)

`analyst/experiments/` is a small bench to compare pruning tools (embedders, Jev,
local judges, neighbour reuse) on fixed Jev-labelled sets:
`python -m analyst.experiments.bench <candidate>`. Results go to
`analyst/experiments/RESULTS.csv` and `LOG.md`; outputs to `data/experiments/`
(outside git). Databases, keys and model weights never enter git. See its README.

## Tiers (#48)

`analyst_state.open_tier` starts at 1 (main). After a complete run (no
`--limit`, budget not spent, judge not switched off) the analyst opens tier 2
(lower) when nothing the collector could still expand holds the open tier: a
node holds it while it has suggestions or related queries not `done` (a
maintenance pause included) and is at depth 0-1, has no final decision yet (no
row or `grey`), or is `main`. Blocked nodes and nodes cut off by a blocked branch
do not count; the condition repeats the collector's `branch_policy.REACHABLE`.
A tier is never closed automatically.
Its tests use `numpy` from the collector's lock (`requirements.lock.txt`), as CI
installs only that file.

The mark `overlap` keeps the Jaccard of the parent's related queries with
the root cloud, for comparison.

## Deployment order

0. For a new root, store its topic description first:
   `python -m analyst topic --db data\queue\trends.sqlite "<root>" "<text>"`.
   Only then start the collector on it.
1. Full analyst run over the live base with the Jev key, **before** the
   collector is updated to a version with `tiers.py`. Otherwise the collector
   expands only depth 0-1 until the first run.
2. Update the collector.
3. Install the regular run: `powershell -File analyst\install_analyst.ps1`
   (hourly task «Google Trends Analyst», `--budget-usd 0.10`; set
   `TYPESAFE_API_KEY` as a user environment variable first). Without regular
   runs each new generation of children waits and collection stalls.
   The installer writes the database path into the task when it runs
   (`TRENDS_DB`, else `TRENDS_DATA_DIR`, else `data\queue\trends.sqlite`):
   after changing those variables run it again.

The hidden task has no console: each run appends its result or error to
`data/analyst.log` (outside git), and `analyst_state.judge_key_missing` is true
when the run found no key. The task never runs twice at once, but a manual run
next to it is not prevented: both would ask Jev about the same grey nodes and
pay twice. Run by hand only while the task is disabled or idle.

Each run first deletes root-bound marks and decisions whose node is gone or now hangs under another
root (`branch_delete.py` re-parents kept shared nodes), so a stale row neither
holds a tier nor lets a node through; the node is judged again for its new root.

## Run

```powershell
python -m venv analyst\.venv
analyst\.venv\Scripts\python -m pip install -r analyst\requirements.txt
analyst\.venv\Scripts\python -m analyst --db <copy of trends.sqlite> --limit 1000 --budget-usd 0.10
```

The key is read from the environment only and is never printed or stored.
Measured on a copy (07.12.2026): about 490 input tokens per Jev question,
$0.042 per million → about $2 per 100,000 judged nodes.

Tests: `python -m pytest` (fake
embeddings and a fake Jev; no model, no network).
