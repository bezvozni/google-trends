"""Persistent single-worker Google Trends queue through the existing VPN Hub."""
from google_response import error_state, hub_capacity_retry, is_network_failure, retry_after_delay
import earnings_path  # Make the public workspace package available to standalone runs.
from session_provider import VPNHubMaintenanceTimeout
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import time
import faulthandler
import logging
import logging.handlers
import re
import traceback
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'data' / 'queue'
SEEDS = ['vpn', 'proxy', 'buy vpn', 'buy proxy', 'residential proxies',
         'ugc creator', 'ugc ads', 'short form video agency',
         'video editing services', 'tiktok video editor']


_reporter = None
_query_context = {}
_log = logging.getLogger('trends.queue')
# One loop turn (lease, warmup, Explore, timeline, up to 5 related) must finish within
# this budget; otherwise faulthandler dumps every thread and exits for a restart.
STALL_SECONDS = 20 * 60
# No saved Google response for this long while routes were tried: restart the process.
NO_PROGRESS_SECONDS = 120 * 60
_SECRET = re.compile(r'(://)[^@/\s]+@|((?:password|token|secret)=)[^&\s]+', re.I)


def redact(text):
    return _SECRET.sub(lambda m: (m.group(1) or m.group(2)) + '***' + ('@' if m.group(1) else ''), str(text))


def log(message, *args):
    try:
        _log.info(redact(message % args if args else message))
    except Exception:
        pass


def start_logging():
    STATE.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(STATE / 'worker.log', maxBytes=5_000_000,
                                                   backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(process)d %(message)s'))
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)
    _log.propagate = False


class Watchdog:
    """In-process stall guard: a blocked call or a loop without real progress exits nonzero."""

    def __init__(self):
        self.dump = (STATE / 'stall-dump.txt').open('a', encoding='utf-8')
        self.dump.write(f'--- worker {os.getpid()} started {time.strftime("%Y-%m-%d %H:%M:%S")}\n')
        self.dump.flush()
        self.last_progress = time.monotonic()

    def arm(self):
        # Re-armed every turn; firing means one turn blocked for STALL_SECONDS.
        faulthandler.dump_traceback_later(STALL_SECONDS, repeat=False, exit=True, file=self.dump)

    def turn(self, phase):
        now = time.monotonic()
        if phase in ('saved', 'idle', 'maintenance', 'no_route'):
            # Waiting for work, Hub maintenance or paused routes is not a fault a restart fixes.
            self.last_progress = now
        elif now - self.last_progress > NO_PROGRESS_SECONDS:
            log('no saved response for %.0f min (last phase %s); exiting for restart',
                (now - self.last_progress) / 60, phase)
            faulthandler.dump_traceback(file=self.dump, all_threads=True)
            self.dump.flush()
            raise SystemExit(4)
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
            Path('<PC>/web-monitors/kit/track.py'))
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
    db.execute('CREATE TABLE IF NOT EXISTS hub_busy_route(key TEXT PRIMARY KEY, until REAL)')
    db.execute('''CREATE TABLE IF NOT EXISTS route_health(key TEXT PRIMARY KEY, strikes INTEGER DEFAULT 0,
      last_ok REAL, last_fail REAL, ok INTEGER DEFAULT 0)''')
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


from query_store import enqueue


def retry_hub_capacity(db, route, exc):
    failure = hub_capacity_retry(exc)
    if failure is None:
        return None
    delay, route_busy = failure
    if route_busy and route is not None:
        until = time.time() + delay
        with db:
            db.executemany("""INSERT INTO hub_busy_route(key,until) VALUES(?,?)
                              ON CONFLICT(key) DO UPDATE SET until=max(until,excluded.until)""",
                           [(key, until) for key in (route.get('id'), route.get('exit_ip')) if key])
    return delay


ROUTE_STRIKE_BASE = 1800
HUB_BUSY_MEMORY = 600
ROUTE_STRIKE_MAX_POWER = 4  # 30 min, 1 h, 2 h, 4 h, then 8 h for chronically blocked exits.


def route_health(db):
    return {row['key']: row for row in db.execute('SELECT * FROM route_health')}


def route_family(route_id):
    """Exits of one provider/subnet share Google reputation: opera-ip-77-111-244-5 -> opera-ip-77-111-244."""
    if route_id.startswith('opera-ip-'):
        return route_id.rsplit('-', 1)[0]
    return re.sub(r'(-\d+)+$', '', route_id)


def family_blocked_share(health):
    """Share of known exits in each family whose latest Google answer was a block."""
    totals, blocked = {}, {}
    for key, row in health.items():
        if not re.search(r'[a-z]', key):
            continue  # exit IP keys duplicate their route rows
        family = route_family(key)
        totals[family] = totals.get(family, 0) + 1
        blocked[family] = blocked.get(family, 0) + (row['strikes'] > 0)
    # One smoothing exit keeps a single observation from deciding a whole family.
    return {family: (blocked[family] + .5) / (totals[family] + 1) for family in totals}


