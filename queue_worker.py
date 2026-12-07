"""Persistent single-worker Google Trends queue through the local Request Gateway."""
from google_response import error_state, is_network_failure
from gateway_client import classify
import argparse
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
import claims
from claims import write
import worker_slots

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'data' / 'queue'
SEEDS = ['vpn', 'proxy', 'buy vpn', 'buy proxy', 'residential proxies',
         'ugc creator', 'ugc ads', 'short form video agency',
         'video editing services', 'tiktok video editor']
# data/queue/seeds.txt, when present, replaces SEEDS (issue #57): one root per line, # comments.
def seeds(state=None):
    path = Path(state or STATE) / 'seeds.txt'
    if not path.exists():
        return list(SEEDS)
    lines = (line.split('#', 1)[0].strip() for line in path.read_text(encoding='utf-8-sig').splitlines())
    return [line for line in lines if line]


# This process's worker slot (issue #31): its claim owner and files.
# Slot 0 keeps the old names (worker.lock, worker.log, stall-dump.txt, 'queue').
SLOT = 0
OWNER = claims.DEFAULT_OWNER


def use_slot(slot):
    global SLOT, OWNER
    SLOT, OWNER = slot, worker_slots.owner(slot)
    # The gateway key and the slot pause name the slot (issue #32). The client read
    # TRENDS_WORKER_SLOT at import, before --slot was parsed: set its key's slot too.
    os.environ['TRENDS_WORKER_SLOT'] = str(slot)
    import gateway_client
    gateway_client.SLOT = str(slot)
    if gateway_client.worker_key.slot != str(slot):
        gateway_client.worker_key.slot = str(slot)
        gateway_client.worker_key.rotate()


_log = logging.getLogger('trends.queue')
# One loop turn (gateway session, warmup, Explore, timeline, up to 5 related) must finish within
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
    # One file per slot: on Windows a rotation fails while another process keeps the file open.
    handler = logging.handlers.RotatingFileHandler(STATE / f'worker{worker_slots.suffix(SLOT)}.log', maxBytes=5_000_000,
                                                   backupCount=3, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(process)d %(message)s'))
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)
    _log.propagate = False


class Watchdog:
    """In-process stall guard: a blocked call or a loop without real progress exits nonzero."""

    def __init__(self):
        self.dump = (STATE / f'stall-dump{worker_slots.suffix(SLOT)}.txt').open('a', encoding='utf-8')
        self.dump.write(f'--- worker {os.getpid()} started {time.strftime("%Y-%m-%d %H:%M:%S")}\n')
        self.dump.flush()
        self.last_progress = time.monotonic()

    def arm(self):
        # Re-armed every turn; firing means one turn blocked for STALL_SECONDS.
        faulthandler.dump_traceback_later(STALL_SECONDS, repeat=False, exit=True, file=self.dump)

    def turn(self, phase):
        now = time.monotonic()
        if phase in ('saved', 'idle', 'maintenance', 'no_route'):
            # Waiting for work, a maintenance pause or a gateway pause is not a fault a restart fixes.
            self.last_progress = now
        elif now - self.last_progress > NO_PROGRESS_SECONDS:
            log('no saved response for %.0f min (last phase %s); exiting for restart',
                (now - self.last_progress) / 60, phase)
            faulthandler.dump_traceback(file=self.dump, all_threads=True)
            self.dump.flush()
            raise SystemExit(4)
def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        import branch_policy
        branch_policy.prepare(path)
    # Writers wait for each other's lock instead of failing after the default 5 s.
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA busy_timeout=30000')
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
    if not {'ready_at', 'owner', 'lease_until'} <= columns:
        with write(db):
            # Re-read under the write lock: a worker starting at the same time may have added them.
            columns = {r[1] for r in db.execute('PRAGMA table_info(query)')}
            for column, kind in (('ready_at', 'REAL DEFAULT 0'), ('owner', 'TEXT'), ('lease_until', 'REAL')):
                if column not in columns:
                    db.execute(f'ALTER TABLE query ADD COLUMN {column} {kind}')
    claims.initialize(db)
    worker_slots.initialize(db)
    db.execute('CREATE TABLE IF NOT EXISTS route_pause(key TEXT PRIMARY KEY, until REAL)')
    # Consecutive 502/transient failures per task (kind: query, discovery, related, weight).
    db.execute('CREATE TABLE IF NOT EXISTS network_streak(kind TEXT, term TEXT, count INTEGER, '
               'PRIMARY KEY(kind, term))')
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


