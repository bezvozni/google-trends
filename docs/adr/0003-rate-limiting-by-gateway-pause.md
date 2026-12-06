# ADR-0003: Rate limiting by a global gateway pause

- **Status:** Superseded by [ADR-0007](0007-gateway-pauses-and-keys-for-worker-slots.md)
- **Date:** 2026-12-06
- **Decided by:** Ars — README of 21.11.2026 (at least 300 s after a 429, no rotation to get around a refusal); [issue #1](https://github.com/bezvozni/google-trends/issues/1); [issue #10](https://github.com/bezvozni/google-trends/issues/10)

## Context

Google answers too many requests with HTTP 429 or a CAPTCHA page. With VPN Hub
the worker banned single routes for 30 minutes to 8 hours and moved on to the
next one. The Request Gateway now owns sessions: it replaces a session after
Google's 429 or `/sorry/` gate by itself and gives up with `attempts_exhausted`.
If the worker kept asking, it would only burn the gateway's sessions.

## Decision

- The gateway replaces sessions; the worker no longer picks or bans routes.
- After a Google limit (`attempts_exhausted`, HTTP 429, CAPTCHA) the queue
  worker pauses **globally**, for the whole gateway, for Retry-After but at
  least **300 s**. The query keeps its place and spends no attempt.
- When the gateway is unavailable or busy, the worker pauses globally for
  **60 s**; the query goes to the back of the line and spends no attempt.
- The pause is stored in `route_pause` under the key `gateway` (the reason in
  `setting.gateway_pause_reason`), so it survives a restart. The Hub-era tables
  stay with their data.
- The one-off collector keeps a cooldown of at least **300 s** after a limit
  (longer when Retry-After says so) and 60 s after other failures.

## Alternatives

- **Per-route bans in the worker.** Rejected: the gateway hides routes behind
  sessions, and banning them twice fights its own replacement.
- **Retry immediately on a new key.** Rejected: it rotates around a refusal,
  which the 21.11 decision forbids.

## Consequences

- **Pros:** one rule in every queue; no attempts lost to Google's limits or a
  stopped gateway; restarts keep the pause.
- **Costs:** one limited request pauses every queue for five minutes, even if
  another session might have succeeded.

## Verification

- `tests/queue/test_queue_worker.py` — the gateway pause is global and expires; failure classes map to the right pause and attempt.
- `tests/gateway/test_gateway.py` — `attempts_exhausted` pauses without spending an attempt; an unavailable gateway pauses 60 s; the collector's cooldown is 300 s.
- `tests/queue/test_maintenance.py` — an unavailable gateway spends no attempt and pauses only the gateway.
- `tests/queue/test_weights.py` — weights and related parents are not charged for limits.
- `tests/queue/test_related_queue.py` — related jobs wait for the gateway pause.
- `tests/collector/test_collect_trends.py` — the collector's cooldown blocks network requests.