def choose_route(db, providers):
    google_blocks = dict(db.execute('SELECT key,until FROM route_pause'))
    hub_busy = dict(db.execute('SELECT key,until FROM hub_busy_route'))
    health = route_health(db)
    family_share = family_blocked_share(health)
    now = time.time()
    eligible = []
    for provider in providers:
        if not (provider.get('healthy') and provider.get('available') and provider.get('auto_select', True)):
            continue
        keys = (provider['id'], provider.get('exit_ip'))
        busy_until = max(hub_busy.get(key, 0) for key in keys)
        if busy_until <= now and all(google_blocks.get(key, 0) <= now for key in keys):
            known = [health[key] for key in keys if key in health]
            strikes = max((row['strikes'] for row in known), default=0)
            last_ok = max((row['last_ok'] or 0 for row in known), default=0)
            # Google blocks by exit reputation, not by request count: exits that keep
            # answering go first, untried ones next (from families Google accepts),
            # recently blocked ones last.
            # A Hub refusal matters briefly; an old one must not outrank Google health.
            recent_busy = busy_until if now - busy_until < HUB_BUSY_MEMORY else 0
            eligible.append(((recent_busy, strikes, -last_ok,
                              family_share.get(route_family(provider['id']), .5)), provider))
    # Prefer routes the Hub has not recently refused, even after Retry-After expires.
    return min(eligible, key=lambda item: item[0])[1] if eligible else None


def route_ok(db, route):
    """A saved Google Trends response proves the exit is currently accepted."""
    if not route:
        return
    now = time.time()
    with db:
        db.executemany("""INSERT INTO route_health(key,strikes,last_ok,ok) VALUES(?,0,?,1)
                          ON CONFLICT(key) DO UPDATE SET strikes=0,last_ok=excluded.last_ok,ok=ok+1""",
                       [(key, now) for key in (route.get('id'), route.get('exit_ip')) if key])


def block_route(db, route, seconds, strike=False):
    """Pause a route; each Google 429/CAPTCHA strike doubles the pause until a success."""
    if route:
        now = time.time()
        keys = [key for key in (route.get('id'), route.get('exit_ip')) if key]
        if strike:
            health = route_health(db)
            strikes = max((health[key]['strikes'] for key in keys if key in health), default=0)
            seconds = max(seconds, ROUTE_STRIKE_BASE * 2 ** min(strikes, ROUTE_STRIKE_MAX_POWER))
        until = now + seconds
        with db:
            for key in keys:
                db.execute('INSERT OR REPLACE INTO route_pause VALUES(?,?)', (key, until))
                if strike:
                    db.execute("""INSERT INTO route_health(key,strikes,last_fail) VALUES(?,1,?)
                                  ON CONFLICT(key) DO UPDATE SET strikes=strikes+1,last_fail=excluded.last_fail""",
                               (key, now))
        log('route %s paused %.0fs%s', route.get('id'), seconds, ' (google strike)' if strike else '')
        return until


def fetch(term, _discover, provider='auto', timeframe='today 12-m'):
    from curl_cffi import requests
    from session_provider import VPNHubClient
    from trends_api import fetch_timeline
    report('step', 'VPN lease', transport='hub', geo='US', timeframe=timeframe)
    with VPNHubClient().session(provider=provider, external=False, ttl_seconds=300, wait_seconds=0, maintenance_wait_seconds=0) as route:
        with requests.Session(impersonate='chrome', trust_env=False,
                              proxies=dict.fromkeys(('http','https'),route['local_proxy_url'])) as http:
            frame = fetch_timeline(http, [term], timeframe, 'US',
                observe=lambda name: report('step', name, provider=route['provider'], transport='hub'))
            return frame, [], route['provider'], None, 0


