# ADR-0005: Graph change counter keeps the cached reachable set exact

- **Status:** Accepted
- **Date:** 2026-12-06
- **Decided by:** Ars — [issue #17](https://github.com/bezvozni/google-trends/issues/17) (a cache tied to changes or an incremental calculation, same values); accepted when the PR that closes #17 is merged

## Context

`branch_policy.reachable()` walks the whole graph (about 97 thousand nodes and
147 thousand edges on the live base, about 0.6 s). `/api/stats`, `/api/nodes`,
`/api/node` and `/api/tree` called it on every request, and the page refreshes
every 15 s. A cache needs a cheap and exact signal that the inputs changed:
`edge`, `branch_root` and `branch_policy`.

## Decision

- `branch_policy.ensure_graph_version()` installs AFTER INSERT/UPDATE/DELETE
  triggers on `edge`, `branch_root` and `branch_policy`. Each bumps
  `setting.branch_graph_version` in the writer's own transaction.
  `branch_graph_epoch` is a random id set when the counter is created.
- `reachable()` caches one set per database file, keyed by file path, epoch,
  counter and row counts of the three tables. Outside a transaction the key is
  read again after the walk and the set is stored only if it did not change.
- A database without the counter is walked every time; nothing is cached.
- The panel (`prepare`) and the worker (`initialize`) install the counter and
  the `batch(term)` index idempotently.
- Forbidden: writing the three tables while the triggers are dropped, or
  changing `branch_graph_version` by hand, on a base a running panel reads.

## Alternatives

- `PRAGMA data_version`: changes on every commit by the worker, so the cache
  would almost never hit.
- `count(*)`/`max(rowid)` as the only key: after deleting the last row and
  inserting another one both values stay the same.
- Incremental reachability on each edge: more code in the worker's write path
  and cut handling for every new edge.

## Consequences

- **Pros:** repeated requests reuse the set; values stay exact; unrelated
  writes (states, batches, series) keep the cache.
- **Costs:** one extra `UPDATE setting` per changed graph row in the writer's
  transaction; three tables now carry triggers.

## Verification

- `tests/branches/test_branch_stats.py` — repeated stats do not walk the graph;
  every kind of graph change invalidates; a base without the counter is walked
  every time; `prepare` installs the counter and the index.
