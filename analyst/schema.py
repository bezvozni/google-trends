"""The analyst's own tables. Nothing else in the database is created or changed."""
import sqlite3

import mark_store

TABLES = ('verdict', 'analyst_state', 'root_topic', 'node_vector', 'mark', 'decision')   # mark is shared (#80)

SCHEMA = '''
CREATE TABLE IF NOT EXISTS verdict(  -- archive: written until #80 part 3; read once to fill mark and decision
    term TEXT NOT NULL,
    root TEXT NOT NULL,
    overlap REAL,          -- Jaccard(related children of the parent, root cloud); informational
    embed REAL,            -- cosine of the term to the root cloud centroid
    judge_label TEXT,      -- yes | adjacent | no, when the judge answered
    judge_p REAL,          -- judge probability of its label
    tier TEXT NOT NULL,    -- main | lower | grey (grey = waiting for the judge)
    reason TEXT NOT NULL,  -- depth | embed_high | embed_low | judge | awaiting_judge | neighbour: <term> (<cosine>)
    judge TEXT,            -- judge model id, e.g. jev-1.14.0 (for a neighbour: the model that answered it)
    judged_at REAL NOT NULL,
    PRIMARY KEY(term, root));
CREATE INDEX IF NOT EXISTS verdict_tier ON verdict(tier);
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
    mark_store.initialize(db)
    db.execute('BEGIN IMMEDIATE')
    try:
        # The collector expands tiers up to open_tier (main = 1); see analyst/tiers.py.
        db.execute("INSERT OR IGNORE INTO analyst_state VALUES('open_tier', '1', strftime('%s','now'))")
        marks.backfill(db)   # verdicts written before #80 leave their facts in mark, once
        # A new decision table starts from the verdicts' tiers, so the collector expands the same
        # nodes before the first decision run as after the last verdict run (#80).
        if db.execute("SELECT 1 FROM analyst_state WHERE key='decision_seeded'").fetchone() is None:
            db.execute("INSERT OR IGNORE INTO decision SELECT term, root, tier, 'verdict ' || reason, judged_at FROM verdict")
            db.execute("INSERT INTO analyst_state VALUES('decision_seeded', 'true', strftime('%s','now'))")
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
        decide.refresh(db, now)   # the collector stops expanding by the old answers at once
    return stale
