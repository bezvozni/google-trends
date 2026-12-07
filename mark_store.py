"""Markup: facts about queries, kept next to them (issue #80).

A mark is one measured fact about a query: its embedding similarity to a root's
topic, Jev's answer, a neighbour's answer, Google's results page, CPC or volume.
Marks are data, like the queries themselves. They are written by whoever measures
them (the analyst for embeddings and Jev, the SERP/CPC collectors for theirs), kept
and recomputed on their own, and never depend on the rules that decide which tier
the collector expands. Those rules read marks; they do not write them.

One row per (term, root, name); a newer measurement replaces the older one.
``root`` is '' for facts that do not depend on a root (CPC, volume, results page).
``version`` says under which question, description or method the fact was
measured, so a reader can tell a stale fact from a current one instead of the
fact being deleted.

Standard library only: the collector, the analyst and the SERP collectors all use it.
"""

SCHEMA = '''
CREATE TABLE IF NOT EXISTS mark(
    term TEXT NOT NULL,
    root TEXT NOT NULL DEFAULT '',   -- '' when the fact does not depend on a root
    name TEXT NOT NULL,              -- embed, overlap, jev, jev_neighbour, serp_*, cpc, volume, ...
    value REAL,                      -- the number: cosine, probability, share, price, ...
    label TEXT,                      -- a category: yes | adjacent | no, ...
    detail TEXT,                     -- extra text: the neighbour a label was taken from, ...
    source TEXT,                     -- who measured it: model or service id
    version TEXT,                    -- question/description/method version it was measured under
    at REAL NOT NULL,                -- when it was measured (unix seconds)
    PRIMARY KEY(term, root, name));
CREATE INDEX IF NOT EXISTS mark_name ON mark(name, root);
'''

COLUMNS = ('term', 'root', 'name', 'value', 'label', 'detail', 'source', 'version', 'at')


def initialize(db):
    db.executescript(SCHEMA)


def put(db, rows):
    """Store marks; rows are tuples in COLUMNS order. The caller owns the transaction."""
    db.executemany('INSERT OR REPLACE INTO mark(%s) VALUES(%s)' % (','.join(COLUMNS), ','.join('?' * len(COLUMNS))),
                   rows)


def read(db, name, root=None):
    """{(term, root): row dict} of one mark name, optionally of one root."""
    sql = 'SELECT %s FROM mark WHERE name=?' % ','.join(COLUMNS)
    args = [name]
    if root is not None:
        sql += ' AND root=?'
        args.append(root)
    return {(r[0], r[1]): dict(zip(COLUMNS, r)) for r in db.execute(sql, args)}
