# Architecture

How the collector, the database, the analyst and the panel fit together. Each
part has its own page in Russian ([queue](queue.md), [branches](branches.md),
[SERP](serp.md)); the reasons for each decision are in the [ADRs](adr/README.md).

## Processes

| Process | Module | Started by | Writes |
|---|---|---|---|
| Supervisor | `trends.collector.queue_supervisor` | scheduled task «Google Trends Queue» | `supervisor.log` |
| Worker, one per slot | `trends.collector.queue_worker --slot N` | the supervisor | queue tables, `worker*.log` |
| Panel service and server | `trends.panel.branch_service` → `trends.panel.branch_ui` | scheduled task «Google Trends Branches» | branch policy, deletions, `data/ui/` |
| Analyst | `python -m analyst` | scheduled task «Google Trends Analyst» (hourly) | `mark`, `decision`, its own tables |
| SERP checks | `trends.tools.serp_worker` | by hand | `serp_check` |

All of them share one SQLite database in WAL mode. Writers take the write lock
first (`BEGIN IMMEDIATE`) and wait for each other through `busy_timeout`.

## A worker turn

1. The worker writes its heartbeat. If a maintenance pause or a gateway pause
   holds the queue, it plans nothing and sleeps until the pause ends.
2. Turns rotate: comparison, comparison with related queries first, suggestions.
   A comparison turn with nothing to compare asks for suggestions instead.
3. **Comparison** (`weights.step`): one known anchor and up to four queries in
   one Trends Explore request through one sticky gateway key. The timeline gives
   comparable weights; the same session fetches related queries (Top, Rising)
   of the queries that still need them.
4. **Suggestions** (`graph_queue.step`): Google Search autocomplete for one
   query; every suggestion becomes a query and an edge.
5. Before asking Google the worker claims its tasks (`claim` table, ADR-0006);
   after saving it releases them. A failed request is retried later: the
   gateway's pauses and network failures cost no attempt, the task's own
   failures do; a suggestions or related-queries task ends as `failed` after
   eight of them.

New queries enter only through `query_store.enqueue`, which also records the
edge, the discovery task and the shortest depth from a root.

## What gets expanded

A query is expanded (suggestions and related queries are fetched for it) when it
is reachable from a root without passing a branch cut in the panel, and either
its depth is 0–1 or the analyst put it in an open tier (`decision.tier`,
`analyst_state.open_tier`). Everything found is saved either way; the tiers only
decide what is expanded next. Roots come from `seeds.txt`.

## Database

One module, `trends/db/schema.py`, creates every table, index, trigger and view;
`PRAGMA user_version` is its version (ADR-0024). The main groups:

| Tables | Purpose |
|---|---|
| `query`, `batch`, `series` | queries with parent, depth and state; fetched timelines |
| `edge`, `discovery`, `branch_root`, `branch_policy` | suggestion graph, suggestion tasks, roots, branch cuts |
| `weight`, `comparison`, `weight_retry`, `calibration` | comparable weights, raw comparisons, retries, sourced absolute values |
| `related_job`, `related_response`, `related_edge` | related-queries tasks, raw responses, typed edges |
| `claim`, `worker`, `route_pause`, `network_streak`, `setting` | leases, worker slots, gateway pauses, failure streaks, settings |
| `mark` (view `query_mark`) | facts about queries measured by anyone: embeddings, judge answers, SERP, CPC |
| `serp_check` | Google Search observations |
| `decision`, `analyst_state`, `root_topic`, `node_vector` | the analyst's tiers, state, topic descriptions, vectors (`analyst/schema.py`) |

## Boundaries

- `trends` never imports `analyst`; they meet only in the database
  (`mark`, `decision`, `analyst_state`).
- Only the gateway client talks to the network; tests replace it with a local
  stub, so the whole suite runs offline.
- Paths of working data come from `trends/paths.py` (`TRENDS_DATA_DIR`,
  `TRENDS_DB`), so a development copy can run next to the stable one.
