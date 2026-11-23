"""Persistent single-worker Google Trends queue through the existing VPN Hub."""
from hub_client import VPNHubMaintenanceTimeout
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import time
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'data' / 'queue'
SEEDS = ['vpn', 'proxy', 'buy vpn', 'buy proxy', 'residential proxies',
         'ugc creator', 'ugc ads', 'short form video agency',
         'video editing services', 'tiktok video editor']


_reporter = None
_query_context = {}
_attempt_started = None
QUERY_FIELDS = {
    'terms', 'parent', 'depth', 'attempt', 'geo', 'timeframe', 'transport',
    'requested_provider', 'provider', 'query_state', 'active', 'stage',
    'started_at', 'finished_at', 'duration_seconds', 'rows', 'complete_periods',
    'cache_hit', 'suggestions', 'suggestions_found', 'suggestions_added',
    'suggestions_skipped', 'suggestions_truncated', 'discovery_error',
    'failed_stage', 'http_status', 'status', 'retry_after_seconds', 'retry_at',
    'query_retry_at', 'route_retry_at', 'retry_scope', 'will_retry',
    'waiting_reason', 'check_after_seconds', 'check_at',
}


def report(method, *args, **values):
    """Monitoring failures cannot change queue processing or lease cleanup."""
    try:
        # Every SDK step/snapshot replaces values; repeat the complete public context.
        if method == 'step' and args:
            _query_context['stage'] = str(args[0])
        _query_context.update({key: value for key, value in values.items()
                               if key in QUERY_FIELDS})
        if _query_context.get('active') and _attempt_started is not None:
            _query_context['duration_seconds'] = round(time.monotonic() - _attempt_started, 3)
        if _reporter is not None:
            return getattr(_reporter, method)(*args, worker='queue',
                                              **{**_query_context, **values})
    except Exception:
        pass


def start_reporting():
    global _reporter
    try:
        spec = importlib.util.spec_from_file_location('trends_queue_track',
            Path('<PC>/web_monitors/kit/track.py'))
        sdk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sdk)
        _reporter = sdk.Reporter('google-trends')
    except Exception:
        _reporter = None


