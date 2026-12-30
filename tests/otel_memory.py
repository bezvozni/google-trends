"""In-memory OpenTelemetry for tests: the spans and metrics the code made, never sent anywhere.

A process has one global tracer and meter provider, so this module installs them
once. ``Recorded()`` forgets what earlier tests made; ``spans()`` and ``points()``
read what came after.
"""

import os
from unittest.mock import patch

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

EXPORTER = InMemorySpanExporter()
READER = InMemoryMetricReader()


def _install():
    # tests/__init__.py disables the SDK for main(); these providers read it when made.
    with patch.dict(os.environ, {'OTEL_SDK_DISABLED': 'false'}):
        traces = TracerProvider()
        traces.add_span_processor(SimpleSpanProcessor(EXPORTER))
        trace.set_tracer_provider(traces)
        metrics.set_meter_provider(MeterProvider(metric_readers=[READER]))


_install()


class Recorded:
    """What the code made since this object was created."""

    def __init__(self):
        EXPORTER.clear()
        self.before = self._sums()

    def spans(self, name=None):
        return [span for span in EXPORTER.get_finished_spans() if name is None or span.name == name]

    @staticmethod
    def _sums():
        data = READER.get_metrics_data()
        totals = {}
        for resource in data.resource_metrics if data else ():
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    for point in metric.data.data_points:
                        key = (metric.name, tuple(sorted(point.attributes.items())))
                        totals[key] = point.count if hasattr(point, 'bucket_counts') else point.value
        return totals

    @staticmethod
    def bounds(name):
        """The bucket boundaries of a histogram: one tuple per distinct set."""
        data = READER.get_metrics_data()
        return {
            tuple(point.explicit_bounds)
            for resource in (data.resource_metrics if data else ())
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == name
            for point in metric.data.data_points
        }

    def points(self, name):
        """{attributes: value} of a counter (its sum) or histogram (its count), since creation."""
        result = {}
        for (metric, attributes), value in self._sums().items():
            if metric != name:
                continue
            change = value - self.before.get((metric, attributes), 0)
            if change:
                result[attributes] = change
        return result
