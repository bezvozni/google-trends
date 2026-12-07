"""Read-only health of Google Trends collection for the branch panel (issues #16, #33).

Everything comes from the queue database: the `worker` and `turn` tables of the
worker slots (issue #31), or slot 0's log next to it for a worker of an older
version. Nothing here writes: short SELECTs inside the caller's read transaction.
"""
import ctypes
import datetime
import os
import re
import time
from pathlib import Path

HOUR = 3600
DAY = 86400
# The worker writes its heartbeat when a turn starts; its watchdog ends a turn
# blocked for STALL_SECONDS (20 min). Silence beyond that means it is gone.
WORKER_SILENT = 21 * 60
STALE_SERIES = 30 * 60      # no new Trends series for this long while work is ready
STUCK_RUNNING = 15 * 60     # a query left in state 'running' for longer is stuck
LOG_TAIL = 512 * 1024       # bytes read from the end of each log file
TURN = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \d+ turn \d+ (\w+) ')
# 'deferred': the gateway failed the request (502) and the task waits (ADR-0010).
# It is a failed attempt, shown apart because the gateway, not the collector, failed.
ATTEMPTED = {'saved', 'error', 'crash', 'deferred'}
FAILED = {'error', 'crash', 'deferred'}
CASES = 'gateway-cases.jsonl'   # pages kept for the gateway's issues (ADR-0010)
CASES_TAIL = 2 * 1024 * 1024
# Why a worker waits, as the worker writes it, in words for the panel.
REASONS = {
    'rate limited': 'Google ограничил частоту, шлюз ждёт',
    'gateway unavailable': 'шлюз недоступен',
    'gateway pool busy': 'шлюз занят',
    'gateway route_resting': 'маршруты шлюза отдыхают',
    'gateway rate_limited': 'Google ограничил частоту, шлюз ждёт',
    'query retry': 'ждут повтора',
    'queue idle': 'нет готовой работы',
    'step crash': 'сбой шага',
    'maintenance pause': 'пауза обслуживания',
}


def reason_text(reason):
    """A worker's wait reason in words; an unknown gateway code is shown as is."""
    if not reason:
        return 'причина не записана'
    if reason in REASONS:
        return REASONS[reason]
    if reason.startswith('gateway '):
        return 'шлюз просит подождать: ' + reason[len('gateway '):]
    return reason


def gateway_reason(reason):
    """True when the wait is the gateway's: a normal wait, not a collector fault."""
    return bool(reason) and (reason == 'rate limited' or reason.startswith('gateway '))


def pid_alive(pid):
    """True/False when the OS can tell, None when it cannot. Never signals the process."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            # 87: no such process. Access denied still means it exists.
            return False if ctypes.get_last_error() == 87 else None
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                return None
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)  # POSIX: signal 0 only checks existence
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _tail_lines(path, tail=LOG_TAIL):
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - tail))
            data = handle.read()
    except OSError:
        return []
    lines = data.decode('utf-8', 'replace').splitlines()
    return lines[1:] if size > tail else lines  # the first line may be cut


def turns(log_path, since):
    """(timestamp, phase) of worker turns at or after `since`, oldest first.

    Reads the tail of worker.log and, when that does not reach back far enough,
    of the rotated worker.log.1.
    """
    log_path = Path(log_path)
    # The log's local-time text sorts like time: skip old lines without parsing them.
    cutoff = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(since))
    found = []
    for path in (log_path, log_path.with_name(log_path.name + '.1')):
        lines = _tail_lines(path)
        older = []
        reached = False
        for line in lines:
            match = TURN.match(line)
            if not match:
                continue
            if match.group(1) < cutoff:
                reached = True
                continue
            stamp = datetime.datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S').timestamp()
            older.append((stamp, match.group(2)))
        found = older + found
        if reached or not lines:
            break
    return found


def _count(db, sql, *args):
    return db.execute(sql, args).fetchone()[0]


def _hourly(db, sql, start):
    buckets = [0] * 24
    for hour, count in db.execute(sql, (start, start, start + DAY)):
        if 0 <= hour < 24:
            buckets[int(hour)] += count
    return buckets


def _runtime(db):
    import json
    row = db.execute("SELECT value FROM setting WHERE key='branch_policy_runtime'").fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def _setting(db, key):
    row = db.execute('SELECT value FROM setting WHERE key=?', (key,)).fetchone()
    return row[0] if row else None


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def columns(db, table):
    return {row[1] for row in db.execute('PRAGMA table_info(%s)' % table)}


def slot_workers(db, now, alive=pid_alive):
    """One entry per worker slot: the N configured slots and any other slot heard lately.

    Slot 0 of a worker that writes no `worker` row uses the old runtime setting.
    """
    import worker_slots
    count = worker_slots.clamp(_setting(db, 'worker_slots') or worker_slots.DEFAULT_SLOTS)
    rows = {}
    if _table(db, 'worker'):
        rows = {r[0]: dict(pid=r[1], seen=r[2]) for r in db.execute('SELECT slot,pid,seen FROM worker')}
    if 0 not in rows:
        runtime = _runtime(db)
        rows[0] = dict(pid=runtime.get('pid') if isinstance(runtime.get('pid'), int) else None,
                       seen=runtime.get('seen') if isinstance(runtime.get('seen'), (int, float)) else None)
    slots = sorted(set(range(count)) | {slot for slot, r in rows.items()
                                         if r['seen'] is not None and now - r['seen'] <= WORKER_SILENT})
    result = []
    for slot in slots:
        r = rows.get(slot, dict(pid=None, seen=None))
        result.append(dict(slot=slot, pid=r['pid'], seen=r['seen'],
                           silent=None if r['seen'] is None else round(now - r['seen']),
                           alive=alive(r['pid']) if r['pid'] else None))
    return result


def _down(worker, now):
    return worker['alive'] is False or worker['seen'] is None or now - worker['seen'] > WORKER_SILENT


def _attempts(counts):
    a = dict(hour=0, failed=0, share=None, no_route=0, deferred=0)
    for phase, count in counts:
        a['hour'] += count * (phase in ATTEMPTED)
        a['failed'] += count * (phase in FAILED)
        a['no_route'] += count * (phase == 'no_route')
        a['deferred'] += count * (phase == 'deferred')
    if a['hour']:
        a['share'] = round(a['failed'] / a['hour'], 3)
    return a


def _clock(timestamp):
    return time.strftime('%H:%M', time.localtime(timestamp))


def gateway_cases(path, now):
    """Pages kept for the gateway's issues (ADR-0010): counts for the hour and the day, the last one."""
    import json
    result = dict(hour=0, day=0, last=None, problem=None, path=str(path) if path else None)
    if path is None:
        return result
    for line in _tail_lines(path, CASES_TAIL):
        try:
            case = json.loads(line)
            at = datetime.datetime.fromisoformat(case['at']).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if at >= now - DAY:
            result['day'] += 1
            result['hour'] += at >= now - HOUR
        if result['last'] is None or at >= result['last']:
            result['last'], result['problem'] = at, case.get('problem')
    return result