# The Request Gateway chooses routes, sessions and exits itself. The queue keeps
# one global pause in route_pause under this key. The Hub-era tables route_pause
# (per route), hub_busy_route and route_health stay in the schema with their data.
GATEWAY = 'gateway'
UNAVAILABLE_PAUSE = 60      # unavailable without retry_after (gateway down, no route): our own minute
NETWORK_RETRY = 60          # a task's wait after a 502 or transient failure, doubled per one in a row
NETWORK_RETRY_CAP = 86400   # ... up to a day (ADR-0010; same shape as weights.retry_delay, #27)
POOL_BUSY_PAUSE = 20        # gateway pool busy: only this slot waits, plus jitter (ADR-0007)
POOL_BUSY_JITTER = 10


def slot_key():
    """route_pause key of this worker slot's own pause (pool_busy)."""
    from gateway_client import worker_key
    return f'{GATEWAY}:w{worker_key.slot}'


def _paused_until(db, key):
    row = db.execute('SELECT until FROM route_pause WHERE key=?', (key,)).fetchone()
    return row[0] if row else 0


def gateway_ready(db):
    """The gateway chooses routes itself; the queue honours the global pause and its slot's own."""
    now = time.time()
    return _paused_until(db, GATEWAY) <= now and _paused_until(db, slot_key()) <= now


def pause_gateway(db, seconds, reason='gateway unavailable'):
    """Pause every worker; a shorter pause never cuts a longer one short (ADR-0007).

    Returns when the pause actually ends: the longer of the stored one and this one.
    The reason is replaced only by a pause that extends it.
    """
    until = time.time() + seconds
    with write(db):
        db.execute("""INSERT INTO route_pause VALUES(?,?) ON CONFLICT(key)
                      DO UPDATE SET until=max(until, excluded.until)""", (GATEWAY, until))
        db.execute("""INSERT OR REPLACE INTO setting SELECT 'gateway_pause_reason', ?
                      WHERE (SELECT until FROM route_pause WHERE key=?)=?""", (reason, GATEWAY, until))
        until = _paused_until(db, GATEWAY)
    log('gateway paused %.0fs: %s', until - time.time(), reason)
    return until


def end_gateway_pause(db):
    """Lift the global and this slot's pause at once (tests and manual recovery)."""
    with write(db):
        db.execute('DELETE FROM route_pause WHERE key IN (?,?)', (GATEWAY, slot_key()))


def pause_slot(db, seconds):
    """Pause only this worker slot: the gateway pool was busy, other workers go on."""
    until = time.time() + seconds
    with write(db):
        db.execute("""INSERT INTO route_pause VALUES(?,?) ON CONFLICT(key)
                      DO UPDATE SET until=max(until, excluded.until)""", (slot_key(), until))
    log('slot paused %.0fs: gateway pool busy', seconds)
    return until


def pause_reason(db):
    """Why this worker waits for the gateway now, or None when it does not."""
    now = time.time()
    if _paused_until(db, GATEWAY) > now:
        row = db.execute("SELECT value FROM setting WHERE key='gateway_pause_reason'").fetchone()
        return row[0] if row else 'gateway unavailable'
    if _paused_until(db, slot_key()) > now:
        return 'gateway pool busy'
    return None


def failed_operation(exc):
    """Classify a failure; rotate the worker's key only if the session may be at fault.

    Google HTTP or challenge errors, exhausted gateway attempts and a failed route
    start a fresh gateway session. A stopped gateway, no route, a closed session,
    parse or data errors keep the key: each new key leaves the old session idle
    until its ttl (issue #32). pool_busy rotates only when it repeats on the key.
    """
    from gateway_client import GatewayError, session_at_fault, worker_key
    if session_at_fault(exc):
        worker_key.rotate()
    elif isinstance(exc, GatewayError) and exc.pool_busy:
        worker_key.busy()
    return classify(exc)


