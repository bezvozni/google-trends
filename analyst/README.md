# analyst — topic decisions for the queue

Decides which queue nodes stay on their root's topic (issue #46, #47, ADR-0012).
Separate from the collector: own requirements and venv; reads the queue
database; writes only `verdict` and `analyst_state`. The collector does not
import it and does not act on verdicts yet (#48).

## Cascade B

1. Cosine of the node to the root cloud centroid (bge-base-en-v1.5; cloud = the
   root and its nodes at depth 1-2, from both sources: related queries and
   autocomplete).
2. Below 0.55 → `lower` tier, from 0.70 → `main` tier, depth 0-1 always `main`.
3. Between them the node goes to TypeSafe Jev: yes/adjacent → `main`, no → `lower`.
   Without `TYPESAFE_API_KEY`, or once the run's `--budget-usd` is spent, the node
   stays `grey` (`awaiting_judge`) and is asked on a later run.
4. A Jev error on one node (HTTP error, timeout) leaves it `grey` with reason
   `judge_error: ...`; the run goes on and asks it again next time. After 5
   errors in a row the judge is switched off for the rest of the run. Answers
   already received and the real spending are written even when a run stops.

`--budget-usd` caps one run only; there is no overall cap yet (no scheduler).
Its tests use `numpy` from the collector's lock (`requirements.lock.txt`), as CI
installs only that file.

`verdict` also keeps `overlap`, the Jaccard of the parent's related queries with
the root cloud, for comparison.

## Run

```powershell
python -m venv analyst\.venv
analyst\.venv\Scripts\python -m pip install -r analyst\requirements.txt
analyst\.venv\Scripts\python -m analyst --db <copy of trends.sqlite> --limit 1000 --budget-usd 0.10
```

The key is read from the environment only and is never printed or stored.
Measured on a copy (07.12.2026): about 490 input tokens per Jev question,
$0.042 per million → about $2 per 100,000 judged nodes.

Tests: `python -m unittest discover -s tests -t . -p "test_*.py"` (fake
embeddings and a fake Jev; no model, no network).
