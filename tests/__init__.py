"""Offline tests, grouped by area; run from the repository root."""
import os

# The worker's main() would send OpenTelemetry to 127.0.0.1:4318 (ADR-0022): tests never do.
# tests/otel_memory.py records spans and metrics in memory instead.
os.environ['OTEL_SDK_DISABLED'] = 'true'
