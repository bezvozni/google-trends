# analyst/experiments — bench for pruning tools (#55)

A small, fixed bench to compare any tool that decides whether a query is on its
root's topic: embeddings, Jev, local judges, neighbour reuse. No database of
experiments, no web, no framework.

## Run

From the repository root, in a venv with `analyst/requirements.txt` (a GPU venv
with CUDA PyTorch is faster for embedding models):

    python -m analyst.experiments.bench bge                         # old roots, 1000 nodes
    python -m analyst.experiments.bench qwen3 --opt size=4B --eval ai_video_v1
    python -m analyst.experiments.bench jev_saved --cascade 0.55 0.70
    python -m analyst.experiments.bench knn --opt threshold=0.95

Each run appends one row to `RESULTS.csv` (in git) and writes per-query answers
to `data/experiments/bench/` (outside git). `--no-record` skips the row.

## Parts

- `eval/` — fixed reference sets: query text, root, Jev's label (`yes` / `adjacent` /
  `no`; keep = yes or adjacent), subset. `clouds_vN.csv` holds each root's depth-1
  queries, `topics_vN.csv` the topic descriptions the labels were asked with.
  A changed set is a new version (`_v2`), never an edit, so old rows stay comparable.
  - `old_roots_v1` — 1000 nodes of the 7 old roots (backup 2026-12-07), asked
    without a description; `bench300` is the first random sample.
  - `ai_video_v1` — 734 queries with description v4 of «ai video». The old base
    has no «ai video» root, so there is no cloud: embedding candidates compare
    with the root text alone and are handicapped here.
- `candidates/` — one file per tool: `make(**opts)` returns an object with
  `judge(term, root, topic) -> (label, p)`; a `kind = 'score'` candidate returns
  `(None, score)`. Optional `load()` (not timed), `prepare(items, context)`
  (timed batch work), `cost_usd`. A new tool = a new file here.
- `bench.py` — the one runner; the same metrics for everyone. Label candidates:
  agreement with Jev, found / lost needed, extra, abstained. Score candidates:
  AUC, best single cut, and the grey share needed to lose at most one needed
  and keep at most one unneeded node. `--cascade LO HI`: `--scorer` (bge)
  decides outside the grey zone, the candidate inside it.
- `tools/` — `jev_labels.py` asks Jev about a sample of a database copy to build
  a new eval version; `export_clouds.py` exports depth-1 clouds.
- `serp/` — person-or-tool signals from the Google result page and Google Ads figures
  (DataForSEO, #79): `python -m analyst.experiments.serp fetch` (keys `DATAFORSEO_LOGIN`,
  `DATAFORSEO_PASSWORD`, `--budget-usd`), then `report [--db copy.sqlite]`. Labels in
  `serp/sample_v1.csv`: `person` (someone is paid), `tool`, `unclear`, `info`.
- `LOG.md` — what was tried, how, the result in 2–3 lines, Ars's decision.

## Rules

- Database copies only, opened read-only; never the live queue.
- Keys only from the environment (`TYPESAFE_API_KEY`); never in files or output.
- No databases, model weights, keys or outputs in git: outputs go to
  `data/experiments/` (ignored). Eval CSVs carry only query texts and labels.
- The analyst's offline tests do not load models: `tests/analyst/test_bench.py`
  checks the bench with fake candidates.
