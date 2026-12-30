"""OpenTelemetry of the queue worker: traces, metrics and logs to the shared stack (ADR-0022).

The worker sends OTLP/HTTP to the local Alloy (127.0.0.1:4318), which passes
traces to Tempo, metrics to Prometheus and logs to Loki; Grafana shows them.
Service name ``google-trends-collector``; one worker slot is one
``service.instance.id`` (``slot0``, ``slot1``, ...).

The step modules use only the OpenTelemetry API (``trace.get_tracer``,
``metrics.get_meter``): until ``setup`` installs the SDK every span and metric
is a no-op, so tests and one-off commands send nothing. ``OTEL_SDK_DISABLED=true``
keeps the worker without it. A stack that does not answer drops data and never
stops the worker: the exporters send from their own threads.

Names follow the shared telemetry conventions of the owner's workspace;
the ones this repository adds are described in README.md («Телеметрия»).
"""

import os
import sqlite3
import subprocess
from pathlib import Path

from opentelemetry import metrics, trace
from opentelemetry.metrics import Observation
from opentelemetry.trace import Status, StatusCode

from trends.paths import ROOT

SERVICE = 'google-trends-collector'
# Standard of the shared stack (telemetry skill, step 3): data within 5 s.
DEFAULTS = {
    'OTEL_SERVICE_NAME': SERVICE,
    'OTEL_RESOURCE_ATTRIBUTES': 'service.namespace=coding-agents,deployment.environment.name=prod',
    'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://127.0.0.1:4318',
    'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
    # A stack that does not answer: give up after 2 s, so a stopping worker exits quickly.
    'OTEL_EXPORTER_OTLP_TIMEOUT': '2',
    'OTEL_BSP_SCHEDULE_DELAY': '1000',
    'OTEL_BLRP_SCHEDULE_DELAY': '1000',
    'OTEL_METRIC_EXPORT_INTERVAL': '5000',
    'OTEL_SEMCONV_STABILITY_OPT_IN': 'http',
}

tracer = trace.get_tracer('google_trends.queue')
meter = metrics.get_meter('google_trends.queue')

# Seconds, as parser.task.duration in fl-curiosity (#23). The SDK's default boundaries
# (0, 5, 10 ... 10000) are for milliseconds and put every operation faster than 5 s in
# one bucket. trends.wait.duration keeps them: waits last tens of seconds.
WORK_TIME_BUCKETS = [0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128]

TURNS = meter.create_counter('trends.turns', unit='{turn}', description='Worker turns by kind and outcome')
TURN_TIME = meter.create_histogram(
    'trends.turn.duration',
    unit='s',
    description='Duration of one worker turn',
    explicit_bucket_boundaries_advisory=WORK_TIME_BUCKETS,
)
QUERIES = meter.create_counter(
    'trends.queries', unit='{query}', description='Google operations (comparison, suggestions) by outcome'
)
QUERY_TIME = meter.create_histogram(
    'trends.query.duration',
    unit='s',
    description='Duration of one Google operation',
    explicit_bucket_boundaries_advisory=WORK_TIME_BUCKETS,
)
SAVED = meter.create_counter(
    'trends.records.saved', unit='{record}', description='Saved results: weights, related queries, suggestions'
)
WAITS = meter.create_counter('trends.waits', unit='{wait}', description='Waits between turns by reason')
WAIT_TIME = meter.create_histogram('trends.wait.duration', unit='s', description='Length of a wait between turns')

# A worker turn's phase as the shared outcome words (conventions.md, «Словарь исходов»).
OUTCOMES = {
    'saved': 'done',
    'deferred': 'retry',
    'no_route': 'retry',
    'error': 'failed',
    'crash': 'failed',
    'idle': 'skipped',
    'maintenance': 'skipped',
}


def outcome(phase):
    return OUTCOMES.get(phase, 'failed')


def error_type(status):
    """A low-cardinality error.type: the code before any detail («gateway_unreachable:OSError»)."""
    return str(status or 'error').split(':', 1)[0]


