"""Related Trends queries: jobs, planning and saving. weights.step asks Google for them (ADR-0016)."""
import json
import time

from trends.db import branch_policy
from trends.db import claims
from trends.db.claims import write
from trends.db import serp_store
from trends.db import tiers

WINDOW = 'today 12-m'


def initialize(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS related_job(term TEXT PRIMARY KEY,state TEXT DEFAULT 'pending',ready REAL DEFAULT 0,attempts INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS related_response(id INTEGER PRIMARY KEY,parent TEXT,geo TEXT,window TEXT,fetched REAL,provider TEXT,payload TEXT);
    CREATE TABLE IF NOT EXISTS related_edge(response_id INTEGER,parent TEXT,child TEXT,kind TEXT,rank INTEGER,value REAL,formatted TEXT,PRIMARY KEY(response_id,kind,child));
    -- batch_jobs tests NOT EXISTS per related_job row; without this every row scanned the whole table.
    CREATE INDEX IF NOT EXISTS related_response_parent ON related_response(parent,geo,window);''')
    serp_store.initialize(db)


def parse(payload):
    """Top and rising queries of one related-queries widget, in rank order; ValueError when malformed."""
    lists = payload.get('default', {}).get('rankedList')
    if not isinstance(lists, list) or len(lists) != 2:
        raise ValueError('Unexpected related queries response')
    out = []
    for kind, group in zip(('trends_top', 'trends_rising'), lists):
        items = group.get('rankedKeyword', [])
        if not isinstance(items, list):
            raise ValueError('Invalid rankedKeyword')
        for rank, item in enumerate(items, 1):
            term = item.get('query')
            value = item.get('value')
            if not isinstance(term, str) or not term.strip():
                raise ValueError('Missing related query')
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
                raise ValueError('Invalid related score')
            out.append(dict(term=term, kind=kind, rank=rank, value=value, formatted=item.get('formattedValue')))
    return out


def save(db, q, term, depth, provider, payload, timeframe=WINDOW):
    """Store one response, its edges and new children together; returns (found, newly added terms)."""
    items = parse(payload)
    added = []
    with write(db):
        rid = db.execute('INSERT INTO related_response(parent,geo,window,fetched,provider,payload) VALUES(?,?,?,?,?,?)',
                         (term, 'US', timeframe, time.time(), provider, json.dumps(payload))).lastrowid
        for item in items:
            child = ' '.join(item['term'].lower().split())
            added.extend(q.enqueue(db, [child], term, depth + 1))
            db.execute('INSERT OR IGNORE INTO related_edge VALUES(?,?,?,?,?,?,?)',
                       (rid, term, child, item['kind'], item['rank'], item['value'], item['formatted']))
        db.execute("UPDATE related_job SET state='done' WHERE term=?", (term,))
        q.clear_network(db, 'related', [term])
    return len(items), added


def batch_jobs(db, terms=None, limit=64, owner=None):
    now = time.time()
    owner = owner or claims.DEFAULT_OWNER
    window = db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
    return db.execute(branch_policy.REACHABLE + f"""
        SELECT j.*, x.depth FROM related_job j JOIN query x USING(term)
        JOIN reachable USING(term) LEFT JOIN weight w USING(term)
        WHERE j.ready<=? AND j.state!='failed'
          AND (? OR j.term IN (SELECT value FROM json_each(?)))
          AND NOT EXISTS (
              SELECT 1 FROM related_response s
              WHERE s.parent=j.term AND s.geo='US' AND s.window=?
          )
          AND NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=j.term AND p.blocked=1)
          AND {claims.free('related', 'j.term')}
          AND {tiers.gate(db, 'j.term', 'x.depth')}
        ORDER BY {serp_store.fiverr_priority('j.term')} DESC,
                 w.value DESC, x.depth, j.attempts, x.added, j.term
        LIMIT ?
    """, (now, terms is None, json.dumps(terms or []), window, now, owner,
          now - serp_store.FRESH_SECONDS, limit))


def still_needed(db, window, seen=None):
    """Check after a claim: no saved response yet and the job unchanged since it was planned.

    seen maps term -> (state, ready, attempts) as read when planning; a job another
    worker finished or failed in between is not asked again at once.
    """
    def check(term):
        if db.execute("SELECT 1 FROM related_response WHERE parent=? AND geo='US' AND window=?",
                      (term, window)).fetchone():
            return False
        if seen is None:
            return True
        row = db.execute('SELECT state,ready,attempts FROM related_job WHERE term=?', (term,)).fetchone()
        return row is not None and tuple(row) == seen[term]
    return check
