"""Topic analyst: decides which queue nodes stay on the root's topic.

Separate from the collector (ADR-0012): its own requirements and venv, it reads
the queue database and writes only its own tables ``verdict`` and
``analyst_state``. The collector never imports this package.
"""
