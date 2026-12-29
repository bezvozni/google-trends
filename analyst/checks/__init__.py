"""Phrase checks by outside services (issue #20): who Google shows for a query, and what an ad click costs.

The experiment of issue #1 (``analyst/experiments/serp``, LOG.md 2026-12-09) found that two facts
tell a query where someone pays a person (freelancer, editor, agency) from a query for a tool:
the share of Google's organic top 10 that sells a person's work, and the CPC. This package
measures them for the most promising queries and stores them in the shared table ``mark``
(``root=''``, ``source`` = the service, ``version`` = the method), next to Jev's answer.

- ``providers.py``: one interface for every service; DataForSEO is the first.
- ``signals.py``: turns a results page and Google Ads figures into numbers; no network.
- ``run.py``: picks queries, keeps to the budget, writes marks; raw answers go to files.

Standard library only, like ``trends/db/mark_store.py``: it runs in the collector's or the
analyst's environment and never starts the collector. Run: ``python -m analyst.checks --help``.
"""
