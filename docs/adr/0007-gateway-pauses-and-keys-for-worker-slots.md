# ADR-0007: Gateway pauses and keys for several worker slots

- **Status:** Accepted (merged in #36). Pauses after a limit, Retry-After and key rotation on a CAPTCHA: superseded by [ADR-0010](0010-gateway-outcomes-and-its-pauses.md)
- **Date:** 2026-12-07
- **Decided by:** Ars, the plan in issue #28 ("подготовь систему к выходу в многопоток"); issue #32. Becomes Accepted when Ars merges the PR. Supersedes [ADR-0003](0003-rate-limiting-by-gateway-pause.md).

## Context

ADR-0003 has one worker pausing the whole gateway, with three rules:
- 300 s or more after a Google limit;
- 60 s when the gateway is unavailable **or busy**;
- a new gateway key after **any** gateway or HTTP error.

Several workers break this (audit in #28, B1–B4):
- The last pause written wins. A 60 s "unavailable" pause from one worker cuts short another worker's 300 s pause after a 429.
- `pool_busy` means "too many requests at once". Pausing everyone for 60 s throws away the gain of a second worker.
- Every new key opens a gateway session (a Tor circuit) that idles until its ttl (900 s). A pool check on 06.12 found 14 trends sessions, nearly all idle. N workers would leave N times as many.
- The key carried the process id, so every restart opened new sessions.

## Decision

- **Global pause, written by maximum.** `pause_gateway` stores `max(stored, new)` under `route_pause.gateway`. The reason changes only when the pause is extended.
  - After a Google limit (`attempts_exhausted`, HTTP 429, CAPTCHA): Retry-After, but at least **300 s**. The query keeps its place and spends no attempt.
  - When the gateway is stopped, has no route or the session ended: **60 s**. The query goes to the back of the line and spends no attempt.
- **`pool_busy` pauses only the worker's own slot:** **20 s + 0–10 s jitter**, under `route_pause.gateway:w<slot>`. No attempt is spent. Other slots go on.
- **One key per slot**, named `trends-queue-w<slot>-<random>`. The slot comes from `TRENDS_WORKER_SLOT` (default `0`). The key is rotated after 420 s and when the pinned session may be at fault:
  - a Google HTTP status or CAPTCHA;
  - `attempts_exhausted`;
  - `request_failed:*`;
  - a second `pool_busy` on the same key within 600 s. With a key, the gateway says `pool_busy` only while the pinned session is taken or expiring.

  The key is kept for a stopped gateway, no route, an ended session, an invalid gateway answer, a first `pool_busy`, and parse or data errors. The gateway pins a new session to the same key itself.
- The one-off collector keeps a cooldown of at least 300 s after a limit, as before.

Forbidden:
- shortening the global pause;
- pausing all workers for `pool_busy`;
- a new key after a failure that is not the session's fault.

## Alternatives

- **Keep the global 60 s pause for `pool_busy`.** Rejected: with N workers a busy pool is the normal edge of capacity, not an outage.
- **Close the old session with `DELETE /v1/sessions/{id}` when rotating.** Rejected for now: `/v1/fetch` does not return the session id, only `route`, so the queue cannot name the session it would close. Rotating less often removes most idle sessions.
- **A per-slot pause kept in memory.** Rejected: it is lost on a restart and invisible to other processes and the panel. A row in `route_pause` keeps both.

## Consequences

- **Pros:**
  - A 429 pause holds for every worker.
  - One busy slot does not stop the others.
  - Fewer idle gateway sessions; a restart keeps the slot's key prefix.
- **Costs:**
  - A slot pause is not yet shown in the panel: issue #33.
  - A route failure (`request_failed`) still opens a new session.
  - The limit of N slots belongs to #31.

## Verification

- `tests/gateway/test_gateway.py`:
  - `pool_busy` pauses only this slot, and another slot goes on;
  - a short pause never cuts a longer one;
  - the key is kept unless the session is at fault; a repeated `pool_busy` rotates it;
  - keys are named by the slot;
  - `attempts_exhausted` pauses for 300 s or more without spending an attempt.
- `tests/queue/test_queue_worker.py`: the global pause expires; failure classes map to the right pause and attempt.
- `tests/queue/test_maintenance.py`: a busy gateway spends no attempt and pauses only this slot.
- `tests/queue/test_weights.py`, `tests/queue/test_related_queue.py`: weights and related parents are not charged for limits or an unavailable gateway.
- `tests/collector/test_collect_trends.py`: the collector's cooldown blocks network requests.
