"""Live view of the collection for the branch panel (issues #25, #33): read-only.

What each worker slot is doing now, the last turns and the queue progress.
Workers record every turn in the `turn` table: slot, number, start, end, phase,
the terms it worked on and the wait after it. Everything a turn saved carries a
time and a term in the database (batch.fetched, related_response.fetched,
comparison.measured, query.added, query.updated); a turn's rows are the ones
timed inside the turn AND about its own terms, so parallel turns of other slots
never mix in. A database without turn rows (a worker of an older version) is
read from slot 0's log as before, by time window only.
Nothing here writes: short SELECTs inside the caller's read transaction.
"""
import datetime
import json
import re
import time
from collections import Counter
from pathlib import Path

import collection_health as health

FEED = 20
LOG_TAIL = 128 * 1024       # the last ~20 turns need a few KB; waits add lines
SLACK = 0.5                 # seconds around a turn for clock rounding
LINE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d+) (\d+) (.*)$')
TURN = re.compile(r'^turn (\d+) (\w+) ([\d.]+)s$')
WAIT = re.compile(r'^wait (\d+)s: (.*)$')
PAUSED = re.compile(r'^gateway paused (\d+)s: (.*)$')


def _stamp(text, ms):
    return datetime.datetime.strptime(text, '%Y-%m-%d %H:%M:%S').timestamp() + int(ms) / 1000


def events(log_path, turns=FEED + 1):
    """Worker log events, oldest first, reaching back at least `turns` turns when the log has them."""
    log_path = Path(log_path)
    found = []
    for path in (log_path, log_path.with_name(log_path.name + '.1')):
        lines = health._tail_lines(path, LOG_TAIL)
        chunk = []
        for line in lines:
            match = LINE.match(line)
            if not match:
                continue
            at, pid, message = _stamp(match.group(1), match.group(2)), int(match.group(3)), match.group(4)
            m = TURN.match(message)
            if m:
                chunk.append(dict(kind='turn', at=at, pid=pid, turn=int(m.group(1)),
                                  phase=m.group(2), duration=float(m.group(3))))
                continue
            m = WAIT.match(message)
            if m:
                chunk.append(dict(kind='wait', at=at, pid=pid, seconds=int(m.group(1)), reason=m.group(2)))
                continue
            m = PAUSED.match(message)
            if m:
                chunk.append(dict(kind='paused', at=at, pid=pid, seconds=int(m.group(1)), reason=m.group(2)))
            elif message == 'queue started':
                chunk.append(dict(kind='started', at=at, pid=pid))
            elif message.startswith('queue exiting'):
                chunk.append(dict(kind='exiting', at=at, pid=pid))
        found = chunk + found
        if sum(e['kind'] == 'turn' for e in found) >= turns or not lines:
            break
    return found


def _recent(db, sql, since):
    """Rows of a table whose ids grow with time, newest first, back to `since`."""
    rows = []
    for row in db.execute(sql):
        if row[1] is None:
            continue
        if row[1] < since - 60:   # ids follow time; a minute of slack covers clock steps
            break
        if row[1] >= since:
            rows.append(tuple(row))
    return rows


def _activity(db, since):
    """Everything saved at or after `since`, each list newest first."""
    batches = _recent(db, 'SELECT id,fetched,term,rows FROM batch ORDER BY id DESC', since)
    related = (_recent(db, 'SELECT id,fetched,parent FROM related_response ORDER BY id DESC', since)
               if health._table(db, 'related_response') else [])
    compared = (_recent(db, 'SELECT id,measured,term FROM comparison ORDER BY id DESC', since)
                if health._table(db, 'comparison') else [])
    # query has no index on time: one scan returns the few rows touched since `since`.
    touched = [tuple(r) for r in db.execute(
        "SELECT term,state,added,updated,parent FROM query WHERE updated>=? OR added>=? OR state='running'",
        (since, since))]
    return dict(batches=batches, related=related, compared=compared, touched=touched)


def _inside(at, start, end):
    return at is not None and start < at <= end


