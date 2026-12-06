# ADR-0001: Network only through the Request Gateway

- **Status:** Accepted
- **Date:** 2026-12-06
- **Decided by:** Ars — [issue #1](https://github.com/bezvozni/google-trends/issues/1) (migration to the Request Gateway); README of 21.11.2026 (explicit direct mode, no hidden fallback); [issue #10](https://github.com/bezvozni/google-trends/issues/10)

## Context

The collector, the queue worker, related queries, weights and autocomplete
suggestions all call Google. Until December 2026 they took VPN Hub leases
through `session_provider`, and each module chose routes itself. Routes, IPs,
cookies, CAPTCHA solving and session replacement are now owned by one local
service, the Request Gateway (`GET /v1/fetch`). A silent fallback to the
machine's own connection would expose its IP to Google and mix results from
different exits without anyone noticing.

## Decision

- Every request to Google goes through the Request Gateway (`gateway_client.py`;
  address `TRENDS_GATEWAY_URL`, default `http://127.0.0.1:18890`).
- Calls that share a widget token use one sticky gateway key; unrelated calls
  (autocomplete) use none.
- There is no automatic fallback to a direct connection. When the gateway is
  down the work waits; it is never sent another way.
- The only direct path is the collector's explicit `--transport direct`.
- `session_provider`, `VPNHubClient` and Hub SDK imports are forbidden in code
  and tests. The collector does not start, stop or restart the gateway.

## Alternatives

- **Keep VPN Hub leases per module.** Rejected: route choice, cooldowns and
  CAPTCHA handling were duplicated in every queue and drifted apart.
- **Gateway with a direct fallback.** Rejected: it hides outages and leaks the
  machine's IP.

## Consequences

- **Pros:** one place for routes, sessions and CAPTCHA; the queues only wait
  or retry; tests run against a loopback fixture without Google.
- **Costs:** the collector is idle whenever the gateway is down; the gateway
  must be running before any collection.

## Verification

- `tests/gateway/test_gateway.py` — unreachable gateway never falls back, no curl session on the gateway transport, linked calls share one key, no `session_provider`/Hub imports anywhere.
- `tests/collector/test_collect_trends.py` — unknown transport never calls Google; direct failures close and redact.
- `tests/queue/test_telemetry.py` — a failing monitor keeps the gateway session and opens no direct session.