def gateway_failure(db, exc):
    """Classify one failed Google operation and pause as the gateway says (ADR-0010).

    Returns (kind, status, retry_at): kind is 'unavailable' (the gateway has nothing
    to make the request with: wait, no attempt spent), 'network' (502 or a transient
    failure: the URL waits, no attempt spent) or 'error'. The gateway holds every
    pause after Google's 429: its retry_after is the same for every client and key
    of the site, so every slot waits exactly that, with no backoff of our own.
    """
    kind = failed_operation(exc)
    state = error_state(exc)
    retry_after = getattr(exc, 'retry_after', None)
    if kind == 'unavailable' and retry_after is not None:
        limited = getattr(exc, 'rate_limited', False)
        reason = 'rate limited' if limited else 'gateway %s' % getattr(exc, 'code', 'unavailable')
        return ('unavailable', 'rate_limited' if limited else 'gateway_unavailable',
                pause_gateway(db, retry_after, reason))
    if kind == 'unavailable' and getattr(exc, 'pool_busy', False):
        # Too many requests at once: this slot steps back, the others keep going.
        import random
        return 'unavailable', 'gateway_pool_busy', pause_slot(
            db, POOL_BUSY_PAUSE + random.uniform(0, POOL_BUSY_JITTER))
    if kind == 'unavailable':
        return 'unavailable', 'gateway_unavailable', pause_gateway(db, UNAVAILABLE_PAUSE)
    if is_network_failure(exc):
        return 'network', getattr(exc, 'code', None) or state or 'network_retry', None
    return 'error', state, None


def network_delay(db, kind, terms):
    """Wait of a task after one more 502 (or transient failure) in a row: 60 s x 2^n, at most 24 h.

    n counts such failures of the task in a row; a success clears it
    (``clear_network``). No attempt is spent: the URL is not at fault, but a task
    that keeps failing stops coming back every minute.
    """
    terms = list(terms)
    if not terms:
        return NETWORK_RETRY
    with write(db):
        db.executemany("""INSERT INTO network_streak VALUES(?,?,1) ON CONFLICT(kind,term)
                          DO UPDATE SET count=count+1""", [(kind, term) for term in terms])
        count = db.execute('SELECT max(count) FROM network_streak WHERE kind=? AND term IN (%s)'
                           % ','.join('?' * len(terms)), (kind, *terms)).fetchone()[0]
    return min(NETWORK_RETRY_CAP, NETWORK_RETRY * 2 ** min(count - 1, 16))


def clear_network(db, kind, terms):
    """A task succeeded: its next 502 waits a minute again."""
    db.executemany('DELETE FROM network_streak WHERE kind=? AND term=?', [(kind, term) for term in terms])


def fetch(term, _discover, timeframe='today 12-m', session=None):
    """One timeline on the worker's sticky gateway key; returns (frame, [], route, None, 0)."""
    from gateway_client import worker_key
    from trends_api import fetch_timeline
    http = session or worker_key.session()
    frame = fetch_timeline(http, [term], timeframe, 'US')
    return frame, [], http.route, None, 0


def claim_query(db, owner):
    """Take the next ready timeline query: the pending check and the claim are one UPDATE.

    Returns the row as it was before the claim, or None. A row another worker took
    between the read and the UPDATE is skipped and the next one is read.
    """
    import branch_policy
    for _ in range(5):
        now = time.time()
        row = db.execute(branch_policy.REACHABLE + "SELECT q.* FROM query q JOIN reachable r USING(term) WHERE state='pending' AND ready_at<=? ORDER BY updated,depth,added LIMIT 1", (now,)).fetchone()
        if row is None:
            return None
        with write(db):
            taken = db.execute("""UPDATE query SET state='running',attempts=attempts+1,updated=?,
                owner=?,lease_until=? WHERE term=? AND state='pending' AND ready_at<=?""",
                (now, owner, now + claims.LEASE_SECONDS, row['term'], now)).rowcount
        if taken:
            return row
    return None


