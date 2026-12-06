"""Persistent suggestion graph; discovery is independent of timeline success."""
from google_response import check_response, response_json, error_state, is_network_failure
import earnings_path  # Make the public workspace package available to standalone runs.
from session_provider import VPNHubMaintenanceTimeout
import time
import serp_store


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


def fetch(term, provider):
    from curl_cffi import requests
    from session_provider import VPNHubClient
    with VPNHubClient().session(provider=provider, external=False, ttl_seconds=300, wait_seconds=0, maintenance_wait_seconds=0) as route:
        with requests.Session(impersonate='chrome',trust_env=False,
                proxies=dict.fromkeys(('http','https'),route['local_proxy_url'])) as http:
            r=http.get('https://suggestqueries.google.com/complete/search',
                params={'client':'firefox','hl':'en','gl':'us','q':term},timeout=30)
            check_response(r)
            payload=response_json(r)
            if not isinstance(payload,list) or len(payload)<2 or not isinstance(payload[1],list):
                raise ValueError('Unexpected suggestions response')
            return [s for s in payload[1] if isinstance(s,str)]


def step(db, queue, fetcher=fetch):
    if queue.is_paused(db):return "maintenance"
    import branch_policy
    # Four weighted picks, then one oldest-first exploration pick; persisted across restarts.
    with db:
        tick=db.execute("SELECT value FROM setting WHERE key='discovery_priority_tick'").fetchone()
        tick=int(tick[0])+1 if tick else 1
        db.execute("INSERT OR REPLACE INTO setting VALUES('discovery_priority_tick',?)",(str(tick),))
    now = time.time()
    # Preserve the oldest-first slot so verified branches cannot starve discovery.
    priority = (serp_store.fiverr_priority('d.term') +
                " DESC, coalesce((SELECT value FROM weight WHERE term=d.term),-1) DESC,") if tick % 5 else ""
    params = (now, now - serp_store.FRESH_SECONDS) if priority else (now,)
    row=db.execute(branch_policy.REACHABLE + "SELECT d.*,q.depth FROM discovery d JOIN query q USING(term) JOIN reachable r USING(term) WHERE d.state='pending' AND d.ready_at<=? AND NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=d.term AND p.blocked=1) ORDER BY " + priority + " q.added,d.attempts LIMIT 1", params).fetchone()
    if row is None:return 'idle'
    from session_provider import VPNHubClient
    try:
        route=queue.choose_route(db,VPNHubClient().status()['providers'])
    except Exception:return 'no_route'
    if route is None:return 'no_route'
    queue._query_context.clear()
    queue.report('step','suggestions',terms=[row['term']],depth=row['depth'],active=True,provider=route['id'])
    try:
        suggestions=fetcher(row['term'],route['id'])
        with db:
            added=queue.enqueue(db,suggestions,row['term'],row['depth']+1)
            db.execute("UPDATE discovery SET state='done',attempts=attempts+1 WHERE term=?",(row['term'],))
        queue.report('step','suggestions saved',terms=[row['term']],active=False,
            suggestions_found=len(suggestions),suggestions_added=added,**queue.snapshot(db,'discovered'))
        return 'saved'
    except VPNHubMaintenanceTimeout:
        queue.report('event','state_snapshot',active=False,waiting_reason='hub maintenance')
        return 'maintenance'
    except Exception as exc:
        hub_delay = queue.retry_hub_capacity(db, route, exc)
        if hub_delay is not None:
            with db:
                db.execute('UPDATE discovery SET ready_at=? WHERE term=?',
                           (time.time() + hub_delay, row['term']))
            queue.report('failed', type(exc).__name__, http_status=429, status='hub_capacity',
                         active=False, terms=[row['term']])
            return 'error'
        code=getattr(getattr(exc,'response',None),'status_code',getattr(exc,'code',None))
        with db:
            db.execute('UPDATE discovery SET attempts=attempts+CASE WHEN ? THEN 0 ELSE 1 END,ready_at=? WHERE term=?',
                (error_state(exc)=='captcha_required' or is_network_failure(exc),0 if code==429 else time.time()+min(3600,60*2**min(row['attempts'],6)),row['term']))
        queue.block_route(db,route,1800 if code==429 else 60)
        queue.report('failed',type(exc).__name__,http_status=code,status=error_state(exc),active=False,terms=[row['term']])
        return 'error'
