# ADR-0019: The worker keeps its own pace; the warmup page is loaded once per gateway key

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, 07.12.2026, «+» to the independent code review (issue #69: «темп и прогрев»). Accepted when Ars merges the PR. Supersedes [ADR-0010](0010-gateway-outcomes-and-its-pauses.md) in one point: «no pause of our own after a page».

## Context

- After a saved turn the next one started at once. Only Google's 429 (through the gateway's `rate_limited` pause) slowed the worker: on 07.12, 11 such pauses in 37 minutes after a restart.
- Every comparison loaded the warmup page `/trends/` again before Explore, although a sticky key keeps one gateway session with its IP and cookies: one extra Google request in every 3–8.

## Decision

- **Pace.** A turn that asked Google (`saved`, `deferred`, `error`) starts the next one at least `TURN_INTERVAL` seconds after its own start, per worker slot (`queue_worker.pace`). Default 20 s; env `TRENDS_TURN_INTERVAL`, `0` switches it off. Turns that did not ask Google keep their own waits (`wait_after`). The figure is a starting point, to be tuned by measuring turns per hour and `rate limited` pauses on the PC.
- **Warmup.** `trends_api.comparison_events` loads the warmup page once per sticky key (`trends_api.WARMED`). A new key, a key the gateway marked `replaced`, a failed warmup and a request without a key are warmed again.

## Alternatives

- **One pace shared by all slots through the database.** More exact with N slots, but needs a shared reservation; one slot runs today. Revisit when slots grow.
- **Keep warming every turn.** Costs a Google request each turn for no gain while the session holds.
- **No pace, rely on the gateway's 429 pause.** That is the current state: bursts until Google refuses.

## Consequences

- **Pros:** fewer requests per comparison; steadier load on Google, fewer refusals.
- **Costs:** at most 3 turns a minute per slot with the default; if the gateway silently gives a key a fresh session without `replaced`, Explore runs without a warmup on it until the key rotates (420 s at most) or a Google error rotates it.

## Verification

- `tests/queue/test_pace.py` — only turns that asked Google wait, turns start `TURN_INTERVAL` apart, `0` switches it off.
- `tests/collector/test_warmup.py` — one warmup per key; a new, replaced or keyless session and a failed warmup are warmed again.
- `tests/gateway/test_gateway.py` — two comparison turns on one key load the warmup page once.