def step(db, fetcher=fetch):
    if is_paused(db):
        return "maintenance"
    global _attempt_started
    _attempt_started = None
    timeframe = db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
    _query_context.clear()
    _query_context.update(terms=[], parent=None, depth=None, attempt=None,
                          active=False, query_state=None, provider=None,
                          requested_provider=None, transport='hub',
                          geo='US', timeframe=timeframe, cache_hit=False)
    import branch_policy
    row = db.execute(branch_policy.REACHABLE + "SELECT q.* FROM query q JOIN reachable r USING(term) WHERE state='pending' AND ready_at<=? ORDER BY updated,depth,added LIMIT 1", (time.time(),)).fetchone()
    if row is None:
        return 'idle'
    _query_context.update(terms=[row['term']], parent=row['parent'], depth=row['depth'],
                          attempt=row['attempts'], query_state=row['state'])
    route = None
    if fetcher is fetch:
        from session_provider import VPNHubClient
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
        frame, suggestions, provider, discovery_error, delay = fetcher(term,False, provider=route['id'], timeframe=timeframe) if route else fetcher(term,False)
        if frame is None or frame.empty or term not in frame:
            raise ValueError('No usable timeline')
        records = [(str(date), float(r[term]), int(bool(r.get('isPartial',False)))) for date,r in frame.iterrows()]
        with db:
            batch = db.execute('INSERT INTO batch(term,provider,fetched,geo,timeframe,rows,discovery_error) VALUES(?,?,?,?,?,?,?)',
                (term,provider,time.time(),'US',timeframe,len(records),discovery_error)).lastrowid
            db.executemany('INSERT INTO series VALUES(?,?,?,?)',[(batch,*r) for r in records])
            added = enqueue(db,suggestions,term,row['depth']+1)
            db.execute("UPDATE query SET state='done',updated=? WHERE term=?",(time.time(),term))

        route_ok(db, route)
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
        hub_delay = retry_hub_capacity(db, route, exc)
        if hub_delay is not None:
            ready_at = time.time() + hub_delay
            with db:
                db.execute("UPDATE query SET state='pending', attempts=attempts-1, ready_at=? WHERE term=?",
                           (ready_at, term))
            report('failed', type(exc).__name__, http_status=429, status='hub_capacity',
                   active=False, query_state='pending', query_retry_at=ready_at, retry_at=ready_at,
                   retry_after_seconds=hub_delay, retry_scope='query', will_retry=True,
                   **snapshot(db, 'error'))
            return 'error'
        limited = code == 429
        captcha = error_state(exc) == 'captcha_required'
        route_limited = limited or captcha
        network = not route_limited and is_network_failure(exc)
        transient = route_limited or network
        now = time.time()
        delay = (retry_after_delay(exc, now, 1800) if route_limited else 60 if network else
                 min(1800, 60 * 2**min(row['attempts'],5)))
        final_state = 'failed' if not transient and row['attempts'] >= 4 else 'pending'
        query_retry_at = now + delay
        # Preserve the original position while this term waits for Google.
        updated = row['updated'] if route_limited else now
        with db:
            db.execute('UPDATE query SET state=?,updated=?,ready_at=?,attempts=attempts-? WHERE term=?',
                       (final_state, updated, query_retry_at, int(transient), term))
        route_retry_at = block_route(db, route, delay if route_limited else 60, strike=route_limited)
        report('failed', type(exc).__name__, http_status=code,
               failed_stage=_query_context.get('stage'), active=False,
               query_state=final_state, status='network_retry' if network else error_state(exc),
               finished_at=time.time(),
               duration_seconds=round(time.monotonic() - _attempt_started, 3),
               retry_after_seconds=delay, query_retry_at=query_retry_at,
               retry_at=query_retry_at, route_retry_at=route_retry_at,
               retry_scope='none' if final_state == 'failed' else 'query',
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


from query_store import is_paused, set_paused


def recover_interrupted(db):
    # Only the worker holding the process lock may recover its predecessor's claim.
    # Success commits the result and done state together. A running row has no result.
    with db:
        db.execute("UPDATE query SET state='pending', attempts=max(0,attempts-1) WHERE state='running'")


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
        with db:enqueue(db,args.add,revive=True)
        db.close();return
    with worker_lock():
        db=connect(STATE/'trends.sqlite')
        recover_interrupted(db)
        with db:
            enqueue(db,SEEDS)
        start_reporting()
        start_logging()
        watchdog = Watchdog()
        log('queue started')
        try:
            report('step', 'queue started', **snapshot(db, 'start'))
            import graph_queue, weights, related_queue, sys
            turn = 0
            failures = 0
            import branch_policy
            while True:
                watchdog.arm()
                turn += 1
                started = time.monotonic()
                try:
                    branch_policy.heartbeat(db)
                    phase = (graph_queue.step(db, sys.modules[__name__]) if turn % 3 == 0 else
                             weights.step(db, sys.modules[__name__], related_first=turn % 3 == 2))
                    if phase == 'idle':
                        phase = graph_queue.step(db, sys.modules[__name__])
                    failures = 0
                except Exception as exc:
                    # A bug or a database hiccup in one step must not end the queue.
                    failures += 1
                    phase = 'crash'
                    log('step crashed (%d in a row): %s', failures,
                        ''.join(traceback.format_exception_only(type(exc), exc)).strip())
                    log('%s', ''.join(traceback.format_tb(exc.__traceback__)))
                    report('failed', type(exc).__name__, stage='loop', status='step_crash')
                log('turn %d %s %.1fs', turn, phase, time.monotonic() - started)
                if args.once:
                    break
                watchdog.turn(phase)
                state = snapshot(db, phase)
                if phase in ('idle', 'no_route', 'maintenance', 'crash'):
                    pause = min(300, 10 * 2 ** min(failures, 5)) if phase == 'crash' else 10
                    reason = ('step crash' if phase == 'crash' else
                              'hub maintenance' if phase == 'maintenance' else 'no available route' if phase == 'no_route' else
                              'query retry' if state['queries'].get('pending', 0) else 'queue idle')
                    log('wait %ds: %s', pause, reason)
                    report('event', 'state_snapshot', **state, waiting_reason=reason,
                           check_after_seconds=pause, check_at=time.time()+pause)
                    with waiting(reason):
                        time.sleep(pause)
                else:
                    report('event', 'state_snapshot', **state)
        except BaseException as exc:
            log('queue exiting: %r', exc)
            raise
        finally:
            faulthandler.cancel_dump_traceback_later()
            db.close()
            if _reporter is not None:
                try:
                    _reporter.close()
                except Exception:
                    pass


if __name__=='__main__':main()
