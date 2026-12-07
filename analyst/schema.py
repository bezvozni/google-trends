"""The analyst's own tables. Nothing else in the database is created or changed."""
import sqlite3

TABLES = ('verdict', 'analyst_state')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS verdict(
    term TEXT NOT NULL,
    root TEXT NOT NULL,
    overlap REAL,          -- Jaccard(related children of the parent, root cloud); informational
    embed REAL,            -- cosine of the term to the root cloud centroid
    judge_label TEXT,      -- yes | adjacent | no, when the judge answered
    judge_p REAL,          -- judge probability of its label
    tier TEXT NOT NULL,    -- main | lower | grey (grey = waiting for the judge)
    reason TEXT NOT NULL,  -- depth | embed_high | embed_low | judge | awaiting_judge
    judge TEXT,            -- judge model id, e.g. jev-1.14.0
    judged_at REAL NOT NULL,
    PRIMARY KEY(term, root));
CREATE INDEX IF NOT EXISTS verdict_tier ON verdict(tier);
CREATE TABLE IF NOT EXISTS analyst_state(key TEXT PRIMARY KEY, value TEXT, updated REAL);
'''


def connect(path):
    """A connection that waits for the collector's writes instead of failing."""
    db = sqlite3.connect(path, timeout=30)
    db.execute('PRAGMA busy_timeout=30000')
    return db


def migrate(db):
    db.executescript(SCHEMA)
    # The collector expands tiers up to open_tier (main = 1); see analyst/tiers.py.
    db.execute("INSERT OR IGNORE INTO analyst_state VALUES('open_tier', '1', strftime('%s','now'))")
    db.commit()
