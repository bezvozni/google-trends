"""Google Trends queue worker through the local Request Gateway (one of N worker slots).

A turn is a comparison (weights.step: timeline, weights and related queries) or
suggestions (graph_queue.step), ADR-0016. The step modules receive this module
as their queue: they call is_paused, gateway_ready, gateway_failure,
network_delay, clear_network, enqueue and read OWNER from it.
"""
import argparse
from contextlib import contextmanager
import faulthandler
import json
import logging
import logging.handlers
from pathlib import Path
import os
import random
import re
import sqlite3
import sys
import time
import traceback

from trends.db import branch_policy
from trends.db import claims
from trends.db.claims import write
from trends.file_lock import try_lock, unlock
from trends.google import gateway_client
from trends.google.gateway_client import GatewayError, classify, google_blocked, session_at_fault, status_code
from trends.google.google_response import error_state, is_network_failure
from trends.collector import graph_queue
from trends.collector import observability
from trends.db.query_store import enqueue, is_paused, set_paused  # noqa: F401 (is_paused: the steps call queue.is_paused)
from trends.collector import related_queue
from trends.collector import weights
from trends.collector import worker_slots

from trends import paths
from trends.paths import ROOT  # noqa: F401 (tests make temporary folders in it)
STATE = paths.QUEUE
SEEDS = ['vpn', 'proxy', 'buy vpn', 'buy proxy', 'residential proxies',
         'ugc creator', 'ugc ads', 'short form video agency',
         'video editing services', 'tiktok video editor']


def seeds(state=None):
    """Roots: data/queue/seeds.txt when present (issue #57), one per line, # comments; else SEEDS."""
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


def log(message, *args, level=None):
    """A line of worker.log. With a level it is notable (start, pause, crash, exit) and goes to Loki too."""
    try:
        extra = {'notable': True} if level else None
        _log.log(level or logging.INFO, redact(message % args if args else message), extra=extra)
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
                (now - self.last_progress) / 60, phase, level=logging.ERROR)
            faulthandler.dump_traceback(file=self.dump, all_threads=True)
            self.dump.flush()
            raise SystemExit(4)


def database():
    return paths.database(STATE)


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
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
    graph_queue.initialize(db)
    branch_policy.initialize(db)
    weights.initialize(db)
    related_queue.initialize(db)
    return db


# The Request Gateway chooses routes, sessions and exits itself. The queue keeps
# one global pause in route_pause under this key. The Hub-era tables route_pause
# (per route), hub_busy_route and route_health stay in the schema with their data.
GATEWAY = 'gateway'
UNAVAILABLE_PAUSE = 60      # unavailable without retry_after (gateway down, no route): our own minute
NETWORK_RETRY = 60          # a task's wait after a 502 or transient failure, doubled per one in a row
NETWORK_RETRY_CAP = 86400   # ... up to a day (ADR-0010; same shape as weights.retry_delay, #27)
POOL_BUSY_PAUSE = 20        # gateway pool busy: only this slot waits, plus jitter (ADR-0007)
POOL_BUSY_JITTER = 10
BLOCK_PAUSE = 60            # Google refused a request (403/429 page): every slot waits, doubled per refusal in a row
BLOCK_PAUSE_CAP = 1800      # ... up to 30 min; a saved turn clears the streak (issue #68, ADR-0018)
BLOCK_STREAK = 'google_block_streak'
# Own pace (issue #69): a turn that asked Google starts at least this many seconds
# after the previous one started, per worker slot. Env TRENDS_TURN_INTERVAL; 0 is off.
TURN_INTERVAL = float(os.environ.get('TRENDS_TURN_INTERVAL', '20'))
ASKED_GOOGLE = ('saved', 'deferred', 'error')


def slot_key():
    """route_pause key of this worker slot's own pause (pool_busy)."""
    return f'{GATEWAY}:w{gateway_client.worker_key.slot}'