def health(db, log_path=None, now=None, alive=pid_alive):
    """One JSON-ready snapshot of collection health; read-only."""
    now = time.time() if now is None else now
    hour_ago, day_ago = now - HOUR, now - DAY
    # Hourly buckets end at the current hour's end, oldest first.
    start = (int(now // HOUR) + 1) * HOUR - DAY

    series = dict(hour=_count(db, 'SELECT count(*) FROM batch WHERE fetched>=?', hour_ago),
                  day=_count(db, 'SELECT count(*) FROM batch WHERE fetched>=?', day_ago),
                  last=_count(db, 'SELECT max(fetched) FROM batch'))
    # One pass over query instead of one scan per figure.
    q = db.execute("""SELECT
        sum(added>=?), sum(added>=?), max(added),
        sum(state='pending'), sum(state='pending' AND coalesce(ready_at,0)<=?),
        sum(state='running'), sum(state='failed'),
        sum(state='running' AND %s<?)
        FROM query""" % (
        # A claimed query (issue #30) is stuck only when its lease ran out.
        'coalesce(lease_until,coalesce(updated,0)+%d)' % STUCK_RUNNING
        if 'lease_until' in columns(db, 'query') else 'coalesce(updated,0)+%d' % STUCK_RUNNING),
        (hour_ago, day_ago, now, now)).fetchone()
    q = [value or 0 for value in q[:2]] + [q[2]] + [value or 0 for value in q[3:]]
    nodes = dict(hour=q[0], day=q[1], last=q[2])
    queue = dict(pending=q[3], ready=q[4], running=q[5], failed=q[6])
    if _table(db, 'discovery'):
        queue['discovery_pending'] = _count(db, "SELECT count(*) FROM discovery WHERE state='pending'")
    if _table(db, 'related_job'):
        queue['related_pending'] = _count(db, "SELECT count(*) FROM related_job WHERE state='pending'")

    until = None
    if _table(db, 'route_pause'):
        row = db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()
        until = row[0] if row else None
    raw = _setting(db, 'gateway_pause_reason') if until and until > now else None
    pause = dict(active=bool(until and until > now), until=until,
                 reason=reason_text(raw) if until and until > now else None, code=raw)

    slots = slot_workers(db, now, alive)
    # The collection as a whole answers while any slot does: the freshest one that is not gone.
    heard = [w for w in slots if w['seen'] is not None]
    best = max([w for w in heard if w['alive'] is not False] or heard or slots, key=lambda w: w['seen'] or 0)
    worker = dict(pid=best['pid'], seen=best['seen'], silent=best['silent'], alive=best['alive'],
                  maintenance=_setting(db, 'maintenance_pause') == '1')

    attempts = dict(hour=0, failed=0, share=None, no_route=0, deferred=0, source=None)
    per_slot = {}
    if _table(db, 'turn') and db.execute('SELECT 1 FROM turn LIMIT 1').fetchone():
        counts = {}
        for slot, phase, count in db.execute(
                'SELECT slot,phase,count(*) FROM turn WHERE ended>=? GROUP BY slot,phase', (hour_ago,)):
            counts.setdefault(slot, []).append((phase, count))
        per_slot = {slot: _attempts(c) for slot, c in counts.items()}
        attempts = dict(_attempts([pc for c in counts.values() for pc in c]), source='turn')
    elif log_path is not None:
        attempts['source'] = str(log_path)
        for _, phase in turns(log_path, hour_ago):
            attempts['hour'] += phase in ATTEMPTED
            attempts['failed'] += phase in FAILED
            attempts['no_route'] += phase == 'no_route'
            attempts['deferred'] += phase == 'deferred'
        if attempts['hour']:
            attempts['share'] = round(attempts['failed'] / attempts['hour'], 3)

    hourly = dict(start=start,
                  series=_hourly(db, 'SELECT CAST((fetched-?)/3600 AS INTEGER) h,count(*) FROM batch WHERE fetched>=? AND fetched<? GROUP BY h', start),
                  nodes=_hourly(db, 'SELECT CAST((added-?)/3600 AS INTEGER) h,count(*) FROM query WHERE added>=? AND added<? GROUP BY h', start))

    checks = dict(
        series_without_points=_count(db, 'SELECT count(*) FROM batch b WHERE b.fetched>=? AND NOT EXISTS (SELECT 1 FROM series s WHERE s.batch_id=b.id)', day_ago),
        # IN keeps the series primary key (batch_id,date) as the access path.
        values_out_of_range=_count(db, 'SELECT count(*) FROM series s WHERE s.batch_id IN (SELECT id FROM batch WHERE fetched>=?) AND (s.value IS NULL OR s.value<0 OR s.value>100)', day_ago),
        stuck_running=q[7])

    for w in slots:
        w['attempts'] = per_slot.get(w['slot'], _attempts([]))
        w['pause'] = None
        if _table(db, 'route_pause'):
            row = db.execute('SELECT until FROM route_pause WHERE key=?', ('gateway:w%d' % w['slot'],)).fetchone()
            if row and row[0] and row[0] > now:
                w['pause'] = dict(until=row[0], reason='шлюз занят')

    result = dict(updated=now, series=series, nodes=nodes, queue=queue, pause=pause,
                  worker=worker, slots=slots, attempts=attempts, hourly=hourly, checks=checks,
                  cases=gateway_cases(Path(log_path).parent / CASES if log_path is not None else None, now))
    result['verdict'] = verdict(result, now)
    return result


def verdict(h, now):
    """Traffic light: (level, text). The first matching rule wins."""
    worker, pause, series, queue = h['worker'], h['pause'], h['series'], h['queue']
    if worker['alive'] is False:
        return dict(level='red', code='worker_stopped',
                    text='Работник не отвечает: процесс %s завершён' % worker['pid'])
    if worker['seen'] is None or now - worker['seen'] > WORKER_SILENT:
        minutes = None if worker['seen'] is None else int((now - worker['seen']) // 60)
        return dict(level='red', code='worker_silent',
                    text='Работник не отвечает' + ('' if minutes is None else ' %d мин' % minutes))
    down = [w['slot'] for w in h.get('slots', []) if _down(w, now)]
    if down:
        return dict(level='yellow', code='slot_down',
                    text='Не отвечает слот %s из %d' % (', '.join(map(str, down)), len(h['slots'])))
    if worker['maintenance']:
        return dict(level='yellow', code='maintenance', text='Сбор на паузе обслуживания')
    if pause['active']:
        return dict(level='yellow', code='gateway_pause',
                    text='Пауза шлюза до %s (%s)' % (_clock(pause['until']), pause['reason'] or 'причина не записана'))
    if not queue['pending'] and not queue.get('discovery_pending') and not queue.get('related_pending'):
        return dict(level='yellow', code='queue_empty', text='Очередь пуста')
    last = series['last']
    if last is not None and pause['until'] and pause['until'] <= now:
        # Waiting out the gateway's pause is not a stall: count from its end.
        last = max(last, pause['until'])
    if last is None or now - last > STALE_SERIES:
        minutes = None if last is None else int((now - last) // 60)
        return dict(level='red', code='no_series',
                    text='Нет новых рядов' + ('' if minutes is None else ' %d мин' % minutes))
    return dict(level='green', code='collecting', text='Сбор идёт')
