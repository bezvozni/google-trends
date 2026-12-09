# ADR-0022: The worker reports itself through OpenTelemetry

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, 07.12.2026: when the old telemetry was removed (#44), «отдельную телеметрию сделаем позже»; the workspace decision D-041 (07.12.2026) makes OpenTelemetry by the shared `telemetry` skill the standard for every program; [issue #78](https://github.com/bezvozni/google-trends/issues/78). Accepted when Ars merges the PR. Supersedes the part of [ADR-0011](0011-telemetry-outside-the-repository.md) that kept every observing line out of this repository.

## Context

ADR-0011 removed the panel block and the sends to the shared monitor and said the collector would be observed from outside, reading the database and `worker.log`. From outside nobody sees what a turn does, why the worker waits or which Google operation failed: only the worker knows that. The workspace now has one standard for this, OpenTelemetry to the shared stack (Alloy → Tempo, Loki, Prometheus → Grafana), with a skill that fixes names and rules for every repository.

## Decision

- `queue_worker.py` installs the OpenTelemetry SDK once in `main()` (`observability.setup`) and sends OTLP/HTTP to `http://127.0.0.1:4318`: traces, metrics and its `worker.log` lines. Service `google-trends-collector`, one `service.instance.id` per worker slot.
- The step modules (`weights`, `graph_queue`, `trends_api`) use only the OpenTelemetry API. Until `setup` runs every span and metric is a no-op, so tests, one-off commands and `collect_trends.py` send nothing.
- Spans: one root span per turn (`take turn`) and per wait between turns (`wait <reason>`); a Google operation (`compare terms`, `fetch suggestions`) with its steps inside the turn; requests to the gateway are CLIENT spans of the urllib instrumentation, which passes `traceparent` to the gateway.
- Attributes on spans are facts of that operation only. Metric attributes have low cardinality: never a term, URL or error text.
- An outcome a pause handles (gateway unavailable, rate limit, Google refusal, 502) is not an error: the span names the reason in `error.type`, its status stays unset. A failed operation or a crashed step is an error.
- `OTEL_SDK_DISABLED=true` turns it off; a setup that fails is logged and the worker goes on; a stack that does not answer never stops the worker.
- Forbidden: own wrappers over the SDK or own transport, the old monitor (`web-monitors`, `track.py`), events on every counter change, secrets, page bodies, proxy addresses in any signal.
- Names and their meaning are listed in `docs/queue.md` (moved from `QUEUE.md` in #106), section «Телеметрия».

## Alternatives

- **Observe from outside only (ADR-0011).** Rejected: the database and the log do not show what a turn does now, how long each step takes or why the worker waits.
- **Start the worker with `opentelemetry-instrument`.** Not chosen: the supervisor starts the workers, and setup in `main()` keeps the command and the scheduled task unchanged.
- **The sqlite3 instrumentation.** Not enabled: a span on every SQL statement buries the turn's steps.

## Consequences

- **Pros:**
  - Grafana shows each turn, its steps and waits, with one trace from the worker through the gateway.
  - Names follow the shared conventions, so dashboards of other collectors apply.
- **Costs:**
  - Five new dependencies in `requirements.lock.txt` (OpenTelemetry API, SDK, OTLP/HTTP exporter, urllib and logging instrumentations) with their own.
  - Code in the steps for spans and metrics: a change to a step keeps its span and outcome right.

## Verification

- `tests/queue/test_observability.py` — span names, nesting, attributes, outcomes, error status and metrics of turns, waits, comparisons and suggestions; wait reason codes; read-only queue sizes; a disabled SDK installs nothing.
- `tests/repo/test_no_telemetry.py` — the old monitor and the collection panel stay removed.