def _extend_pause(db, key, until):
    """Store a pause that ends at `until`, unless a longer one is already stored."""
    db.execute("""INSERT INTO route_pause VALUES(?,?) ON CONFLICT(key)
                  DO UPDATE SET until=max(until, excluded.until)""", (key, until))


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
        _extend_pause(db, GATEWAY, until)
        db.execute("""INSERT OR REPLACE INTO setting SELECT 'gateway_pause_reason', ?
                      WHERE (SELECT until FROM route_pause WHERE key=?)=?""", (reason, GATEWAY, until))
        until = _paused_until(db, GATEWAY)
    log('gateway paused %.0fs: %s', until - time.time(), reason, level=logging.WARNING)
    return until


def end_gateway_pause(db):
    """Lift the global and this slot's pause at once (tests and manual recovery)."""
    with write(db):
        db.execute('DELETE FROM route_pause WHERE key IN (?,?)', (GATEWAY, slot_key()))


def pause_slot(db, seconds):
    """Pause only this worker slot: the gateway pool was busy, other workers go on."""
    until = time.time() + seconds
    with write(db):
        _extend_pause(db, slot_key(), until)
    log('slot paused %.0fs: gateway pool busy', seconds, level=logging.INFO)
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


def block_pause(db):
    """Pause after one more Google refusal in a row: 60 s x 2^n, at most 30 min (ADR-0018)."""
    with write(db):
        row = db.execute('UPDATE setting SET value=CAST(value AS INTEGER)+1 WHERE key=? RETURNING value',
                         (BLOCK_STREAK,)).fetchone()
        count = int(row[0]) if row else 1
        if row is None:
            db.execute("INSERT INTO setting VALUES(?, '1')", (BLOCK_STREAK,))
    return min(BLOCK_PAUSE_CAP, BLOCK_PAUSE * 2 ** min(count - 1, 16))


def clear_block(db):
    """A saved turn: Google answers again, the next refusal waits a minute."""
    if db.execute('SELECT 1 FROM setting WHERE key=?', (BLOCK_STREAK,)).fetchone():
        with write(db):
            db.execute('DELETE FROM setting WHERE key=?', (BLOCK_STREAK,))


def failed_operation(exc):
    """Classify a failure; rotate the worker's key only if the session may be at fault.

    Google HTTP or challenge errors, exhausted gateway attempts and a failed route
    start a fresh gateway session. A stopped gateway, no route, a closed session,
    parse or data errors keep the key: each new key leaves the old session idle
    until its ttl (issue #32). pool_busy rotates only when it repeats on the key.
    """
    if session_at_fault(exc):
        gateway_client.worker_key.rotate()
    elif isinstance(exc, GatewayError) and exc.pool_busy:
        gateway_client.worker_key.busy()
    return classify(exc)


def gateway_failure(db, exc):
    """Classify one failed Google operation and pause as the gateway says (ADR-0010).

    Returns (kind, status, retry_at): kind is 'unavailable' (the gateway has nothing
    to make the request with: wait, no attempt spent), 'network' (502 or a transient
    failure: the URL waits, no attempt spent) or 'error'. The gateway holds every
    pause after Google's 429: its retry_after is the same for every client and key
    of the site, so every slot waits exactly that, with no backoff of our own.
    A refusal that still reaches us as a Google page (403 or 429) is 'unavailable'
    too, with our own pause that grows while it repeats (ADR-0018).
    """
    kind = failed_operation(exc)
    if google_blocked(exc):
        # Google refused the request (a "Sorry..." page, 403 or 429): the query is not at
        # fault, so it keeps its attempts and its place; every slot rests (issue #68, ADR-0018).
        return 'unavailable', 'google_blocked', pause_gateway(
            db, block_pause(db), 'google blocked (HTTP %d)' % status_code(exc))
    state = error_state(exc)
    retry_after = getattr(exc, 'retry_after', None)
    if kind == 'unavailable' and retry_after is not None:
        limited = getattr(exc, 'rate_limited', False)
        reason = 'rate limited' if limited else 'gateway %s' % getattr(exc, 'code', 'unavailable')
        return ('unavailable', 'rate_limited' if limited else 'gateway_unavailable',
                pause_gateway(db, retry_after, reason))
    if kind == 'unavailable' and getattr(exc, 'pool_busy', False):
        # Too many requests at once: this slot steps back, the others keep going.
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