@contextmanager
def waiting(name):
    context = None
    try:
        if _reporter is not None:
            context = _reporter.waiting(name, worker='queue')
            context.__enter__()
    except Exception:
        context = None
    try:
        yield
    finally:
        if context is not None:
            try:
                context.__exit__(None, None, None)
            except Exception:
                pass


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        import branch_policy
        branch_policy.prepare(path)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
    CREATE TABLE IF NOT EXISTS query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER,
      state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, added REAL, updated REAL);
    CREATE TABLE IF NOT EXISTS batch(id INTEGER PRIMARY KEY, term TEXT, provider TEXT,
      fetched REAL, geo TEXT, timeframe TEXT, rows INTEGER, discovery_error TEXT);
    CREATE TABLE IF NOT EXISTS series(batch_id INTEGER, date TEXT, value REAL, partial INTEGER,
      PRIMARY KEY(batch_id,date));
    CREATE TABLE IF NOT EXISTS setting(key TEXT PRIMARY KEY, value TEXT);
    ''')
    columns = {r[1] for r in db.execute('PRAGMA table_info(query)')}
    if 'ready_at' not in columns:
        db.execute('ALTER TABLE query ADD COLUMN ready_at REAL DEFAULT 0')
    db.execute('CREATE TABLE IF NOT EXISTS route_pause(key TEXT PRIMARY KEY, until REAL)')
    with db:
        db.execute("DELETE FROM setting WHERE key='next_at'")
    import graph_queue
    graph_queue.initialize(db)
    import branch_policy
    branch_policy.initialize(db)
    import weights
    weights.initialize(db)
    import related_queue
    related_queue.initialize(db)
    return db


def enqueue(db, terms, parent=None, depth=0):
    added = []
    for term in terms:
        term = ' '.join(term.strip().lower().split())
        if not term or len(term) > 200:
            continue
        cur = db.execute('INSERT OR IGNORE INTO query(term,parent,depth,added,updated) VALUES(?,?,?,?,?)',
                         (term, parent, depth, time.time(), time.time()))
        db.execute('INSERT OR IGNORE INTO discovery(term) VALUES(?)',(term,))
        if parent is not None:
            db.execute('INSERT OR IGNORE INTO edge VALUES(?,?,?)',(parent,term,time.time()))
        else:
            db.execute('INSERT OR IGNORE INTO branch_root VALUES(?)',(term,))
        if cur.rowcount:
            added.append(term)
    return added


def choose_route(db, providers):
    blocked = dict(db.execute('SELECT key,until FROM route_pause'))
    now = time.time()
    return next((p for p in providers if p.get('healthy') and p.get('available')
        and p.get('auto_select', True)
        and blocked.get(p['id'], 0) <= now
        and blocked.get(p.get('exit_ip'), 0) <= now), None)


def block_route(db, route, seconds):
    if route:
        until = time.time()+seconds
        with db:
            for key in (route['id'], route.get('exit_ip')):
                if key:
                    db.execute('INSERT OR REPLACE INTO route_pause VALUES(?,?)',
                               (key, until))
        return until


def fetch(term, discover, provider='auto'):
    from curl_cffi import requests
    from hub_client import VPNHubClient
    from trends_api import fetch_timeline
    report('step', 'VPN lease', transport='hub', geo='US', timeframe='today 12-m')
    with VPNHubClient().session(provider=provider, external=False, ttl_seconds=300, wait_seconds=0, maintenance_wait_seconds=0) as route:
        with requests.Session(impersonate='chrome', trust_env=False,
                              proxies=dict.fromkeys(('http','https'),route['local_proxy_url'])) as http:
            frame = fetch_timeline(http, [term], 'today 12-m', 'US',
                observe=lambda name: report('step', name, provider=route['provider'], transport='hub'))
            suggestions, discovery_error, delay = [], None, 0
            if discover:
                report('step', 'suggestions', provider=route['provider'], transport='hub')
                try:
                    response = http.get('https://suggestqueries.google.com/complete/search',
                        params={'client':'firefox','hl':'en','gl':'us','q':term}, timeout=30)
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, list) or len(payload)<2 or not isinstance(payload[1], list):
                        raise ValueError('Unexpected suggestions response')
                    suggestions = [s for s in payload[1] if isinstance(s,str)][:10]
                except Exception as exc:
                    code = getattr(getattr(exc,'response',None),'status_code',None)
                    discovery_error = f'{type(exc).__name__}; HTTP {code}'
                    if code == 429:
                        delay = 1800
            return frame, suggestions, route['provider'], discovery_error, delay


def step(db, fetcher=fetch):
    if is_paused(db):
        return "maintenance"
    global _attempt_started
    _attempt_started = None
    _query_context.clear()
    _query_context.update(terms=[], parent=None, depth=None, attempt=None,
                          active=False, query_state=None, provider=None,
                          requested_provider=None, transport='hub',
                          geo='US', timeframe='today 12-m', cache_hit=False)
    import branch_policy
    row = db.execute(branch_policy.REACHABLE + "SELECT q.* FROM query q JOIN reachable r USING(term) WHERE state='pending' AND ready_at<=? ORDER BY updated,depth,added LIMIT 1", (time.time(),)).fetchone()
    if row is None:
        return 'idle'
    _query_context.update(terms=[row['term']], parent=row['parent'], depth=row['depth'],
                          attempt=row['attempts'], query_state=row['state'])
    route = None
    if fetcher is fetch:
        from hub_client import VPNHubClient
        try:
            route = choose_route(db, VPNHubClient().status()['providers'])
        except Exception as exc:
            report('failed', type(exc).__name__, stage='hub status')
            return 'no_route'
        if route is None:
            return 'no_route'
    term = row['term']
    with db:
        db.execute("UPDATE query SET state='running',attempts=attempts+1,updated=? WHERE term=?",(time.time(),term))
    _attempt_started = time.monotonic()
    _query_context.update(active=True, query_state='running', attempt=row['attempts'] + 1,
                          started_at=time.time(),
                          requested_provider=route['id'] if route else None)
    report('step', 'collect', **snapshot(db, 'collect'))
    try:
        frame, suggestions, provider, discovery_error, delay = fetcher(term,False, provider=route['id']) if route else fetcher(term,False)
        if frame is None or frame.empty or term not in frame:
            raise ValueError('No usable timeline')
        records = [(str(date), float(r[term]), int(bool(r.get('isPartial',False)))) for date,r in frame.iterrows()]
        with db:
            batch = db.execute('INSERT INTO batch(term,provider,fetched,geo,timeframe,rows,discovery_error) VALUES(?,?,?,?,?,?,?)',
                (term,provider,time.time(),'US','today 12-m',len(records),discovery_error)).lastrowid
            db.executemany('INSERT INTO series VALUES(?,?,?,?)',[(batch,*r) for r in records])
            added = enqueue(db,suggestions,term,row['depth']+1)
            db.execute("UPDATE query SET state='done',updated=? WHERE term=?",(time.time(),term))

        if delay:
            block_route(db, route, delay)
        report('step', 'saved', rows=len(records), provider=provider,
               complete_periods=sum(not partial for _, _, partial in records),
               suggestions=[value[:200] for value in suggestions[:10]],
               suggestions_found=len(suggestions), suggestions_added=added,
               suggestions_skipped=len(suggestions) - len(added),
               suggestions_truncated=len(suggestions) > 10 or any(len(value) > 200 for value in suggestions[:10]),
               discovery_error=discovery_error, active=False, query_state='done',
               status='ok', finished_at=time.time(),
               duration_seconds=round(time.monotonic() - _attempt_started, 3),
               **snapshot(db, 'saved'))
        return 'saved'
    except VPNHubMaintenanceTimeout:
        with db:
            db.execute("UPDATE query SET state='pending',attempts=attempts-1,updated=? WHERE term=?",(row['updated'],term))
        report('event', 'state_snapshot', active=False, waiting_reason='hub maintenance', **snapshot(db,'maintenance'))
        return 'maintenance'
    except Exception as exc:
        code = getattr(getattr(exc,'response',None),'status_code',getattr(exc,'code',None))
        limited = code == 429
        delay = 1800 if limited else min(1800, 60 * 2**min(row['attempts'],5))
        state = 'failed' if row['attempts'] >= 4 else 'pending'
        with db:
            db.execute('UPDATE query SET state=?,updated=? WHERE term=?',(state,time.time(),term))
            query_retry_at = 0 if limited else time.time()+delay
            db.execute('UPDATE query SET ready_at=? WHERE term=?', (query_retry_at, term))
            if limited:
                db.execute("UPDATE query SET state='pending',attempts=attempts-1 WHERE term=?", (term,))
        route_retry_at = block_route(db, route, 1800 if limited else 60)
        final_state = 'pending' if limited else state
        report('failed', type(exc).__name__, http_status=code,
               failed_stage=_query_context.get('stage'), active=False,
               query_state=final_state, status='rate_limited' if limited else 'error',
               finished_at=time.time(),
               duration_seconds=round(time.monotonic() - _attempt_started, 3),
               retry_after_seconds=delay, query_retry_at=query_retry_at,
               retry_at=query_retry_at, route_retry_at=route_retry_at,
               retry_scope='none' if final_state == 'failed' else 'route' if limited else 'query',
               will_retry=final_state == 'pending', **snapshot(db, 'error'))
        return 'error'


def snapshot(db, phase):
    return {'pid':os.getpid(),'updated':time.time(),'phase':phase,'next_at':db.execute("SELECT min(ready_at) FROM query WHERE state='pending'").fetchone()[0],
            'queries':dict(db.execute('SELECT state,count(*) FROM query GROUP BY state').fetchall()),
            'batches':db.execute('SELECT count(*) FROM batch').fetchone()[0],
            'series_rows':db.execute('SELECT count(*) FROM series').fetchone()[0]}


@contextmanager
def worker_lock():
    import msvcrt
    STATE.mkdir(parents=True,exist_ok=True)
    with (STATE/'worker.lock').open('a+b') as handle:
        if handle.tell()==0:
            handle.write(b'0');handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        try:
            yield
        finally:
            handle.seek(0);msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)


def is_paused(db):
    return db.execute("SELECT 1 FROM setting WHERE key='maintenance_pause' AND value='1'").fetchone() is not None


def set_paused(db, enabled):
    # Durable gating also works for an old worker which has no in-memory pause hook.
    with db:
        db.execute("INSERT OR REPLACE INTO setting VALUES('maintenance_pause',?)",('1' if enabled else '0',))
        for table in ('query','discovery'):
            if enabled:
                for event in ('INSERT','UPDATE'):
                    db.execute(f"CREATE TRIGGER IF NOT EXISTS maintenance_{table}_{event} AFTER {event} ON {table} WHEN NEW.state='pending' AND EXISTS(SELECT 1 FROM setting WHERE key='maintenance_pause' AND value='1') BEGIN UPDATE {table} SET state='maintenance_pending' WHERE term=NEW.term; END")
                db.execute(f"UPDATE {table} SET state='maintenance_pending' WHERE state='pending'")
            else:
                for event in ('INSERT','UPDATE'):
                    db.execute(f'DROP TRIGGER IF EXISTS maintenance_{table}_{event}')
                db.execute(f"UPDATE {table} SET state='pending' WHERE state='maintenance_pending'")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--status',action='store_true')
    parser.add_argument('--add',nargs='+')
    parser.add_argument('--pause',action='store_true')
    parser.add_argument('--resume',action='store_true')
    args=parser.parse_args()
    if args.pause or args.resume:
        db=connect(STATE/'trends.sqlite')
        set_paused(db,args.pause)
        db.close()
        return
    if args.status:
        db=connect(STATE/'trends.sqlite');print(json.dumps(snapshot(db,'status')));db.close();return
    if args.add:
        db=connect(STATE/'trends.sqlite')
        with db:enqueue(db,args.add)
        db.close();return
    with worker_lock():
        db=connect(STATE/'trends.sqlite')
        with db:
            db.execute("UPDATE query SET state='pending' WHERE state='running'")
            enqueue(db,SEEDS)
        start_reporting()
        try:
            report('step', 'queue started', **snapshot(db, 'start'))
            import graph_queue, weights, related_queue, sys
            turn = 0
            import branch_policy
            while True:
                branch_policy.heartbeat(db)
                turn += 1
                phase = (related_queue.step(db, sys.modules[__name__]) if turn % 4 == 0 else weights.step(db, sys.modules[__name__]) if turn % 4 == 1 else graph_queue.step(db, sys.modules[__name__]) if turn % 4 == 2 else step(db))
                if phase == 'idle':
                    phase = step(db) if turn % 2 else graph_queue.step(db, sys.modules[__name__])
                if args.once:
                    break
                state = snapshot(db, phase)
                if phase in ('idle', 'no_route', 'maintenance'):
                    reason = ('hub maintenance' if phase == 'maintenance' else 'no available route' if phase == 'no_route' else
                              'query retry' if state['queries'].get('pending', 0) else 'queue idle')
                    report('event', 'state_snapshot', **state, waiting_reason=reason,
                           check_after_seconds=10, check_at=time.time()+10)
                    with waiting(reason):
                        time.sleep(10)
                else:
                    report('event', 'state_snapshot', **state)
        finally:
            db.close()
            if _reporter is not None:
                try:
                    _reporter.close()
                except Exception:
                    pass


if __name__=='__main__':main()
