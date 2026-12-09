"""Persistent suggestion graph; discovery is independent of timeline success."""
import time

from trends.db import branch_policy
from trends.db import claims
from trends.db.claims import write
from trends.google import gateway_client
from trends.collector import observability
from trends.google.google_response import check_response, response_json
from trends.db.query_store import FAILED_AFTER
from trends.db import serp_store
from trends.db import tiers


def initialize(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS edge(parent TEXT, child TEXT, discovered REAL, PRIMARY KEY(parent,child));
    CREATE TABLE IF NOT EXISTS discovery(term TEXT PRIMARY KEY, state TEXT DEFAULT 'pending', ready_at REAL DEFAULT 0, attempts INTEGER DEFAULT 0);
    ''')
    serp_store.initialize(db)
    with db:
        db.execute('INSERT OR IGNORE INTO edge SELECT parent,term,added FROM query WHERE parent IS NOT NULL')
        db.execute('INSERT OR IGNORE INTO discovery(term) SELECT term FROM query')
        # Existing successful discovery is not repeated. Historical duplicate edges were never retained.
        if not db.execute("SELECT 1 FROM setting WHERE key='graph_migrated'").fetchone():
            db.execute("UPDATE discovery SET state='done' WHERE term IN (SELECT q.term FROM query q JOIN batch b ON b.term=q.term WHERE q.depth<2 AND b.discovery_error IS NULL)")
            db.execute("INSERT INTO setting VALUES('graph_migrated','1')")


def fetch(term):
    # One unlinked request: no sticky key, any pooled gateway session serves it.
    http=gateway_client.GatewaySession(sticky=False)
    r=http.get('https://suggestqueries.google.com/complete/search',
        params={'client':'firefox','hl':'en','gl':'us','q':term},timeout=30)
    check_response(r)
    payload=response_json(r)
    if not isinstance(payload,list) or len(payload)<2 or not isinstance(payload[1],list):
        raise ValueError('Unexpected suggestions response')
    return [s for s in payload[1] if isinstance(s,str)]


def next_tick(db):
    """Advance the shared pick counter in one statement, so two workers never read the same value."""
    with write(db):
        row = db.execute("UPDATE setting SET value=CAST(value AS INTEGER)+1 "
                         "WHERE key='discovery_priority_tick' RETURNING value").fetchone()
        if row is None:
            db.execute("INSERT INTO setting VALUES('discovery_priority_tick','1')")
            return 1
        return int(row[0])


def pick(db, tick, owner):
    now = time.time()
    # Preserve the oldest-first slot so verified branches cannot starve discovery.
    priority = (serp_store.fiverr_priority('d.term') +
                " DESC, coalesce((SELECT value FROM weight WHERE term=d.term),-1) DESC,") if tick % 5 else ""
    params = (now, now, owner) + ((now - serp_store.FRESH_SECONDS,) if priority else ())
    return db.execute(branch_policy.REACHABLE + "SELECT d.*,q.depth FROM discovery d JOIN query q USING(term) JOIN reachable r USING(term) WHERE d.state='pending' AND d.ready_at<=? AND " + tiers.gate(db, 'd.term', 'q.depth') + " AND" + claims.free('discovery', 'd.term') + "AND NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=d.term AND p.blocked=1) ORDER BY " + priority + " q.added,d.attempts LIMIT 1", params).fetchone()


def step(db, queue, fetcher=fetch, owner=None):
    if queue.is_paused(db):return "maintenance"
    owner = owner or getattr(queue, 'OWNER', claims.DEFAULT_OWNER)
    # Four weighted picks, then one oldest-first exploration pick; persisted across restarts.
    tick = next_tick(db)
    row = pick(db, tick, owner)
    if row is None:return 'idle'
    if not queue.gateway_ready(db):return 'no_route'
    pending = lambda term: db.execute(
        "SELECT 1 FROM discovery WHERE term=? AND state='pending' AND ready_at<=?",
        (term, time.time())).fetchone() is not None
    if not claims.take(db, 'discovery', [row['term']], owner, pending):
        # Another worker took it between the read and the claim: the next turn picks again.
        return 'idle'
    try:
        return _run(db, queue, fetcher, row)
    finally:
        claims.release(db, owner, 'discovery', [row['term']])


def _run(db, queue, fetcher, row):
    started = time.monotonic()
    attributes = {'trends.term': row['term'], 'trends.depth': row['depth']}
    with observability.tracer.start_as_current_span('fetch suggestions', attributes=attributes) as span:
        phase, status = _ask(db, queue, fetcher, row, span)
        result = observability.outcome(phase)
        span.set_attribute('trends.outcome', result)
        labels = {'trends.query.kind': 'suggestions', 'trends.outcome': result}
        observability.QUERY_TIME.record(time.monotonic() - started, labels)
        if status is not None:
            if phase == 'error':
                observability.fail(span, status)
            else:
                span.set_attribute('error.type', observability.error_type(status))
            labels['error.type'] = observability.error_type(status)
        observability.QUERIES.add(1, labels)
    return phase


def _ask(db, queue, fetcher, row, span):
    """Ask for one term's suggestions and save them: (phase, failure status or None)."""
    try:
        suggestions=fetcher(row['term'])
        with observability.tracer.start_as_current_span('save suggestions') as save:
            with write(db):
                queue.enqueue(db,suggestions,row['term'],row['depth']+1)
                db.execute("UPDATE discovery SET state='done',attempts=attempts+1 WHERE term=?",(row['term'],))
                queue.clear_network(db,'discovery',[row['term']])
            save.set_attribute('trends.suggestions', len(suggestions))
        span.set_attribute('trends.suggestions', len(suggestions))
        observability.SAVED.add(len(suggestions), {'trends.record.kind': 'suggestion'})
        return 'saved', None
    except Exception as exc:
        span.record_exception(exc)
        kind,status,_=queue.gateway_failure(db,exc)
        if kind=='unavailable':
            return 'no_route', status
        # A transient failure keeps the term's attempts; it waits 60 s x 2^n (ADR-0010).
        wait=queue.network_delay(db,'discovery',[row['term']]) if kind=='network' else min(3600,60*2**min(row['attempts'],6))
        charged = 0 if kind == 'network' else 1
        with write(db):
            # After FAILED_AFTER charged attempts the task ends as 'failed' (issue #71).
            db.execute("UPDATE discovery SET attempts=attempts+?,ready_at=?,"
                       "state=CASE WHEN attempts+?>=? THEN 'failed' ELSE state END WHERE term=?",
                       (charged, time.time()+wait, charged, FAILED_AFTER, row['term']))
        return ('deferred' if kind=='network' else 'error'), status