def snapshot(db, phase):
    """The --status summary."""
    return {
        'pid': os.getpid(),
        'updated': time.time(),
        'phase': phase,
        'next_at': db.execute("SELECT min(ready_at) FROM query WHERE state='pending'").fetchone()[0],
        'queries': dict(db.execute('SELECT state,count(*) FROM query GROUP BY state').fetchall()),
        'batches': db.execute('SELECT count(*) FROM batch').fetchone()[0],
        'series_rows': db.execute('SELECT count(*) FROM series').fetchone()[0],
    }


@contextmanager
def worker_lock(slot=None):
    """Hold this process's worker slot: the given one, or the first free of N.

    OSError when it is taken (or all N are), as the single worker.lock did before.
    """
    count = worker_slots.configured(database())
    with worker_slots.acquire(STATE, count, slot) as taken:
        use_slot(taken)
        yield taken


@contextmanager
def migrating(timeout=120):
    """One process at a time runs connect()'s schema changes and first-run backup."""
    STATE.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with (STATE / 'migrate.lock').open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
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


def recover_interrupted(db, owner=None):
    """Return interrupted work to the queue: this owner's own and expired claims only.

    No current step marks a query running (ADR-0016); this recovers rows left by
    older versions. A running row of another worker with a live lease is left
    alone (issue #30); rows from before leases have no owner.
    """
    owner = owner or OWNER
    with write(db):
        db.execute("""UPDATE query SET state='pending', attempts=max(0,attempts-1),
            owner=NULL, lease_until=NULL WHERE state='running'
            AND (owner IS NULL OR owner=? OR lease_until IS NULL OR lease_until<=?)""",
            (owner, time.time()))
    claims.recover(db, owner)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--add', nargs='+')
    parser.add_argument('--pause', action='store_true')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--slot', type=int, help='run as this worker slot (the supervisor passes it)')
    parser.add_argument('--slots', type=int, help=f'set the number of worker slots N (1..{worker_slots.MAX_SLOTS})')
    return parser.parse_args(argv)


def run_command(args):
    """Run a one-shot CLI command; False when args ask for the worker loop."""
    if args.slots is not None:
        action = lambda db: print(worker_slots.set_slots(db, args.slots))
    elif args.pause or args.resume:
        action = lambda db: set_paused(db, args.pause)
    elif args.status:
        action = lambda db: print(json.dumps(snapshot(db, 'status')))
    elif args.add:
        def action(db):
            with db:
                enqueue(db, args.add, revive=True)
    else:
        return False
    db = connect(database())
    try:
        action(db)
    finally:
        db.close()
    return True


def take_turn(db, turn):
    """One turn: weights, then weights with related queries first, then suggestions.

    A comparison turn with nothing to compare asks for suggestions instead.
    Returns (kind, phase): kind is 'suggestions', 'weights' or 'weights_related'.
    """
    queue = sys.modules[__name__]
    if turn % 3 == 0:
        return 'suggestions', graph_queue.step(db, queue)
    kind = 'weights_related' if turn % 3 == 2 else 'weights'
    phase = weights.step(db, queue, related_first=kind == 'weights_related')
    if phase == 'idle':
        kind, phase = 'suggestions', graph_queue.step(db, queue)
    return kind, phase


def wait_after(db, phase, failures):
    """(seconds, reason) to wait before the next turn, or None to go on at once.

    Every wait reads the database first, outside the step's try: a database that
    cannot be read ends the worker, and the supervisor starts a fresh process.
    """
    if phase not in ('idle', 'no_route', 'maintenance', 'crash'):
        return None
    pending = db.execute("SELECT 1 FROM query WHERE state='pending' LIMIT 1").fetchone()
    if phase == 'crash':
        return min(300, 10 * 2 ** min(failures, 5)), 'step crash'
    if phase == 'maintenance':
        return 10, 'maintenance pause'
    if phase == 'no_route':
        return 10, pause_reason(db) or 'gateway unavailable'
    return 10, 'query retry' if pending else 'queue idle'