def _bounds(start, end, previous_end):
    """A turn's time span with slack, never reaching back into the previous turn."""
    start -= SLACK
    if previous_end is not None:
        start = max(start, previous_end + SLACK)
    return start, end + SLACK


def _names(terms, limit=2):
    terms = list(dict.fromkeys(terms))
    if not terms:
        return None
    text = ', '.join(terms[:limit])
    return text + (' и ещё %d' % (len(terms) - limit) if len(terms) > limit else '')


def summarize(activity, start, end, terms=None):
    """What the span (start, end] saved: counts and the query it was about.

    With `terms`, only rows about those terms count: the turn's own work.
    """
    mine = (lambda term: True) if terms is None else (lambda term: term in terms)
    batches = [b for b in activity['batches'] if _inside(b[1], start, end) and mine(b[2])]
    related = [r for r in activity['related'] if _inside(r[1], start, end) and mine(r[2])]
    compared = [c for c in activity['compared'] if _inside(c[1], start, end) and mine(c[2])]
    new = [t for t in activity['touched'] if t[4] is not None and _inside(t[2], start, end) and mine(t[4])]
    finished = [t for t in activity['touched'] if t[1] in ('done', 'failed') and _inside(t[3], start, end)
                and not _inside(t[2], start, end) and mine(t[0])]
    retried = [t for t in activity['touched'] if t[1] == 'pending' and _inside(t[3], start, end)
               and not _inside(t[2], start, end) and mine(t[0])]
    s = dict(series=len(batches), points=sum(b[3] or 0 for b in batches), related=len(related),
             compared=len(compared), new_nodes=len(new), finished=len(finished))
    if batches:
        s['kind'], s['query'] = ('сравнение' if compared else 'ряд'), _names([b[2] for b in reversed(batches)])
    elif related:
        s['kind'], s['query'] = 'связанные', _names([r[2] for r in reversed(related)])
    elif new:
        s['kind'], s['query'] = 'подсказки', Counter(t[4] for t in new).most_common(1)[0][0]
    elif compared:
        s['kind'], s['query'] = 'сравнение', _names([c[2] for c in reversed(compared)])
    elif finished or retried:
        s['kind'], s['query'] = 'ряд', _names([t[0] for t in finished + retried])
    else:
        s['kind'], s['query'] = None, None
    return s


def _saved_text(s):
    parts = []
    if s['series']:
        parts.append('рядов %d · точек %d' % (s['series'], s['points']))
    if s['related']:
        parts.append('связанных %d' % s['related'])
    if s['new_nodes']:
        parts.append('новых узлов %d' % s['new_nodes'])
    if not parts and s['compared']:
        parts.append('весов %d' % s['compared'])
    return ' · '.join(parts) or 'сохранено, новых данных нет'


def outcome(phase, s, wait, deferred=None):
    """(code, text) of one finished turn.

    `deferred` is (until, code) of a turn the gateway failed with a 502 (ADR-0010).
    """
    reason = wait['reason'] if wait else None
    if phase == 'no_route' and reason == 'gateway pool busy':
        return 'slot_pause', 'шлюз занят, пауза слота'
    if phase == 'saved':
        return 'saved', _saved_text(s)
    if phase == 'deferred':
        until, code = deferred or (None, None)
        text = 'шлюз не выполнил запрос' + (' (%s)' % code if code else '')
        return 'deferred', ('отложено до %s · %s' % (health._clock(until), text) if until else
                            'отложено · ' + text)
    if phase == 'error':
        return 'error', 'ошибка' + (' · ' + _saved_text(s) if s['series'] or s['related'] or s['new_nodes'] else '')
    if phase == 'crash':
        return 'crash', 'сбой шага'
    if phase == 'no_route':
        # The gateway has nothing to make the request with now: a normal wait (ADR-0010).
        return 'gateway_pause', 'ожидание шлюза' + (': ' + health.reason_text(reason) if reason else '')
    if phase == 'idle':
        return 'idle', 'нет готовой работы'
    if phase == 'maintenance':
        return 'maintenance', 'пауза обслуживания'
    return phase, phase


