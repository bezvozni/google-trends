"""The queue database schema, in one place, with numbered migrations (refactoring R3, ADR-0024).

Every table, index, trigger and view the collector, the panel and the SERP checks
use is created here. ``PRAGMA user_version`` says which migrations a database has
run; ``migrate`` runs the missing ones in one write transaction, so a database is
never left half migrated and two processes never migrate it twice.

Migration 1 is the baseline: it brings any earlier database (made by the modules'
own ``initialize`` functions before R3) and an empty file to the same schema. Every
statement in it is idempotent. Migration 2 drops what the removed VPN Hub left.

The analyst keeps its own tables in ``analyst/schema.py``: it is a separate,
swappable module (ADR-0012); the collector reads only its ``decision`` table.

A new schema change is a new migration appended to ``MIGRATIONS``; a migration
that has shipped is never edited.
"""

import datetime
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

TABLES = (
    # Queries, their timelines and the shared settings.
    '''CREATE TABLE IF NOT EXISTS query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER,
        state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, added REAL, updated REAL,
        ready_at REAL DEFAULT 0, owner TEXT, lease_until REAL)''',
    '''CREATE TABLE IF NOT EXISTS batch(id INTEGER PRIMARY KEY, term TEXT, provider TEXT,
        fetched REAL, geo TEXT, timeframe TEXT, rows INTEGER, discovery_error TEXT)''',
    '''CREATE TABLE IF NOT EXISTS series(batch_id INTEGER, date TEXT, value REAL, partial INTEGER,
        PRIMARY KEY(batch_id, date))''',
    'CREATE TABLE IF NOT EXISTS setting(key TEXT PRIMARY KEY, value TEXT)',
    # Workers: leases on tasks (ADR-0006), slots (ADR-0008), pauses and failure streaks.
    '''CREATE TABLE IF NOT EXISTS claim(kind TEXT NOT NULL, term TEXT NOT NULL,
        owner TEXT NOT NULL, lease_until REAL NOT NULL, PRIMARY KEY(kind, term))''',
    '''CREATE TABLE IF NOT EXISTS worker(slot INTEGER PRIMARY KEY, pid INTEGER,
        version INTEGER, started REAL, seen REAL, phase TEXT)''',
    # Key 'gateway' is the pause of every slot, 'gateway:w<N>' one slot's own (ADR-0007).
    'CREATE TABLE IF NOT EXISTS route_pause(key TEXT PRIMARY KEY, until REAL)',
    # Consecutive 502/transient failures per task (kind: query, discovery, related, weight).
    '''CREATE TABLE IF NOT EXISTS network_streak(kind TEXT, term TEXT, count INTEGER,
        PRIMARY KEY(kind, term))''',
    # Suggestions graph and the cuts over it.
    'CREATE TABLE IF NOT EXISTS edge(parent TEXT, child TEXT, discovered REAL, PRIMARY KEY(parent, child))',
    '''CREATE TABLE IF NOT EXISTS discovery(term TEXT PRIMARY KEY, state TEXT DEFAULT 'pending',
        ready_at REAL DEFAULT 0, attempts INTEGER DEFAULT 0)''',
    'CREATE TABLE IF NOT EXISTS branch_root(term TEXT PRIMARY KEY)',
    '''CREATE TABLE IF NOT EXISTS branch_policy(term TEXT PRIMARY KEY,
        blocked INTEGER NOT NULL CHECK(blocked IN (0,1)), updated REAL NOT NULL)''',
    # Comparable weights.
    '''CREATE TABLE IF NOT EXISTS weight(term TEXT PRIMARY KEY, value REAL, low REAL, high REAL,
        anchor TEXT, measured REAL, status TEXT)''',
    '''CREATE TABLE IF NOT EXISTS comparison(id INTEGER PRIMARY KEY, term TEXT, anchor TEXT,
        window TEXT, provider TEXT, measured REAL, payload TEXT)''',
    'CREATE TABLE IF NOT EXISTS weight_retry(term TEXT PRIMARY KEY, ready REAL, attempts INTEGER)',
    '''CREATE TABLE IF NOT EXISTS calibration(term TEXT, amount REAL, unit TEXT, geo TEXT,
        window TEXT, source TEXT, recorded REAL)''',
    # Related queries.
    '''CREATE TABLE IF NOT EXISTS related_job(term TEXT PRIMARY KEY, state TEXT DEFAULT 'pending',
        ready REAL DEFAULT 0, attempts INTEGER DEFAULT 0)''',
    '''CREATE TABLE IF NOT EXISTS related_response(id INTEGER PRIMARY KEY, parent TEXT, geo TEXT,
        window TEXT, fetched REAL, provider TEXT, payload TEXT)''',
    '''CREATE TABLE IF NOT EXISTS related_edge(response_id INTEGER, parent TEXT, child TEXT, kind TEXT,
        rank INTEGER, value REAL, formatted TEXT, PRIMARY KEY(response_id, kind, child))''',
    # Google Search observations.
    '''CREATE TABLE IF NOT EXISTS serp_check(
        term TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
        checked_at REAL NOT NULL, claim_id TEXT NOT NULL,
        source_id TEXT UNIQUE, location TEXT,
        organic TEXT, ads TEXT, fiverr_rank INTEGER, error TEXT,
        PRIMARY KEY(term, day))''',
    # Markup: facts about queries (issue #80); see trends/db/mark_store.py.
    '''CREATE TABLE IF NOT EXISTS mark(
        term TEXT NOT NULL,
        root TEXT NOT NULL DEFAULT '',   -- '' when the fact does not depend on a root
        name TEXT NOT NULL,              -- embed, overlap, jev, jev_neighbour, serp_*, cpc, volume, ...
        value REAL,                      -- the number: cosine, probability, share, price, ...
        label TEXT,                      -- a category: yes | adjacent | no, ...
        detail TEXT,                     -- extra text: the neighbour a label was taken from, ...
        source TEXT,                     -- who measured it: model or service id
        version TEXT,                    -- question/description/method version it was measured under
        at REAL NOT NULL,                -- when it was measured (unix seconds)
        PRIMARY KEY(term, root, name))''',
)