def pace(phase, elapsed):
    """Seconds to wait after a turn that asked Google, so turns start TURN_INTERVAL apart."""
    if phase not in ASKED_GOOGLE:
        return 0
    return max(0.0, TURN_INTERVAL - elapsed)


def run_worker(db, once=False):
    """Turns until --once, a lowered slot count, the watchdog or an exception ends them."""
    watchdog = Watchdog()
    log('queue started (slot %d, worker_slots %d, turn interval %gs)', SLOT, worker_slots.slots(db),
        TURN_INTERVAL, level=logging.INFO)
    turn = failures = 0
    born = time.time()
    phase = 'start'
    while True:
        watchdog.arm()
        turn += 1
        started = time.monotonic()
        kind = 'unknown'
        # One span per turn: the step's Google operation, saves and gateway requests nest in it.
        with observability.tracer.start_as_current_span('take turn') as span:
            try:
                worker_slots.heartbeat(db, SLOT, branch_policy.VERSION, phase, born)
                branch_policy.heartbeat(db)
                kind, phase = take_turn(db, turn)
                failures = 0
                if phase == 'saved':
                    clear_block(db)
            except Exception as exc:
                # A bug or a database hiccup in one step must not end the queue.
                failures += 1
                phase = 'crash'
                span.record_exception(exc)
                observability.fail(span, type(exc).__name__)
                log('step crashed (%d in a row): %s', failures,
                    ''.join(traceback.format_exception_only(type(exc), exc)).strip(), level=logging.ERROR)
                log('%s', ''.join(traceback.format_tb(exc.__traceback__)))
            elapsed = time.monotonic() - started
            labels = {'trends.turn.kind': kind, 'trends.outcome': observability.outcome(phase)}
            span.set_attributes({**labels, 'trends.turn.phase': phase})
            observability.TURNS.add(1, labels)
            observability.TURN_TIME.record(elapsed, labels)
            log('turn %d %s %.1fs', turn, phase, elapsed)
        if once:
            return
        if SLOT >= worker_slots.slots(db):
            # N was lowered: this slot ends between turns, with nothing claimed.
            log('slot %d is beyond worker_slots; exiting', SLOT, level=logging.INFO)
            return
        watchdog.turn(phase)
        wait = wait_after(db, phase, failures)
        if wait:
            log('wait %ds: %s', *wait)
            sleep(*wait)
        else:
            seconds = pace(phase, time.monotonic() - started)
            if seconds > 0:
                log('wait %.0fs: pace', seconds)
                sleep(seconds, 'pace')


def sleep(seconds, reason):
    """Wait between turns as a span `wait <reason>`: a pause is seen and explained, not a hang."""
    code = observability.wait_reason(reason)
    labels = {'trends.wait.reason': code}
    with observability.tracer.start_as_current_span(
            'wait ' + code, attributes={**labels, 'trends.wait.seconds': float(seconds)}):
        observability.WAITS.add(1, labels)
        observability.WAIT_TIME.record(float(seconds), labels)
        time.sleep(seconds)


def main(argv=None):
    args = parse_args(argv)
    if run_command(args):
        return
    with worker_lock(args.slot):
        with migrating():
            db = connect(database())
        recover_interrupted(db)
        with db:
            enqueue(db, seeds())
        start_logging()
        try:
            observability.setup(SLOT, _log, database())
        except Exception as exc:
            # Without OpenTelemetry the worker collects the same (ADR-0022).
            log('OpenTelemetry is off: %r', exc, level=logging.WARNING)
        # Pages the gateway should not have given us, kept for its issues (ADR-0010).
        gateway_client.CASES = STATE / 'gateway-cases.jsonl'
        try:
            run_worker(db, args.once)
        except BaseException as exc:
            log('queue exiting: %r', exc, level=logging.WARNING)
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


if __name__ == '__main__':
    main()
