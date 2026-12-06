"""Read-only health of Google Trends collection for the branch panel (issue #16).

Everything comes from the queue database and the worker's own log next to it.
Nothing here writes: short SELECTs inside the caller's read transaction.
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
ATTEMPTED = {'saved', 'error', 'crash'}
FAILED = {'error', 'crash'}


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


def _clock(timestamp):
    return time.strftime('%H:%M', time.localtime(timestamp))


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
        sum(state='running' AND coalesce(updated,0)<?)
        FROM query""", (hour_ago, day_ago, now, now - STUCK_RUNNING)).fetchone()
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
    pause = dict(active=bool(until and until > now), until=until,
                 reason=_setting(db, 'gateway_pause_reason') if until and until > now else None)

    runtime = _runtime(db)
    seen = runtime.get('seen') if isinstance(runtime.get('seen'), (int, float)) else None
    pid = runtime.get('pid') if isinstance(runtime.get('pid'), int) else None
    worker = dict(pid=pid, seen=seen, silent=None if seen is None else round(now - seen),
                  alive=alive(pid) if pid else None,
                  maintenance=_setting(db, 'maintenance_pause') == '1')

    attempts = dict(hour=0, failed=0, share=None, no_route=0, source=None)
    if log_path is not None:
        attempts['source'] = str(log_path)
        for _, phase in turns(log_path, hour_ago):
            attempts['hour'] += phase in ATTEMPTED
            attempts['failed'] += phase in FAILED
            attempts['no_route'] += phase == 'no_route'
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

    result = dict(updated=now, series=series, nodes=nodes, queue=queue, pause=pause,
                  worker=worker, attempts=attempts, hourly=hourly, checks=checks)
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
    if worker['maintenance']:
        return dict(level='yellow', code='maintenance', text='Сбор на паузе обслуживания')
    if pause['active']:
        return dict(level='yellow', code='gateway_pause',
                    text='Пауза шлюза до %s (%s)' % (_clock(pause['until']), pause['reason'] or 'причина не записана'))
    if not queue['pending'] and not queue.get('discovery_pending') and not queue.get('related_pending'):
        return dict(level='yellow', code='queue_empty', text='Очередь пуста')
    last = series['last']
    if last is None or now - last > STALE_SERIES:
        minutes = None if last is None else int((now - last) // 60)
        return dict(level='red', code='no_series',
                    text='Нет новых рядов' + ('' if minutes is None else ' %d мин' % minutes))
    return dict(level='green', code='collecting', text='Сбор идёт')
