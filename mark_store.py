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

# One row per query with its facts side by side, for reading (DB Browser, panel).
# Facts of the query's own root; root-free facts (root='') next to them.
VIEW = '''
DROP VIEW IF EXISTS query_mark;
CREATE VIEW query_mark AS
SELECT q.term, q.depth, e.root,
       e.value AS embed, o.value AS overlap,
       j.label AS jev, j.value AS jev_p, j.version AS jev_version,
       n.label AS neighbour, n.detail AS neighbour_of, n.value AS neighbour_cos,
       c.value AS cpc, v.value AS volume, s.value AS serp_score
FROM query q
LEFT JOIN mark e ON e.term=q.term AND e.name='embed'
LEFT JOIN mark o ON o.term=q.term AND o.root=e.root AND o.name='overlap'
LEFT JOIN mark j ON j.term=q.term AND j.root=e.root AND j.name='jev'
LEFT JOIN mark n ON n.term=q.term AND n.root=e.root AND n.name='jev_neighbour'
LEFT JOIN mark c ON c.term=q.term AND c.root='' AND c.name='cpc'
LEFT JOIN mark v ON v.term=q.term AND v.root='' AND v.name='volume'
LEFT JOIN mark s ON s.term=q.term AND s.root='' AND s.name='serp_score';
'''

COLUMNS = ('term', 'root', 'name', 'value', 'label', 'detail', 'source', 'version', 'at')


def initialize(db):
    db.executescript(SCHEMA)
    has_query = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query'").fetchone()
    if has_query:
        db.executescript(VIEW)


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
