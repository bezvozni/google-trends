# ADR-0010: The client follows the gateway's three outcomes; the gateway holds every pause after a limit

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, 07.12.2026: «переведи свой клиент» onto the new `/v1/fetch` contract of bezvozni/request-gateway (PR #58, #60; decisions D-135, D-136; behaviour from `sha-b4e59ac` in `GET /v1/health`); issue #40. Accepted when Ars merges the PR. Supersedes [ADR-0007](0007-gateway-pauses-and-keys-for-worker-slots.md) in its pauses after a limit and its key rotation on a CAPTCHA; the rest of ADR-0007 stays.

## Context

The client did the gateway's work:
- it recognised CAPTCHA, `/sorry/` and consent pages itself;
- it treated `attempts_exhausted` and a 429 page as a rate limit;
- it paused every worker for Retry-After, but at least 300 s.

The gateway now does all of this (README «Три исхода», «Паузы и остывание»):
- Every answer is one outcome: `page` (200, Google's status as is), `unavailable` (503: wait `retry_after` or a minute, the URL is not at fault) or `failed` (400: our request is wrong; 502 `request_failed:*`, `attempts_exhausted`: retry the URL later).
- A 429 never reaches the client. The gateway rests that IP and goes on with another one. With no IP left it answers `503 rate_limited` with a `retry_after` that is the same for every client and key of the site.
- Protection pages never come as a page.
- A key moved to another session marks the page `replaced: true`.

## Decision

- **Outcomes** (`gateway_client.GatewayError.outcome`). From the body. A gateway without `outcome`: 503 is `unavailable`, anything else `failed`. No answer at all (gateway down or restarting) is `unavailable`.
  - `unavailable` → kind `unavailable`: no attempt spent, the query goes to the back of the line.
  - `failed` 502 → kind `network`: no attempt spent, the task waits **60 s × 2^n, at most 24 h**, where n counts its 502s (or other transient failures) in a row (`network_streak`, kinds query / discovery / related / weight). A success clears n. The key is rotated: its session may be at fault.
  - `failed` 400 → an ordinary error.
- **Pauses are the gateway's.**
  - `unavailable` with `retry_after` → the global pause (written by maximum, ADR-0007) for exactly `retry_after`, for every slot. For `rate_limited` the reason is `rate limited`. No minimum, no backoff of our own: N slots hear the same figure and store the same end.
  - `unavailable` without `retry_after`: our own minute (`pool_busy`: only the slot, 20–30 s, ADR-0007).
  - No pause after any page.
  - Removed: `RATE_LIMIT_PAUSE`, Retry-After parsing (`retry_after_delay`), the `limited` kind, the 300 s collector cooldown after a limit. The one-off collector waits `retry_after` or 60 s.
- **No recognition of protection.** `google_response.check_response` no longer looks for CAPTCHA, `/sorry/` or consent. A page that is a Google error (status ≥ 400) or not the expected JSON is recorded for an issue in bezvozni/request-gateway in `data/queue/gateway-cases.jsonl`: URL, time in UTC, key, status, route and the start of the body. Then it fails as an ordinary error.
- **`replaced: true`.** Warmup → Explore → widget is one chain: the widget token belongs to the session that issued it. A replaced page after the first starts the chain again from the warmup, at most twice (`trends_api.CHAIN_RESTARTS`). A comparison explores again and fetches the same widget. A third replacement fails as `session_replaced`, counted like a network failure.

Forbidden:
- a pause of our own after a page or a rate limit;
- reading Retry-After;
- treating `attempts_exhausted` as a rate limit;
- recognising protection pages to steer the queue.

## Alternatives

- **Keep our 300 s minimum on top of `retry_after`.** Different clients would wait differently, and the gateway's own resting would be doubled. Rejected (D-136: one figure for all).
- **Treat 502 as unavailable, as before.** It is the URL's request that failed; the gateway says retry it later, not wait. Rejected.
- **Keep the protection detector only for logging.** It is the gateway's job. Any unexpected page is recorded anyway, without guessing what it is.

## Consequences

- **Pros:**
  - One source of truth for limits, shared by every slot and client.
  - Shorter waits when the gateway knows the rest ends soon.
  - Less code.
  - A page the gateway should have caught leaves a record for its issue.
  - The panel shows it: a turn the gateway failed with a 502 ends as `deferred` and stores until when its task waits
    (`turn.deferred_until`, `turn.deferred_code`); the gateway's waits are named as normal waits;
    `gateway-cases.jsonl` is counted for the hour and the day.
- **Costs:**
  - With a gateway older than `sha-b4e59ac`, a 429 page is an ordinary error with attempts, and a CAPTCHA page is `invalid_json`.
  - `--transport direct` in `collect_trends.py` no longer recognises CAPTCHA pages; they fail as `invalid_json`.
  - A task that keeps getting 502 never fails: it spends no attempts and comes back at most once a day. One more table, `network_streak`.

## Verification

- `tests/gateway/test_gateway.py`:
  - the three outcomes, `retry_after`, `rate_limited`;
  - a gateway without `outcome`;
  - `attempts_exhausted` is not a limit;
  - every slot waits exactly `retry_after`;
  - 502 retries the URL in 60 s × 2^n, at most a day, and a success resets n;
  - a replaced page restarts the chain, and a comparison explores again;
  - repeated replacement gives up without attempts;
  - the collector waits `retry_after`.
- `tests/gateway/gateway_fixture.py`: the fixture answers by the new contract.
- `tests/branches/test_collection_gateway.py`: the panel shows a 502 as «отложено до ЧЧ:ММ», names the gateway's waits, counts the cases and does not call a gateway pause a stall.
- `tests/queue/test_google_response.py`: protection pages are not recognised but are recorded with URL, UTC time, key and body; a 429 page is an ordinary error; no pause after a page.
- `tests/queue/test_queue_worker.py`: the rate limit waits the gateway's `retry_after` and spends no attempt.
