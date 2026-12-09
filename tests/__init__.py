"""Offline tests, grouped by area; run from the repository root with ``python -m pytest`` (ADR-0026)."""

import os

# The worker's main() would send OpenTelemetry to 127.0.0.1:4318 (ADR-0022): tests never do.
# tests/otel_memory.py records spans and metrics in memory instead.
os.environ['OTEL_SDK_DISABLED'] = 'true'

# A test run never touches a real database: TRENDS_DB and TRENDS_DATA_DIR (#4) may point
# at the working one in the user's environment. Tests that need them pass environ= or
# start a subprocess with an environment of their own.
for name in ('TRENDS_DB', 'TRENDS_DATA_DIR'):
    os.environ.pop(name, None)
