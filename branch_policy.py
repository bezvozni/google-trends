"""Explicit expansion cuts over a cycle-safe graph rooted at seed queries."""
from contextlib import closing
import json
import os
import sqlite3
import time
from pathlib import Path

VERSION = 1
REACHABLE = """WITH RECURSIVE reachable(term) AS (
    SELECT term FROM branch_root
    UNION
    SELECT e.child FROM edge e JOIN reachable r ON e.parent=r.term
    WHERE NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=e.parent AND p.blocked=1)
) """


def initialize(db):
    # Additive and transactional: legacy queue states, attempts and results are untouched.
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS branch_root(term TEXT PRIMARY KEY)')
        db.execute('CREATE TABLE IF NOT EXISTS branch_policy(term TEXT PRIMARY KEY, blocked INTEGER NOT NULL CHECK(blocked IN (0,1)), updated REAL NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS edge_child ON edge(child)')
        if not db.execute("SELECT 1 FROM setting WHERE key='branch_policy_version'").fetchone():
            db.execute('INSERT OR IGNORE INTO branch_root SELECT term FROM query WHERE parent IS NULL')
            db.execute("INSERT INTO setting VALUES('branch_policy_version',?)", (str(VERSION),))


def prepare(path):
    """Online backup including committed WAL, then install additive tables once."""
    path = Path(path)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    backup = None
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='branch_policy'").fetchone():
            folder = path.parent / 'backups'
            folder.mkdir(exist_ok=True)
            backup = folder / ('before-branch-policy-%d.sqlite' % time.time_ns())
            with closing(sqlite3.connect(backup)) as target:
                db.backup(target, pages=256, sleep=0.01)
                if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Backup integrity check failed')
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='edge'").fetchone():
                initialize(db)
        return backup
    finally:
        db.close()


