# Google Trends query graph collector

[![CI](https://github.com/bezvozni/google-trends/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/bezvozni/google-trends/actions/workflows/ci.yml?query=branch%3Amain)
[![ADR](https://github.com/bezvozni/google-trends/actions/workflows/adr.yml/badge.svg?branch=main)](https://github.com/bezvozni/google-trends/actions/workflows/adr.yml?query=branch%3Amain)

Collects the graph of Google queries around a few root topics: Google Search
suggestions, Google Trends related queries (Top and Rising) and comparable
Trends weights, all kept in one SQLite database. A separate, swappable analyst
module marks which branches stay on topic, and the collector expands only those.

The data serves market research: finding queries with buying intent.

Russian documentation is in [docs/](docs/README.md); decisions are in
[docs/adr](docs/adr/README.md).

## How it works

```
seeds.txt ──► queue worker(s) ──► Request Gateway ──► Google
                 │    ▲
                 ▼    │ decision (tiers)
           SQLite (WAL) ◄──── analyst (embeddings + LLM judge)
                 │
                 └──► local panel (127.0.0.1:8766): browse, cut or delete branches
```

- **Collector** (`trends/collector/`). A supervisor keeps N worker processes,
  one per slot. Each turn a worker either compares up to five queries in one
  Trends request (timeline weights and related queries) or fetches suggestions
  for one query. Tasks are claimed with leases, so workers never repeat each
  other. Every network request goes through a local
  Request Gateway HTTP API (a separate project, not public yet), which
  owns routes, sessions and rate-limit pauses; there is no direct fallback.
- **Database** (`trends/db/`). One schema module with numbered migrations
  (`PRAGMA user_version`); the queue, the suggestion graph, weights, related
  queries, SERP observations and per-query marks.
- **Analyst** (`analyst/`). Its own dependencies and virtual environment; the
  collector never imports it. It reads the graph, scores each node against the
  root's topic description (embeddings, then a cloud judge for the grey zone),
  writes facts to `mark` and a tier to `decision`. The collector expands depth
  0–1 always and deeper nodes only in an open tier.
- **Panel** (`trends/panel/`). A local web page to search the graph, stop
  expanding a branch or delete it with a preview. It never starts or stops the
  collector.

More detail: [docs/architecture.md](docs/architecture.md).

## Quick start

Python 3.11 and a running Request Gateway (default `http://127.0.0.1:18890`).

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt

# Roots: one query per line, '#' starts a comment.
New-Item -ItemType Directory -Force data\queue | Out-Null
Set-Content data\queue\seeds.txt "ai video"

# One worker turn, then the queue state:
.\.venv\Scripts\python.exe -B -m trends.collector.queue_worker --once
.\.venv\Scripts\python.exe -B -m trends.collector.queue_worker --status

# Local panel:
.\.venv\Scripts\python.exe -B -m trends.panel.branch_ui --port 8766
```

On Windows, `scripts/windows/install_queue.ps1` and
`scripts/windows/install_branch_ui.ps1` register the supervisor and the panel as
scheduled tasks for the current user. With `-DataDir <folder>` (also accepted by
`analyst/install_analyst.ps1`) a run copy keeps its working data outside the code:
the task starts its module through `python -m trends.launch --data <folder> <module>`,
which sets `TRENDS_DATA_DIR` for the module and every process it starts. One-off tools: `trends.tools.collect_trends`
(a bounded comparison to CSV/JSON), `trends.tools.import_csv` (a weekly CSV
exported from the Trends web page) and `trends.tools.serp_worker` (Google Search
results through SerpApi).

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TRENDS_DATA_DIR` | `data/` in the repository | working data: queue, logs, locks, panel state, one-off results |
| `TRENDS_DB` | `<data>/queue/trends.sqlite` | the queue database |
| `TRENDS_GATEWAY_URL` | `http://127.0.0.1:18890` | Request Gateway |
| `TRENDS_GATEWAY_KEY_MAX_AGE` | `420` | seconds before a worker takes a new sticky gateway key |
| `TRENDS_TURN_INTERVAL` | `20` | minimum seconds between the starts of two turns that ask Google, per worker |
| `OTEL_*` | see [ADR-0022](docs/adr/0022-opentelemetry-in-the-worker.md) | OpenTelemetry export of the worker; `OTEL_SDK_DISABLED=true` turns it off |
| `SERPAPI_API_KEY` | — | SerpApi key for `serp_worker` |
| `TYPESAFE_API_KEY` | — | the analyst's cloud judge |

The number of worker slots (1–8) is stored in the database:
`python -m trends.collector.queue_worker --slots 2`.

## Development

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -X utf8 -m pytest
ruff check .; ruff format --check .
```

Tests run offline, without secrets: a local stub replaces the gateway. They are
grouped by area under `tests/`, with inputs in `tests/fixtures/<area>/`; a guard
refuses any database outside `data/tmp/tests`, and `tests/guards.py` checks the
layout and secrets (ADR-0026). CI runs ruff, then the tests on Python 3.11 and
3.13, and the ADR index check on every pull request. A significant decision
gets an ADR in `docs/adr/` with a `Verification` section naming the tests that
guard it. Agents working on this repository follow [AGENTS.md](AGENTS.md).

## Layout

| Path | Contents |
|---|---|
| `trends/collector/` | worker loop, turn steps (weights, related queries, suggestions), slots, supervisor, telemetry |
| `trends/db/` | schema and migrations, leases, query insertion, branch policy, tiers, marks, SERP observations |
| `trends/google/` | Request Gateway client, Trends Explore client, response checks |
| `trends/panel/` | local panel server, branch tree and deletion, static assets |
| `trends/tools/` | one-off collection, CSV import, SERP checks |
| `analyst/` | topic analyst (separate requirements) and its experiment bench |
| `scripts/windows/` | scheduled-task installers and launchers |
| `docs/` | documentation (Russian) and ADRs |
| `manual-api/` | a historical manual evaluation of the trendspy client |

## History

Restored on 21.11.2026 from an earlier chat's edits; the original design
document is [docs/system-design-2026-10.md](docs/system-design-2026-10.md)
(Russian, 22.10.2026). Collection went through a VPN Hub until 06.12.2026 and
through the Request Gateway since.