def progress(db, now):
    """Queue progress: processed of all, speed in the last hour, rough time left."""
    hour_ago = now - health.HOUR
    r = db.execute("""SELECT count(*), sum(state='done'), sum(state='failed'),
        sum(state='pending'), sum(state='running'), sum(state='maintenance_pending'),
        sum(state IN ('done','failed') AND updated>=?), sum(added>=? AND parent IS NOT NULL)
        FROM query""", (hour_ago, hour_ago)).fetchone()
    total, done, failed, pending, running, held, rate, grown = (v or 0 for v in r)
    left = pending + running + held
    return dict(total=total, processed=done + failed, done=done, failed=failed, left=left,
                share=round((done + failed) / total, 4) if total else None,
                rate_hour=rate, new_hour=grown,
                eta_seconds=round(left / rate * health.HOUR) if rate and left else None,
                growing=grown > rate)


def live(db, log_path=None, now=None, alive=health.pid_alive, feed_size=FEED):
    """One JSON-ready snapshot of the live collection; read-only."""
    now = time.time() if now is None else now
    if health._table(db, 'turn') and db.execute('SELECT 1 FROM turn LIMIT 1').fetchone():
        return _live_turns(db, now, alive, feed_size)
    log = events(log_path, feed_size + 1) if log_path is not None else []
    turns = [e for e in log if e['kind'] == 'turn']
    shown = turns[-feed_size:]
    runtime = health._runtime(db)
    seen = runtime.get('seen') if isinstance(runtime.get('seen'), (int, float)) else None
    pid = runtime.get('pid') if isinstance(runtime.get('pid'), int) else None

    starts = [t['at'] - t['duration'] for t in shown]
    since = min(starts + ([seen] if seen else []) + [now - health.HOUR]) - SLACK
    activity = _activity(db, since)

    feed = []
    previous = turns[-feed_size - 1]['at'] if len(turns) > feed_size else None
    for t in shown:
        later = [e for e in log if e['at'] > t['at'] and e['pid'] == t['pid']]
        wait = later[0] if later and later[0]['kind'] == 'wait' else None
        s = summarize(activity, *_bounds(t['at'] - t['duration'], t['at'], previous))
        previous = t['at']
        code, text = outcome(t['phase'], s, wait)
        feed.append(dict(turn=t['turn'], pid=t['pid'], end=t['at'], start=t['at'] - t['duration'],
                         duration=t['duration'], phase=t['phase'], outcome=code, text=text,
                         kind=s['kind'], query=s['query'], series=s['series'], points=s['points'],
                         related=s['related'], new_nodes=s['new_nodes'],
                         wait=wait['seconds'] if wait else None))
    feed.reverse()

    current = dict(_now(db, log, turns, activity, runtime, seen, pid, now, alive), slot=0)
    return dict(updated=now, now=current, slots=[current], feed=feed, progress=progress(db, now),
                source=str(log_path) if log_path is not None else None)


TURN_COLUMNS = ('id', 'slot', 'turn', 'pid', 'started', 'ended', 'phase', 'terms', 'wait', 'reason',
                'deferred_until', 'deferred_code')
TURN_SELECT = 'SELECT id,slot,number,pid,started,ended,phase,terms,wait,reason,%s FROM turn '


def _turn_select(db):
    # A worker of an older version has no deferred columns (ADR-0010).
    have = 'deferred_until' in health.columns(db, 'turn')
    return TURN_SELECT % ('deferred_until,deferred_code' if have else 'NULL,NULL')


def _gateway_pause(db, now):
    if not health._table(db, 'route_pause'):
        return None
    row = db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()
    if not (row and row[0] and row[0] > now):
        return None
    raw = health._setting(db, 'gateway_pause_reason')
    return dict(until=row[0], reason=health.reason_text(raw), code=raw)


