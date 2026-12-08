"""Explicit expansion cuts over a cycle-safe graph rooted at seed queries."""
from contextlib import closing
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

VERSION = 1
REACHABLE = """WITH RECURSIVE reachable(term) AS (
    SELECT term FROM branch_root
    UNION
    SELECT e.child FROM edge e JOIN reachable r ON e.parent=r.term
    WHERE NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=e.parent AND p.blocked=1)
) """
# Every writer of the reachability inputs bumps this counter in the same
# transaction (SQLite triggers), so a cached reachable set is exact.
GRAPH_TABLES = ('edge', 'branch_root', 'branch_policy')
_cache = {}
_cache_lock = threading.Lock()


def ensure_graph_version(db):
    """Install the change counter and the batch(term) index once; idempotent."""
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('trigger','index')")}
    wanted = {f'branch_graph_{t}_{e}' for t in GRAPH_TABLES for e in ('insert', 'update', 'delete')}
    if wanted <= names and 'batch_term' in names and db.execute(
            "SELECT 1 FROM setting WHERE key='branch_graph_version'").fetchone():
        return False
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if not db.execute("SELECT 1 FROM setting WHERE key='branch_graph_version'").fetchone():
            db.execute("INSERT OR REPLACE INTO setting VALUES('branch_graph_epoch',?)", (uuid.uuid4().hex,))
            db.execute("INSERT INTO setting VALUES('branch_graph_version','0')")
        for table in GRAPH_TABLES:
            for event in ('INSERT', 'UPDATE', 'DELETE'):
                db.execute(f'''CREATE TRIGGER IF NOT EXISTS branch_graph_{table}_{event.lower()}
                    AFTER {event} ON {table} BEGIN
                    UPDATE setting SET value=CAST(value AS INTEGER)+1 WHERE key='branch_graph_version';
                    END''')
        # /api/nodes counts batches per query; without it each row scans the whole table.
        db.execute('CREATE INDEX IF NOT EXISTS batch_term ON batch(term)')
    return True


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
    ensure_graph_version(db)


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
        elif db.execute("SELECT 1 FROM sqlite_master WHERE name='edge'").fetchone():
            ensure_graph_version(db)
        return backup
    finally:
        db.close()


def open_db(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _compute_reachable(db):
    return frozenset(r[0] for r in db.execute(REACHABLE + 'SELECT term FROM reachable'))


def _graph_key(db):
    """Cheap identity of the reachability inputs; None when the counter is absent."""
    rows = dict(db.execute("SELECT key,value FROM setting WHERE key IN ('branch_graph_epoch','branch_graph_version')").fetchall())
    if 'branch_graph_version' not in rows:
        return None
    # Counts guard against a database file restored underneath a running process.
    counts = tuple(db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in GRAPH_TABLES)
    path = db.execute('PRAGMA database_list').fetchone()[2]
    return path, rows.get('branch_graph_epoch'), rows['branch_graph_version'], counts


def reachable(db):
    """Terms reachable from roots without passing a blocked node; cached per graph version."""
    key = _graph_key(db)
    if key is None:
        return _compute_reachable(db)
    with _cache_lock:
        hit = _cache.get(key[0])
    if hit is not None and hit[0] == key:
        return hit[1]
    value = _compute_reachable(db)
    # Never cache inside a transaction that wrote: its uncommitted graph writes may be
    # rolled back, leaving the same version number for different committed content.
    # A read transaction on a connection that never wrote (each panel GET) sees only
    # committed data and may cache. Outside one a writer may commit between reads:
    # store only a stable snapshot.
    if (not db.in_transaction or db.total_changes == 0) and _graph_key(db) == key:
        with _cache_lock:
            _cache[key[0]] = (key, value)
    return value


def heartbeat(db):
    with db:
        db.execute("INSERT OR REPLACE INTO setting VALUES('branch_policy_runtime',?)",
                   (json.dumps(dict(version=VERSION, pid=os.getpid(), seen=time.time())),))


def runtime(db):
    """Whether the collector honours branch policy: every live worker runs this VERSION.

    Worker slots (issue #31) write their own rows; the single setting row stays for a
    worker of the previous version, which writes only that.
    """
    from trends.collector import worker_slots
    row = db.execute("SELECT value FROM setting WHERE key='branch_policy_runtime'").fetchone()
    value = json.loads(row[0]) if row else {}
    value['paused'] = db.execute("SELECT 1 FROM setting WHERE key='maintenance_pause' AND value='1'").fetchone() is not None
    legacy_live = time.time()-value.get('seen', 0) < 120
    ready = value.get('version') == VERSION and (value['paused'] or legacy_live)
    workers = worker_slots.workers(db)
    live = [w for w in workers if w['live']]
    if live:
        ready = all(w['version'] == VERSION for w in live)
    value['workers'] = workers
    value['ready'] = ready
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
    from trends.collector import weights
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
    from trends.collector import weights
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