INDEXES = (
    'CREATE INDEX IF NOT EXISTS comparison_term_latest ON comparison(term, id DESC)',
    # batch_jobs tests NOT EXISTS per related_job row; without this every row scanned the whole table.
    'CREATE INDEX IF NOT EXISTS related_response_parent ON related_response(parent, geo, window)',
    'CREATE INDEX IF NOT EXISTS edge_child ON edge(child)',
    # /api/nodes counts batches per query; without it each row scans the whole table.
    'CREATE INDEX IF NOT EXISTS batch_term ON batch(term)',
    'CREATE INDEX IF NOT EXISTS mark_name ON mark(name, root)',
)

# Every writer of the reachability inputs bumps branch_graph_version in the same
# transaction, so branch_policy.reachable can cache the reachable set exactly (ADR-0005).
GRAPH_TABLES = ('edge', 'branch_root', 'branch_policy')
GRAPH_TRIGGERS = tuple(
    f'''CREATE TRIGGER IF NOT EXISTS branch_graph_{table}_{event.lower()} AFTER {event} ON {table} BEGIN
        UPDATE setting SET value=CAST(value AS INTEGER)+1 WHERE key='branch_graph_version'; END'''
    for table in GRAPH_TABLES
    for event in ('INSERT', 'UPDATE', 'DELETE')
)

# A deleted branch leaves 'branch_deleted:<term>' in setting; these gates keep any
# writer, also an old one, from inserting it again (trends/panel/branch_delete.py).
DELETED_TABLES = ('query', 'discovery', 'branch_root', 'related_job', 'weight', 'weight_retry')
DELETE_GATES = tuple(
    f'''CREATE TRIGGER IF NOT EXISTS deleted_{table}_insert BEFORE INSERT ON {table}
        WHEN EXISTS(SELECT 1 FROM setting WHERE key='branch_deleted:'||NEW.term)
        BEGIN SELECT RAISE(IGNORE); END'''
    for table in DELETED_TABLES
) + (
    '''CREATE TRIGGER IF NOT EXISTS deleted_edge_insert BEFORE INSERT ON edge
        WHEN EXISTS(SELECT 1 FROM setting WHERE key='branch_deleted:'||NEW.parent
                    OR key='branch_deleted:'||NEW.child)
        BEGIN SELECT RAISE(IGNORE); END''',
)

# One row per query with its facts side by side, for reading (DB Browser, panel).
# Facts of the query's own root; root-free facts (root='') next to them.
QUERY_MARK = '''CREATE VIEW query_mark AS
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
LEFT JOIN mark s ON s.term=q.term AND s.root='' AND s.name='serp_score' '''