def slot_pause(db, slot, now):
    """This slot's own pause after a busy gateway pool (issue #32), or None."""
    if not health._table(db, 'route_pause'):
        return None
    row = db.execute('SELECT until FROM route_pause WHERE key=?', ('gateway:w%d' % slot,)).fetchone()
    return dict(until=row[0], reason='шлюз занят') if row and row[0] and row[0] > now else None


def own_terms(db, slot, now):
    """Terms the slot's worker holds now: its claims and its running query (issue #30)."""
    owner = 'w%d' % slot
    terms = []
    if 'owner' in health.columns(db, 'query'):
        terms += [r[0] for r in db.execute("SELECT term FROM query WHERE state='running' AND owner=?", (owner,))]
    if health._table(db, 'claim'):
        terms += [r[0] for r in db.execute('SELECT term FROM claim WHERE owner=? AND lease_until>?', (owner, now))]
    return list(dict.fromkeys(terms))


def _terms(text):
    try:
        value = json.loads(text) if text else []
    except ValueError:
        return set()
    return {t for t in value if isinstance(t, str)} if isinstance(value, list) else set()


def _live_turns(db, now, alive, feed_size):
    """Every slot's state and one feed of all slots' turns, from the `turn` table."""
    workers = health.slot_workers(db, now, alive)
    select = _turn_select(db)
    rows = [dict(zip(TURN_COLUMNS, r)) for r in db.execute(
        select + 'ORDER BY id DESC LIMIT ?', (feed_size + 2 * len(workers),))]
    # Turn ids follow start times; a slot's long turn may end after later ones.
    finished = sorted((r for r in rows if r['ended'] is not None), key=lambda r: r['ended'])[-feed_size:]
    latest = {}
    for worker in workers:
        row = db.execute(select + 'WHERE slot=? ORDER BY id DESC LIMIT 1', (worker['slot'],)).fetchone()
        if row:
            latest[worker['slot']] = dict(zip(TURN_COLUMNS, row))
    starts = [r['started'] for r in finished] + [r['started'] for r in latest.values()]
    activity = _activity(db, min(starts + [now - health.HOUR]) - SLACK)

    feed = []
    for t in reversed(finished):
        s = summarize(activity, t['started'] - SLACK, t['ended'] + SLACK, _terms(t['terms']))
        wait = dict(seconds=t['wait'], reason=t['reason']) if t['wait'] is not None else None
        code, text = outcome(t['phase'], s, wait, (t['deferred_until'], t['deferred_code']))
        feed.append(dict(turn=t['turn'], slot=t['slot'], pid=t['pid'], end=t['ended'], start=t['started'],
                         duration=round(t['ended'] - t['started'], 1), phase=t['phase'], outcome=code,
                         text=text, kind=s['kind'], query=s['query'], series=s['series'], points=s['points'],
                         related=s['related'], new_nodes=s['new_nodes'],
                         wait=round(t['wait']) if t['wait'] is not None else None,
                         deferred_until=t['deferred_until'] if t['phase'] == 'deferred' else None))

    pause = _gateway_pause(db, now)
    maintenance = health._setting(db, 'maintenance_pause') == '1'
    slots = [_slot_now(db, w, latest.get(w['slot']), activity, pause, maintenance, now) for w in workers]
    return dict(updated=now, now=slots[0], slots=slots, feed=feed, progress=progress(db, now), source='turn')


