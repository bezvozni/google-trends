"""The analyst's own tables. The queue's schema, the shared mark table included, is trends/db/schema.py."""

import sqlite3

from trends.db import schema

TABLES = ('analyst_state', 'root_topic', 'node_vector', 'mark', 'decision')  # mark is shared (#80)
LEGACY = ('verdict',)  # read once by migrate, then dropped (#87)

SCHEMA = '''
CREATE TABLE IF NOT EXISTS decision(  -- the tier the collector reads, set by analyst/decide.py (#80)
    term TEXT NOT NULL,
    root TEXT NOT NULL,
    tier TEXT NOT NULL,    -- main | lower | grey
    rule TEXT NOT NULL,    -- rule name and the fact that decided, e.g. "cascade-b jev:yes"
    decided_at REAL NOT NULL,
    PRIMARY KEY(term, root));
CREATE INDEX IF NOT EXISTS decision_tier ON decision(tier);
CREATE TABLE IF NOT EXISTS analyst_state(key TEXT PRIMARY KEY, value TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS root_topic(  -- what a root's research topic means, put in the judge question
    root TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS node_vector(  -- embedding of a node, unit length, float16 (issue #54)
    term TEXT PRIMARY KEY,
    model TEXT NOT NULL,   -- embedding model id; another model's vectors are encoded again
    vector BLOB NOT NULL);
'''


def connect(path):
    """A connection that waits for the collector's writes instead of failing."""
    db = sqlite3.connect(path, timeout=30)
    db.execute('PRAGMA busy_timeout=30000')
    return db


def migrate(db):
    from . import marks

    db.executescript(SCHEMA)
    schema.ensure_mark(db)
    db.execute('BEGIN IMMEDIATE')
    try:
        # The collector expands tiers up to open_tier (main = 1); see analyst/tiers.py.
        db.execute("INSERT OR IGNORE INTO analyst_state VALUES('open_tier', '1', strftime('%s','now'))")
        # The table before #80 held facts and tiers together: its facts go to mark, its
        # tiers seed decision (the collector expands the same nodes), then it is dropped (#87).
        # A base already moved by #82/#84 (flags set) kept verdict as a stale archive: copying it
        # again would bring back rows of nodes moved to another root since then. Drop it as it is.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdict'").fetchone():
            done = {
                k
                for (k,) in db.execute(
                    "SELECT key FROM analyst_state WHERE key IN ('marks_backfilled','decision_seeded')"
                )
            }
            if 'marks_backfilled' not in done:
                marks.from_old_table(db)
            if 'decision_seeded' not in done:
                db.execute(
                    "INSERT OR IGNORE INTO decision SELECT term, root, tier, 'verdict ' || reason, "
                    "judged_at FROM verdict"
                )
            db.execute('DROP TABLE verdict')
        db.execute("DELETE FROM analyst_state WHERE key IN ('marks_backfilled','decision_seeded')")  # flags of #82/#84
        db.commit()
    except BaseException:
        db.rollback()
        raise


def topics(db):
    """root -> description of its research topic."""
    return dict(db.execute('SELECT root,description FROM root_topic'))


def answered_question(db):
    """The Jev question version the stored answers belong to: set by the last run with a
    judge (question_version); none stored means answers from before versions (#67), 1.
    A run without a key leaves older answers in force (#74), so they keep their version."""
    row = db.execute("SELECT value FROM analyst_state WHERE key='judge_question'").fetchone()
    return row[0] if row else '1'


def _stale_answers(db, root=None):
    """Jev answers (own and neighbours') not under the current question and description."""
    question = answered_question(db)
    described = topics(db)
    from . import marks

    sql = "SELECT root, version FROM mark WHERE name IN ('jev','jev_neighbour')"
    rows = db.execute(sql + (' AND root=?' if root is not None else ''), (() if root is None else (root,))).fetchall()
    return sum(1 for r, v in rows if v != marks.jev_version(described.get(r), question))


def question_version(db, version, now):
    """Store the Jev question version the run asks under; answers given to another version
    become stale (their marks stay, the decision no longer counts them, the cascade asks
    those nodes again). Returns how many answers are stale now."""
    migrate(db)
    db.execute('BEGIN IMMEDIATE')
    try:
        row = db.execute("SELECT value FROM analyst_state WHERE key='judge_question'").fetchone()
        changed = row is None or row[0] != str(version)
        if changed:
            db.execute("INSERT OR REPLACE INTO analyst_state VALUES('judge_question',?,?)", (str(version), now))
        stale = _stale_answers(db) if changed else 0
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if stale:
        from . import decide

        decide.refresh(db, now)
    return stale


def set_topic(db, root, description, now):
    """Store the description. Jev answers given under the old one (and neighbours' copies)
    become stale: their marks stay with the old version, those nodes are grey and asked
    anew on the next run; facts that do not depend on the description (embeddings) stay
    in force; decisions are made again at once. Returns the number of answers this
    change made stale (0 when the text is the same).
    """
    migrate(db)
    db.execute('BEGIN IMMEDIATE')
    try:
        old = db.execute('SELECT description FROM root_topic WHERE root=?', (root,)).fetchone()
        db.execute('INSERT OR REPLACE INTO root_topic VALUES(?,?,?)', (root, description, now))
        stale = _stale_answers(db, root) if old is None or old[0] != description else 0
        db.commit()
    except BaseException:
        db.rollback()
        raise
    if stale:
        from . import decide

        decide.refresh(db, now)  # the collector stops expanding by the old answers at once
    return stale