def open_db(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def reachable(db):
    return {r[0] for r in db.execute(REACHABLE + 'SELECT term FROM reachable')}


def heartbeat(db):
    with db:
        db.execute("INSERT OR REPLACE INTO setting VALUES('branch_policy_runtime',?)",
                   (json.dumps(dict(version=VERSION, pid=os.getpid(), seen=time.time())),))


def runtime(db):
    row = db.execute("SELECT value FROM setting WHERE key='branch_policy_runtime'").fetchone()
    value = json.loads(row[0]) if row else {}
    value['paused'] = db.execute("SELECT 1 FROM setting WHERE key='maintenance_pause' AND value='1'").fetchone() is not None
    value['ready'] = value.get('version') == VERSION and (value['paused'] or time.time()-value.get('seen', 0) < 120)
    return value


def set_blocked(db, term, blocked):
    if type(blocked) is not bool:
        raise ValueError('blocked must be boolean')
    with db:
        if not db.execute('SELECT 1 FROM query WHERE term=?', (term,)).fetchone():
            raise KeyError(term)
        db.execute('INSERT INTO branch_policy VALUES(?,?,?) ON CONFLICT(term) DO UPDATE SET blocked=excluded.blocked,updated=excluded.updated',
                   (term, int(blocked), time.time()))
    # Never reset done/failed work or remove edges/results. A running request finishes.


def stats(db):
    allowed = reachable(db)
    total = db.execute('SELECT count(*) FROM query').fetchone()[0]
    now = time.time()
    return dict(nodes=total, edges=db.execute('SELECT count(*) FROM edge').fetchone()[0],
        reachable=len(allowed), paused=total-len(allowed),
        blocked=db.execute('SELECT count(*) FROM branch_policy WHERE blocked=1').fetchone()[0],
        queries=dict(db.execute('SELECT state,count(*) FROM query GROUP BY state')),
        discovery=dict(db.execute('SELECT state,count(*) FROM discovery GROUP BY state')),
        batches=db.execute('SELECT count(*) FROM batch').fetchone()[0],
        points=db.execute('SELECT count(*) FROM series').fetchone()[0],
        new_hour=db.execute('SELECT count(*) FROM query WHERE added>=?', (now-3600,)).fetchone()[0],
        new_day=db.execute('SELECT count(*) FROM query WHERE added>=?', (now-86400,)).fetchone()[0],
        last_result=db.execute('SELECT max(fetched) FROM batch').fetchone()[0],
        runtime=runtime(db), updated=now)


def search(db, text='', mode='all', offset=0, limit=60):
    allowed = reachable(db)
    # instr treats user input literally, including %, _, quotes and non-ASCII.
    rows = db.execute("""SELECT q.*,coalesce(p.blocked,0) blocked,d.state discovery_state,
        (SELECT count(*) FROM edge WHERE parent=q.term) children,
        (SELECT count(*) FROM edge WHERE child=q.term) parents,
        (SELECT count(*) FROM batch WHERE term=q.term) batches
        FROM query q LEFT JOIN branch_policy p USING(term) LEFT JOIN discovery d USING(term)
        WHERE instr(q.term,?)>0 ORDER BY q.term""", (text.lower(),)).fetchall()
    import weights
    measured=weights.values(db)
    rows = [dict(r, reachable=r['term'] in allowed, weight=measured.get(r['term'])) for r in rows]
    rows.sort(key=lambda r: (r['weight'] is None, -(r['weight']['score'] if r['weight'] else 0), r['term']))
    if mode == 'blocked': rows = [r for r in rows if r['blocked']]
    elif mode == 'paused': rows = [r for r in rows if not r['reachable']]
    elif mode == 'roots':
        roots = {r[0] for r in db.execute('SELECT term FROM branch_root')}
        rows = [r for r in rows if r['term'] in roots]
    elif mode != 'all': raise ValueError('Unknown filter')
    return dict(total=len(rows), offset=offset, items=rows[offset:offset+limit])


def node(db, term):
    row = db.execute('SELECT q.*,d.state discovery_state,d.attempts discovery_attempts,coalesce(p.blocked,0) blocked FROM query q LEFT JOIN discovery d USING(term) LEFT JOIN branch_policy p USING(term) WHERE q.term=?', (term,)).fetchone()
    if row is None: raise KeyError(term)
    allowed = reachable(db)
    result = dict(row, reachable=term in allowed)
    import weights
    result['weight']=weights.values(db).get(term)
    result['root'] = bool(db.execute('SELECT 1 FROM branch_root WHERE term=?', (term,)).fetchone())
    for label, column, other in [('parents', 'child', 'parent'), ('children', 'parent', 'child')]:
        result[label] = [dict(r, reachable=r['term'] in allowed) for r in db.execute(
            f'SELECT e.{other} term,e.discovered,q.state,coalesce(p.blocked,0) blocked FROM edge e LEFT JOIN query q ON q.term=e.{other} LEFT JOIN branch_policy p ON p.term=e.{other} WHERE e.{column}=? ORDER BY e.{other}', (term,))]
    descendants = {r[0] for r in db.execute('WITH RECURSIVE descendants(term) AS (SELECT child FROM edge WHERE parent=? UNION SELECT e.child FROM edge e JOIN descendants d ON e.parent=d.term) SELECT term FROM descendants', (term,))} - {term}
    result['descendants'] = len(descendants)
    result['reachable_descendants'] = len(descendants & allowed)
    # Preview the exact extra loss of reachability, preserving existing policy.
    preview = REACHABLE.replace('WHERE NOT EXISTS', 'WHERE e.parent<>? AND NOT EXISTS')
    after = {r[0] for r in db.execute(preview + 'SELECT term FROM reachable', (term,))}
    result['cut_pauses'] = len(allowed - after)
    result['results'] = [dict(r) for r in db.execute('SELECT b.id,b.fetched,b.geo,b.timeframe,b.rows,count(s.date) points,sum(CASE WHEN s.partial=0 THEN 1 ELSE 0 END) complete_periods,avg(CASE WHEN s.partial=0 THEN s.value END) mean,min(s.date) start,max(s.date) end FROM batch b LEFT JOIN series s ON s.batch_id=b.id WHERE b.term=? GROUP BY b.id ORDER BY b.fetched DESC LIMIT 10', (term,))]
    latest = result['results'][0]['id'] if result['results'] else None
    result['series'] = [dict(r) for r in db.execute('SELECT date,value,partial FROM series WHERE batch_id=? ORDER BY date', (latest,))] if latest else []
    result['new_children_hour'] = db.execute('SELECT count(*) FROM query WHERE parent=? AND added>=?', (term,time.time()-3600)).fetchone()[0]
    return result