def fail(span, status):
    """Mark a span whose failure was handled without an exception leaving it."""
    span.set_attribute('error.type', error_type(status))
    span.set_status(Status(StatusCode.ERROR, str(status)))


# Why the worker waits (trends.wait.reason): fixed codes, from the reason texts of
# queue_worker.wait_after and pause_gateway. There is no VPN Hub any more: a busy
# gateway pool (pool_busy) is the nearest thing to the old «hub_busy».
def wait_reason(text):
    text = str(text or '')
    for prefix, code in (
        ('rate limited', 'rate_limited'),
        ('google blocked', 'google_blocked'),
        ('gateway pool busy', 'pool_busy'),
        ('gateway', 'gateway_unavailable'),
        ('maintenance', 'maintenance'),
        ('step crash', 'crash_backoff'),
        ('query retry', 'query_retry'),
        ('queue idle', 'queue_idle'),
        ('pace', 'pace'),
    ):
        if text.startswith(prefix):
            return code
    return 'other'


# Current queue sizes (trends.queue.size), read by the metric reader's thread.
QUEUES = {
    'query': 'SELECT state, count(*) FROM query GROUP BY state',
    'discovery': 'SELECT state, count(*) FROM discovery GROUP BY state',
    'related': 'SELECT state, count(*) FROM related_job GROUP BY state',
    'weight': "SELECT 'measured', count(*) FROM weight UNION ALL SELECT 'retry', count(*) FROM weight_retry",
}


def queue_sizes(database):
    """[(queue, state, count)] from a read-only connection; [] when the database cannot be read."""
    sizes = []
    try:
        db = sqlite3.connect(f'file:{Path(database).as_posix()}?mode=ro', uri=True, timeout=2)
    except sqlite3.Error:
        return sizes
    try:
        for queue, sql in QUEUES.items():
            try:
                sizes += [(queue, str(state), count) for state, count in db.execute(sql)]
            except sqlite3.Error:
                continue
    finally:
        db.close()
    return sizes


def watch_queues(database):
    def callback(options):
        for queue, state, count in queue_sizes(database):
            yield Observation(count, {'trends.queue': queue, 'trends.queue.state': state})

    return meter.create_observable_gauge(
        'trends.queue.size', callbacks=[callback], unit='{item}', description='Queue rows by queue and state'
    )


def version():
    # The worker runs without a console: git must not open a window of its own.
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        done = subprocess.run(
            ['git', '-C', str(ROOT), 'rev-parse', '--short', 'HEAD'],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=flags,
            stdin=subprocess.DEVNULL,
        )
        return done.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def setup(slot, logger, database):
    """Install the SDK and exporters for this worker process; False when it stays off.

    The notable lines of ``logger`` (the worker's journal, which does not propagate)
    also go to Loki, with the trace and span of the turn that wrote them.
    """
    if os.environ.get('OTEL_SDK_DISABLED', '').strip().lower() == 'true':
        return False
    for name, value in DEFAULTS.items():
        os.environ.setdefault(name, value)
    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.instrumentation.urllib import URLLibInstrumentor
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    attributes = {'service.instance.id': f'slot{slot}'}
    commit = version()
    if commit:
        attributes['service.version'] = commit
    # Resource.create adds OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES.
    resource = Resource.create(attributes)
    traces = TracerProvider(resource=resource)
    traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(traces)
    metrics.set_meter_provider(
        MeterProvider(resource=resource, metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())])
    )
    logs = LoggerProvider(resource=resource)
    logs.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(logs)
    # Only notable lines go to Loki (start, pauses, crashes, exit); every turn is a span already.
    handler = LoggingHandler(logger_provider=logs)
    handler.addFilter(lambda record: getattr(record, 'notable', False))
    logger.addHandler(handler)
    # Requests to the gateway become CLIENT spans and carry traceparent to it.
    URLLibInstrumentor().instrument()
    watch_queues(database)
    return True