def finish_query(db, term, owner, sql, params):
    """Run a final UPDATE of a running query only while this owner still holds it."""
    done = db.execute(sql + ',owner=NULL,lease_until=NULL WHERE term=? AND owner=? AND state=?',
                      (*params, term, owner, 'running')).rowcount
    if not done:
        raise LostClaim(term)


class LostClaim(RuntimeError):
    """The query is no longer this worker's: its result is not written."""


def step(db, fetcher=fetch, owner=None):
    owner = owner or OWNER
    if is_paused(db):
        return "maintenance"
    timeframe = db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
    if fetcher is fetch and not gateway_ready(db):
        # Checked before the claim so a paused gateway leaves the query untouched.
        import branch_policy
        row = db.execute(branch_policy.REACHABLE + "SELECT q.* FROM query q JOIN reachable r USING(term) WHERE state='pending' AND ready_at<=? ORDER BY updated,depth,added LIMIT 1", (time.time(),)).fetchone()
        return 'idle' if row is None else 'no_route'
    row = claim_query(db, owner)
    if row is None:
        return 'idle'
    term = row['term']
    try:
        frame, suggestions, provider, discovery_error, delay = (
            fetcher(term, False, timeframe=timeframe) if fetcher is fetch else fetcher(term, False))
        if frame is None or frame.empty or term not in frame:
            raise ValueError('No usable timeline')
        records = [(str(date), float(r[term]), int(bool(r.get('isPartial',False)))) for date,r in frame.iterrows()]
        with write(db):
            finish_query(db, term, owner, "UPDATE query SET state='done',updated=?", (time.time(),))
            clear_network(db, 'query', [term])
            batch = db.execute('INSERT INTO batch(term,provider,fetched,geo,timeframe,rows,discovery_error) VALUES(?,?,?,?,?,?,?)',
                (term,provider,time.time(),'US',timeframe,len(records),discovery_error)).lastrowid
            db.executemany('INSERT INTO series VALUES(?,?,?,?)',[(batch,*r) for r in records])
            enqueue(db,suggestions,term,row['depth']+1)
        return 'saved'
    except LostClaim:
        log('query %r is no longer ours; result not saved', term)
        return 'error'
    except Exception as exc:
        kind, _, _ = gateway_failure(db, exc)
        if kind == 'unavailable':
            # No session could be had now: the attempt is not spent, but the term goes
            # to the back of the line, so one term that keeps failing cannot stall the
            # queue; the global pause stops the queue from asking again at once.
            with write(db):
                db.execute("UPDATE query SET state='pending',attempts=attempts-1,updated=?,owner=NULL,"
                           "lease_until=NULL WHERE term=? AND owner=? AND state='running'",
                           (time.time(), term, owner))
            return 'no_route'
        transient = kind == 'network'
        now = time.time()
        final_state = 'failed' if not transient and row['attempts'] >= 4 else 'pending'
        delay = network_delay(db, 'query', [term]) if transient else min(1800, 60 * 2**min(row['attempts'],5))
        with write(db):
            db.execute('UPDATE query SET state=?,updated=?,ready_at=?,attempts=attempts-?,owner=NULL,'
                       "lease_until=NULL WHERE term=? AND owner=? AND state='running'",
                       (final_state, now, now + delay, int(transient), term, owner))
        # The gateway failed it (502): the query waits; the log names the turn 'deferred'.
        return 'deferred' if transient else 'error'


def snapshot(db, phase):
    return {'pid':os.getpid(),'updated':time.time(),'phase':phase,'next_at':db.execute("SELECT min(ready_at) FROM query WHERE state='pending'").fetchone()[0],
            'queries':dict(db.execute('SELECT state,count(*) FROM query GROUP BY state').fetchall()),
            'batches':db.execute('SELECT count(*) FROM batch').fetchone()[0],
            'series_rows':db.execute('SELECT count(*) FROM series').fetchone()[0]}