def _baseline(db):
    """1: the schema as the modules built it before R3, for an empty file or any earlier database."""
    for statement in TABLES:
        db.execute(statement)
    # Databases from before the worker leases (#30) lack these query columns.
    columns = {r[1] for r in db.execute('PRAGMA table_info(query)')}
    for column, kind in (('ready_at', 'REAL DEFAULT 0'), ('owner', 'TEXT'), ('lease_until', 'REAL')):
        if column not in columns:
            db.execute(f'ALTER TABLE query ADD COLUMN {column} {kind}')
    for statement in INDEXES:
        db.execute(statement)
    setting = lambda key: db.execute('SELECT 1 FROM setting WHERE key=?', (key,)).fetchone()  # noqa: E731
    # The suggestions graph came after the queue: its edges and tasks start from the queries.
    db.execute('INSERT OR IGNORE INTO edge SELECT parent,term,added FROM query WHERE parent IS NOT NULL')
    db.execute('INSERT OR IGNORE INTO discovery(term) SELECT term FROM query')
    if not setting('graph_migrated'):
        # Discovery that already succeeded together with a timeline is not repeated.
        db.execute("""UPDATE discovery SET state='done' WHERE term IN (SELECT q.term FROM query q
            JOIN batch b ON b.term=q.term WHERE q.depth<2 AND b.discovery_error IS NULL)""")
        db.execute("INSERT INTO setting VALUES('graph_migrated','1')")
    if not setting('branch_policy_version'):
        db.execute('INSERT OR IGNORE INTO branch_root SELECT term FROM query WHERE parent IS NULL')
        db.execute("INSERT INTO setting VALUES('branch_policy_version','1')")
    if not setting('weight_window'):
        end = datetime.date.today() - datetime.timedelta(days=1)
        db.execute("INSERT INTO setting VALUES('weight_window',?)", (f'{end - datetime.timedelta(days=365)} {end}',))
    if not setting('branch_graph_version'):
        db.execute("INSERT OR REPLACE INTO setting VALUES('branch_graph_epoch',?)", (uuid.uuid4().hex,))
        db.execute("INSERT INTO setting VALUES('branch_graph_version','0')")
    for statement in GRAPH_TRIGGERS + DELETE_GATES:
        db.execute(statement)
    db.execute('DROP VIEW IF EXISTS query_mark')
    db.execute(QUERY_MARK)


def ensure_mark(db):
    """The shared mark table and its view alone, for the analyst (it creates no queue tables)."""
    db.execute(TABLES[-1])
    db.execute(INDEXES[-1])
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query'").fetchone():
        db.execute('DROP VIEW IF EXISTS query_mark')
        db.execute(QUERY_MARK)


def _drop_hub(db):
    """2: the VPN Hub is gone (#1, #73): its per-route pauses, busy routes and route health."""
    db.execute('DROP TABLE IF EXISTS hub_busy_route')
    db.execute('DROP TABLE IF EXISTS route_health')
    db.execute("DELETE FROM route_pause WHERE key<>'gateway' AND key NOT LIKE 'gateway:%'")


MIGRATIONS = (_baseline, _drop_hub)
LATEST = len(MIGRATIONS)


def version(db):
    return db.execute('PRAGMA user_version').fetchone()[0]


def migrate(db):
    """Run the migrations this database has not run yet; returns the versions it ran."""
    if version(db) >= LATEST:
        return []
    ran = []
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        # Read again under the write lock: another process may have migrated meanwhile.
        for number in range(version(db) + 1, LATEST + 1):
            MIGRATIONS[number - 1](db)
            ran.append(number)
        if ran:
            db.execute(f'PRAGMA user_version={LATEST}')
    return ran


def backup(path):
    """Online copy (committed WAL included) of a database that migrate would change; else None."""
    path = Path(path)
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path, timeout=30)) as db:
        if (
            version(db) >= LATEST
            or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query'").fetchone()
        ):
            return None
        folder = path.parent / 'backups'
        folder.mkdir(exist_ok=True)
        target_path = folder / f'before-schema-{LATEST}-{time.time_ns()}.sqlite'
        with closing(sqlite3.connect(target_path)) as target:
            db.backup(target, pages=256, sleep=0.01)
            if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('Backup integrity check failed')
        return target_path


def prepare(path):
    """Back up, then migrate a database file; returns the backup path or None."""
    copy = backup(path)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.execute('PRAGMA busy_timeout=30000')
        migrate(db)
    return copy
