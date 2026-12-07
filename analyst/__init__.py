"""Topic analyst: decides which queue nodes stay on the root's topic.

Separate from the collector (ADR-0012): its own requirements and venv, it reads
the queue database and writes only its own tables (``decision``,
``analyst_state``, ``root_topic``, ``node_vector``) and its facts in the shared
table ``mark`` (issue #80); ``verdict`` is an archive of earlier runs. The collector never imports this package.
"""