@contextmanager
def worker_lock(slot=None):
    """Hold this process's worker slot: the given one, or the first free of N.

    OSError when it is taken (or all N are), as the single worker.lock did before.
    """
    count = worker_slots.configured(STATE/'trends.sqlite')
    with worker_slots.acquire(STATE, count, slot) as taken:
        use_slot(taken)
        yield taken


@contextmanager
def migrating(timeout=120):
    """One process at a time runs connect()'s schema changes and first-run backup."""
    from file_lock import try_lock, unlock
    STATE.mkdir(parents=True,exist_ok=True)
    deadline = time.monotonic() + timeout
    with (STATE/'migrate.lock').open('a+b') as handle:
        if handle.tell()==0:
            handle.write(b'0');handle.flush()
        while True:
            try:
                try_lock(handle)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        try:
            yield
        finally:
            unlock(handle)


from query_store import is_paused, set_paused


def recover_interrupted(db, owner=None):
    """Return interrupted work to the queue: this owner's own and expired claims only.

    Success commits the result and done state together, so a running row has no result.
    A running row of another worker with a live lease is left alone (issue #30);
    rows from before leases have no owner and are recovered as before.
    """
    owner = owner or OWNER
    with write(db):
        db.execute("""UPDATE query SET state='pending', attempts=max(0,attempts-1),
            owner=NULL, lease_until=NULL WHERE state='running'
            AND (owner IS NULL OR owner=? OR lease_until IS NULL OR lease_until<=?)""",
            (owner, time.time()))
    claims.recover(db, owner)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--status',action='store_true')
    parser.add_argument('--add',nargs='+')
    parser.add_argument('--pause',action='store_true')
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--slot',type=int,help='run as this worker slot (the supervisor passes it)')
    parser.add_argument('--slots',type=int,help=f'set the number of worker slots N (1..{worker_slots.MAX_SLOTS})')
    args=parser.parse_args()
    if args.slots is not None:
        db=connect(STATE/'trends.sqlite')
        print(worker_slots.set_slots(db,args.slots))
        db.close()
        return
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
    with worker_lock(args.slot):
        with migrating():
            db=connect(STATE/'trends.sqlite')
        recover_interrupted(db)
        with db:
            enqueue(db,seeds())
        start_logging()
        import gateway_client
        # Pages the gateway should not have given us, kept for its issues (ADR-0010).
        gateway_client.CASES = STATE / 'gateway-cases.jsonl'
        watchdog = Watchdog()
        log('queue started')
        try:
            import graph_queue, weights, related_queue, sys
            turn = 0
            failures = 0
            import branch_policy
            born = time.time()
            phase = 'start'
            while True:
                watchdog.arm()
                turn += 1
                started = time.monotonic()
                try:
                    worker_slots.heartbeat(db, SLOT, branch_policy.VERSION, phase, born)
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
                log('turn %d %s %.1fs', turn, phase, time.monotonic() - started)
                if args.once:
                    break
                if SLOT >= worker_slots.slots(db):
                    # N was lowered: this slot ends between turns, with nothing claimed.
                    log('slot %d is beyond worker_slots; exiting', SLOT)
                    break
                watchdog.turn(phase)
                if phase in ('idle', 'no_route', 'maintenance', 'crash'):
                    state = snapshot(db, phase)
                    pause = min(300, 10 * 2 ** min(failures, 5)) if phase == 'crash' else 10
                    reason = ('step crash' if phase == 'crash' else
                              'maintenance pause' if phase == 'maintenance' else
                              (pause_reason(db) or 'gateway unavailable') if phase == 'no_route' else
                              'query retry' if state['queries'].get('pending', 0) else 'queue idle')
                    log('wait %ds: %s', pause, reason)
                    time.sleep(pause)
        except BaseException as exc:
            log('queue exiting: %r', exc)
            raise
        finally:
            faulthandler.cancel_dump_traceback_later()
            try:
                # A stopped worker is not waited for by branch deletion or the panel.
                with db:
                    db.execute('DELETE FROM worker WHERE slot=? AND pid=?', (SLOT, os.getpid()))
            except Exception:
                pass
            db.close()


if __name__=='__main__':main()