def _slot_now(db, worker, last, activity, pause, maintenance, now):
    slot, pid, seen = worker['slot'], worker['pid'], worker['seen']
    result = dict(slot=slot, state='unknown', pid=pid, seen=seen, since=None, turn=None, next_at=None,
                  query=None, phase=None, saved=None, pause=pause or slot_pause(db, slot, now),
                  maintenance=maintenance)
    if seen is None:
        result.update(state='absent', phase='Работник слота не запущен')
        return result
    if worker['alive'] is False:
        result.update(state='stopped', since=(last['ended'] or last['started']) if last else seen,
                      phase='Работник остановлен: процесс %d завершён' % pid)
        return result
    if now - seen > health.WORKER_SILENT:
        result.update(state='silent', since=seen, phase='Работник не отвечает')
        return result
    if last is None or last['pid'] != pid:
        result.update(state='between', since=seen, phase='запуск')
        return result
    if last['ended'] is None:
        terms = own_terms(db, slot, now)
        s = summarize(activity, last['started'] - SLACK, now, set(terms))
        running = [t for t in activity['touched'] if t[1] == 'running' and t[0] in terms]
        result.update(state='turn', since=last['started'], turn=last['turn'], saved=s)
        if running:
            result.update(query=running[0][0], phase='ряд Trends')
        elif s['series']:
            result.update(query=s['query'], phase='сравнение сохранено (%s), загружаются связанные' % _saved_text(s))
        elif s['related'] or s['new_nodes']:
            result.update(query=s['query'], phase='%s: %s' % (s['kind'], _saved_text(s)))
        else:
            result.update(query=_names(terms), phase='запрос к Google, сохранений пока нет')
        return result
    if last['wait'] is not None:
        result.update(state='waiting', since=last['ended'], next_at=last['ended'] + last['wait'],
                      phase='ожидание %d с: %s' % (last['wait'], health.reason_text(last['reason'])))
        return result
    if last['phase'] == 'deferred':
        result.update(state='between', since=last['ended'],
                      phase='ход %d: %s, следующий начинается' % (
                          last['turn'], outcome('deferred', None, None,
                                                (last['deferred_until'], last['deferred_code']))[1]))
        return result
    result.update(state='between', since=last['ended'],
                  phase='ход %d завершён, следующий начинается' % last['turn'])
    return result


def _now(db, log, turns, activity, runtime, seen, pid, now, alive):
    pause_until = None
    if health._table(db, 'route_pause'):
        row = db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()
        pause_until = row[0] if row and row[0] and row[0] > now else None
    raw = health._setting(db, 'gateway_pause_reason')
    pause = dict(until=pause_until, reason=health.reason_text(raw), code=raw) if pause_until else None
    # A mid-turn 'gateway paused' line does not end the turn.
    marks = [e for e in log if e['kind'] != 'paused']
    last = marks[-1] if marks else None
    last_turn = turns[-1] if turns else None
    running = sorted((t for t in activity['touched'] if t[1] == 'running'), key=lambda t: t[3] or 0)
    result = dict(state='unknown', pid=pid, seen=seen, since=None, turn=None, next_at=None,
                  query=None, phase=None, saved=None, pause=pause,
                  maintenance=health._setting(db, 'maintenance_pause') == '1')

    if pid and alive(pid) is False:
        result.update(state='stopped', since=last['at'] if last else seen,
                      phase='Работник остановлен: процесс %d завершён' % pid)
        return result
    if seen is None or now - seen > health.WORKER_SILENT:
        result.update(state='silent', since=seen, phase='Работник не отвечает')
        return result
    if last is None or seen >= last['at']:
        # The heartbeat comes after the last log line: a turn is under way since `seen`.
        s = summarize(activity, *_bounds(seen, now, last_turn['at'] if last_turn else None))
        number = last_turn['turn'] + 1 if last_turn and last_turn['pid'] == pid else None
        result.update(state='turn', since=seen, turn=number, saved=s)
        if running:
            result.update(query=running[-1][0], phase='ряд Trends')
        elif s['series']:
            result.update(query=s['query'], phase='сравнение сохранено (%s), загружаются связанные' % _saved_text(s))
        elif s['related'] or s['new_nodes']:
            result.update(query=s['query'], phase='%s: %s' % (s['kind'], _saved_text(s)))
        else:
            result.update(phase='запрос к Google, сохранений пока нет')
        return result
    if last['kind'] == 'wait':
        result.update(state='waiting', since=last['at'], next_at=last['at'] + last['seconds'],
                      phase='ожидание %d с: %s' % (last['seconds'], health.reason_text(last['reason'])))
        return result
    result.update(state='between', since=last['at'],
                  phase='ход %d завершён, следующий начинается' % last_turn['turn'] if last_turn else 'запуск')
    return result
