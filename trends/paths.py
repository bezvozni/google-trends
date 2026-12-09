"""Where the code is and where its working data lives (issue #4).

- ``ROOT``: the repository folder.
- ``DATA``: working data outside git (ADR-0002): logs, locks, UI state, one-off
  collections and imports. Environment ``TRENDS_DATA_DIR``; default ``ROOT/data``.
- ``QUEUE``: the queue worker's folder in ``DATA`` (logs, slot locks, seeds.txt).
- ``database()``: the queue database. Environment ``TRENDS_DB``; default
  ``QUEUE/trends.sqlite``.

A development copy sets ``TRENDS_DATA_DIR`` (and, if it needs, ``TRENDS_DB``) to
its own folder, so it never shares a database, a lock or a log with the stable
collector (see docs/queue.md, «Разработка рядом со стабильным сборщиком»).
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def data_dir(environ=os.environ):
    value = environ.get('TRENDS_DATA_DIR', '').strip()
    return Path(value).expanduser().resolve() if value else ROOT / 'data'


DATA = data_dir()
QUEUE = DATA / 'queue'


def database(queue=None, environ=os.environ):
    """The queue database: TRENDS_DB when set, else trends.sqlite in the queue folder."""
    value = environ.get('TRENDS_DB', '').strip()
    if value:
        return Path(value).expanduser().resolve()
    return Path(queue if queue is not None else QUEUE) / 'trends.sqlite'
