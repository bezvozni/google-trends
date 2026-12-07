# ADR-0017: Google's 403/429 page is a refusal: no attempt spent, every slot pauses

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, 07.12.2026, «+» to the independent code review (issue #68: «блокировка не списывает попытку + пауза»). Accepted when Ars merges the PR. Supersedes [ADR-0010](0010-gateway-outcomes-and-its-pauses.md) in two points only: «no pause after any page» and «a 429 page is an ordinary error». The rest of ADR-0010 stays.

## Context

ADR-0010 relies on the gateway never handing over Google's protection pages or 429. In practice it does. On 07.12.2026, after the collector restarted, every suggestions turn got Google's "Sorry..." page (unusual traffic, automated queries) as a page with HTTP 403 (`data/queue/gateway-cases.jsonl`, suggestqueries over Tor). The gateway's fix is bezvozni/request-gateway#80.

Under ADR-0010 such a page was an ordinary error:
- the query was charged an attempt and waited by its growing retry (suggestions up to an hour, weights up to a day), so the queries we need went to the back of the line;
- the turn ended as `error`, and the worker went straight on to the next request, so the pressure on Google did not drop.

## Decision

- A failure whose Google HTTP status is **403 or 429** (`gateway_client.google_blocked`) is a refusal of the request, not the query's fault. Only the status counts; the page's content is not read (no protection recognition, as in ADR-0010).
- `queue_worker.gateway_failure` returns kind `unavailable`, status `google_blocked`:
  - no attempt is spent and the task keeps its place (`weights.step` and `graph_queue.step` treat it as they treat an unavailable gateway);
  - the worker's gateway key is rotated (a fresh session, as for any Google HTTP error);
  - every slot pauses through the global gateway pause (ADR-0007: stored by maximum), reason `google blocked (HTTP <status>)`.
- The pause is our own: **60 s × 2^n, at most 30 min**, where n counts refusals in a row (`setting.google_block_streak`, shared by slots). A `saved` turn clears n.
- Other page errors (404, 500 and so on) stay ordinary errors, as before. The page is still recorded for the gateway (ADR-0010).

## Alternatives

- **Wait for the gateway fix only.** Until then the queue loses the queries it needs and keeps pressing Google. The gateway fix is welcome; this is defence in depth.
- **Recognise the "Sorry" page by its text.** Content recognition is the gateway's domain (ADR-0010, request-gateway#57). The status is enough here.
- **Pause only the slot.** Google refuses by IP and pattern of traffic; the other slots hit the same wall.
- **A fixed pause.** A refusal that repeats means Google keeps refusing; growing waits ease the pressure, and the cap keeps the queue alive.

## Consequences

- **Pros:** refused queries keep their attempts and place; the collector backs off while Google refuses; the panel shows why it waits.
- **Costs:** a legitimate 403 from Google for one bad request would pause everyone; with the 60 s start and a reset on the next saved turn that costs about a minute. One more key in `setting`.

## Verification

- `tests/queue/test_google_block.py` — 403/429 pages pause every slot, spend no attempt on suggestions, comparisons and related parents, grow 60 s × 2^n up to 30 min, rotate the key; a saved turn clears the streak, other phases keep it.
- `tests/gateway/test_gateway.py` — a 429 page through the gateway fixture ends the turn as `no_route` with the pause; a 404 page is still an ordinary error.
