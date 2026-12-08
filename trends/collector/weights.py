"""Comparable weights from joint Trends batches, with explicit rounding bounds."""
import datetime
import json
import math
import time

from trends.db import branch_policy
from trends.db import claims
from trends.db.claims import write
from trends.google import gateway_client
from trends.collector import observability
from trends.collector import related_queue
from trends.db import tiers
from trends.google import trends_api
from trends.db.query_store import FAILED_AFTER


def initialize(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS weight(term TEXT PRIMARY KEY,value REAL,low REAL,high REAL,anchor TEXT,measured REAL,status TEXT);
    CREATE TABLE IF NOT EXISTS comparison(id INTEGER PRIMARY KEY,term TEXT,anchor TEXT,window TEXT,provider TEXT,measured REAL,payload TEXT);
    CREATE INDEX IF NOT EXISTS comparison_term_latest ON comparison(term,id DESC);
    CREATE TABLE IF NOT EXISTS weight_retry(term TEXT PRIMARY KEY,ready REAL,attempts INTEGER);
    CREATE TABLE IF NOT EXISTS calibration(term TEXT,amount REAL,unit TEXT,geo TEXT,window TEXT,source TEXT,recorded REAL);''')
    with db:
        if not db.execute("SELECT 1 FROM setting WHERE key='weight_window'").fetchone():
            end = datetime.date.today() - datetime.timedelta(days=1)
            db.execute("INSERT INTO setting VALUES('weight_window',?)",
                       (f'{end - datetime.timedelta(days=365)} {end}',))
    # The reference weight (value 1) is the first root of a new database, set by
    # branch_delete.ensure_reference when the first query is enqueued (issue #70);
    # an existing database keeps its reference.


def comparison_window(db):
    """The comparison window every weight, timeline and related query shares."""
    return db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]


def ratio(frame, term, anchor):
    """(value, low, high) of term against anchor over complete periods; ValueError when unreliable."""
    f = frame.loc[~frame['isPartial'].astype(bool)] if 'isPartial' in frame else frame
    if len(f) < 4:
        raise ValueError('insufficient complete periods')
    a = f[anchor].astype(float)
    b = f[term].astype(float)
    if not all(math.isfinite(v) and 0 <= v <= 100 for v in list(a) + list(b)):
        raise ValueError('invalid values')
    if a.sum() == 0 or b.sum() == 0:
        raise ValueError('below joint resolution')
    low = (b - .5).clip(lower=0).sum() / (a + .5).sum()
    high = (b + .5).sum() / (a - .5).clip(lower=0).sum() if (a - .5).clip(lower=0).sum() > 0 else float('inf')
    if not math.isfinite(high) or low <= 0 or high / low > 2:
        raise ValueError('rounding uncertainty too large')
    return float(b.sum() / a.sum()), float(low), float(high)


def next_jobs(db, limit=1, owner=None):
    """Unmeasured terms the collector may expand (the analyst's open tier, ADR-0013), newest related first."""
    now = time.time()

    # Source edges may also reference old nodes. Use the original parent and
    # creation time to prioritize nodes created while saving the response.
    return db.execute(branch_policy.REACHABLE + """
        , related_new AS (
            SELECT q.term, MIN(e.rank) AS best_rank
            FROM related_edge e JOIN related_response s ON s.id=e.response_id
            JOIN query q ON q.term=e.child AND q.parent=s.parent
            WHERE e.kind IN ('trends_top','trends_rising')
              AND q.added>=s.fetched AND q.added<s.fetched+10
            GROUP BY q.term
        )
        SELECT x.term, COALESCE(r.attempts,0) AS attempts
        FROM query x JOIN reachable USING(term) LEFT JOIN weight w USING(term)
        LEFT JOIN weight_retry r USING(term) LEFT JOIN related_new n USING(term)
        WHERE w.term IS NULL AND COALESCE(r.ready,0)<=? AND""" + claims.free('weight', 'x.term') + """
          AND """ + tiers.gate(db, 'x.term', 'x.depth') + """
        ORDER BY n.term IS NULL,
                 CASE WHEN n.term IS NOT NULL THEN COALESCE(r.attempts,0) END,
                 n.best_rank, x.depth, x.added, x.term
        LIMIT ?
    """, (now, now, owner or claims.DEFAULT_OWNER, limit))


def parent_target(db, term):
    """The parent's measured weight: a first try is compared on the anchor closest to it.

    A child of a related query is usually of its parent's order; comparing a long
    tail with the reference root first mostly gives a zero (issue #70).
    """
    row = db.execute('SELECT w.value FROM query q JOIN weight w ON w.term=q.parent '
                     'WHERE q.term=? AND w.value>0', (term,)).fetchone()
    return row[0] if row else None


def retry_target(db, term):
    """Use the last observed ratio as a hint, even below the save threshold."""
    row = db.execute("""
        SELECT c.anchor, c.payload, w.value
        FROM comparison c JOIN weight w ON w.term=c.anchor
        WHERE c.term=? ORDER BY c.id DESC LIMIT 1
    """, (term,)).fetchone()
    if row is None or not row['payload']:
        return None
    frame = json.loads(row['payload'])
    candidate = frame.get(term, {})
    anchor = frame.get(row['anchor'], {})
    partial = frame.get('isPartial', {})
    dates = [date for date in candidate if date in anchor and not partial.get(date)]
    if not dates:
        return None
    a = sum(anchor[date] for date in dates)
    b = sum(candidate[date] for date in dates)
    if a > 0 and b > 0:
        return row['value'] * b / a
    if a == b == 0:
        return None
    # A zero can hide a value below rounding resolution. Use it for scheduling only.
    floor = len(dates) * .25
    return row['value'] * (b + floor) / (a + floor)


def plan_batch(db, related_first=False, owner=None):
    if related_first:
        rows = []
        for job in related_queue.batch_jobs(db, owner=owner):
            retry = db.execute('SELECT attempts FROM weight_retry WHERE term=?', (job['term'],)).fetchone()
            rows.append(dict(term=job['term'], attempts=retry[0] if retry else 0))
    else:
        rows = list(next_jobs(db, limit=64, owner=owner))
    if not rows:
        return [], None
    anchors = db.execute("""
        SELECT * FROM weight WHERE value>0 AND low>0 AND high/low<=2 ORDER BY value, term
    """).fetchall()
    if not anchors:
        return [], None
    reference = next((a for a in anchors if a['status'] == 'reference'), anchors[len(anchors)//2])
    pool = []
    for row in rows:
        target = retry_target(db, row['term']) if row['attempts'] else parent_target(db, row['term'])
        chosen = (min(anchors, key=lambda a: abs(math.log(a['value']) - math.log(target)))
                  if target is not None else reference)
        pool.append((row, chosen, target))
    first, anchor, target = pool[0]
    if first['term'] == anchor['term']:
        others = [a for a in anchors if a['term'] != first['term']]
        if not others:
            return [], anchor
        anchor = min(others, key=lambda a: abs(math.log(a['value']) - math.log(anchor['value'])))
    pool = [item for item in pool if item[0]['term'] != anchor['term']]
    # Keep the queue's first choice. Fill its batch with the closest compatible candidates.
    rest = sorted(pool[1:], key=lambda item: (
        item[1]['term'] != anchor['term'],
        (item[2] is None) != (target is None),
        abs(math.log(item[2]) - math.log(target)) if item[2] and target else 0,
    ))
    return [first, *(item[0] for item in rest[:3])], anchor


RETRY_BASE = 60
RETRY_CAP = 24 * 3600


def retry_delay(attempts):
    """Pause before the next try of a term that has already failed `attempts` times.

    Doubles with every charged attempt, so a term Google keeps refusing (below joint
    resolution, no related widget) stops taking a turn every minute (issue #27).
    """
    return min(RETRY_BASE * 2 ** min(attempts, 16), RETRY_CAP)


def defer(db, rows, now, increment, delay=0):
    """Postpone rows: by the growing retry_delay when an attempt is charged,
    otherwise by the flat `delay` of a failure that was not the terms' fault."""
    db.executemany(
        'INSERT OR REPLACE INTO weight_retry VALUES(?,?,?)',
        [(row['term'], now + (retry_delay(row['attempts']) if increment else delay),
          row['attempts'] + increment) for row in rows],
    )


def save_batch(db, rows, anchor, window, provider, frame):
    """Commit the history and independent outcomes of one Google response together."""
    measured = time.time()
    saved, retry = [], []
    with write(db):
        for row in rows:
            term = row['term']
            columns = [term, anchor['term']]
            if 'isPartial' in frame:
                columns.append('isPartial')
            db.execute(
                'INSERT INTO comparison(term,anchor,window,provider,measured,payload) VALUES(?,?,?,?,?,?)',
                (term, anchor['term'], window, provider, measured,
                 frame[columns].to_json(date_format='iso')),
            )
            try:
                value, low, high = ratio(frame, term, anchor['term'])
            except ValueError:
                retry.append(row)
                continue
            db.execute('INSERT OR REPLACE INTO weight VALUES(?,?,?,?,?,?,?)',
                       (term, value * anchor['value'], low * anchor['low'], high * anchor['high'],
                        anchor['term'], measured, 'measured'))
            db.execute('DELETE FROM weight_retry WHERE term=?', (term,))
            db.execute("DELETE FROM network_streak WHERE kind='weight' AND term=?", (term,))
            saved.append(term)
        defer(db, retry, measured, 1)
        # The joint timeline also fulfills the old single-term timeline queue.
        for term in frame.columns:
            if term == 'isPartial' or not db.execute('SELECT 1 FROM query WHERE term=?', (term,)).fetchone():
                continue
            exists = db.execute('SELECT 1 FROM batch WHERE term=? AND geo=? AND timeframe=? LIMIT 1',
                                (term, 'US', window)).fetchone()
            if not exists:
                batch = db.execute(
                    'INSERT INTO batch(term,provider,fetched,geo,timeframe,rows) VALUES(?,?,?,?,?,?)',
                    (term, provider, measured, 'US', window, len(frame)),
                ).lastrowid
                db.executemany('INSERT INTO series(batch_id,date,value,partial) VALUES(?,?,?,?)', [
                    (batch, str(date), float(point[term]), int(bool(point.get('isPartial', False))))
                    for date, point in frame.iterrows()
                ])
            db.execute("UPDATE query SET state='done',updated=? WHERE term=?", (measured, term))
    return saved, [row['term'] for row in retry]


def unchanged(db, rows):
    """Check after a weight claim: still unmeasured and its retry untouched since planning."""
    attempts = {row['term']: row['attempts'] for row in rows}

    def check(term):
        if db.execute('SELECT 1 FROM weight WHERE term=?', (term,)).fetchone():
            return False
        retry = db.execute('SELECT ready,attempts FROM weight_retry WHERE term=?', (term,)).fetchone()
        return retry is None and attempts[term] == 0 or (
            retry is not None and retry[0] <= time.time() and retry[1] == attempts[term])
    return check


def step(db, q, related_first=False, session=None, owner=None):
    if q.is_paused(db):
        return 'maintenance'
    owner = owner or getattr(q, 'OWNER', claims.DEFAULT_OWNER)
    try:
        return _step(db, q, related_first, session, owner)
    finally:
        # Results and retry times are committed by now; other workers may take these terms.
        claims.release(db, owner)


def _step(db, q, related_first, session, owner):
    with write(db):
        db.execute('INSERT OR IGNORE INTO related_job(term) SELECT term FROM query')
    rows, anchor = plan_batch(db, related_first, owner)
    if anchor is None:
        rows, anchor = plan_batch(db, not related_first, owner)
    if anchor is None:
        return 'idle'
    window = comparison_window(db)
    terms = [row['term'] for row in rows]
    comparison_terms = [anchor['term'], *terms]
    # A related-first batch picks terms by their related job. Their weight retry
    # keeps its own pause: until it ends they ride along for related queries only.
    unknown = [row for row in rows
               if not db.execute('SELECT 1 FROM weight WHERE term=?', (row['term'],)).fetchone()
               and not db.execute('SELECT 1 FROM weight_retry WHERE term=? AND ready>?',
                                  (row['term'], time.time())).fetchone()]
    jobs = {row['term']: dict(row) for row in
            related_queue.batch_jobs(db, comparison_terms, limit=5, owner=owner)}
    pending = [term for term in comparison_terms if term in jobs]
    if not unknown and not pending:
        return 'idle'
    if not q.gateway_ready(db):
        return 'no_route'
    # Claim before asking Google. A term another worker took or finished since
    # planning leaves this batch; with one worker every claim is granted.
    measured = set(claims.take(db, 'weight', [row['term'] for row in unknown], owner,
                               unchanged(db, unknown)))
    seen = {term: (jobs[term]['state'], jobs[term]['ready'], jobs[term]['attempts']) for term in pending}
    asked = set(claims.take(db, 'related', pending, owner, related_queue.still_needed(db, window, seen)))
    if len(measured) < len(unknown) or len(asked) < len(pending):
        unknown = [row for row in unknown if row['term'] in measured]
        pending = [term for term in pending if term in asked]
        comparison_terms = [anchor['term'], *(term for term in terms
                                              if term in measured or term in asked)]
        if not unknown and not pending:
            return 'idle'
    attributes = {'trends.geo': 'US', 'trends.timeframe': window, 'trends.anchor': anchor['term'],
                  'trends.terms': comparison_terms, 'trends.timeline': bool(unknown),
                  'trends.related.asked': len(pending)}
    started = time.monotonic()
    with observability.tracer.start_as_current_span('compare terms', attributes=attributes) as span:
        phase, status = _ask(db, q, session, comparison_terms, unknown, pending, jobs, anchor, window, span)
        result = observability.outcome(phase)
        span.set_attribute('trends.outcome', result)
        labels = {'trends.query.kind': 'comparison', 'trends.outcome': result}
        observability.QUERY_TIME.record(time.monotonic() - started, labels)
        if status is not None and phase != 'saved':
            # A failed comparison is an error; one that waits (gateway, 502) only names why.
            if phase == 'error':
                observability.fail(span, status)
            else:
                span.set_attribute('error.type', observability.error_type(status))
            labels['error.type'] = observability.error_type(status)
        observability.QUERIES.add(1, labels)
    return phase


def _ask(db, q, session, comparison_terms, unknown, pending, jobs, anchor, window, span):
    """Ask Google for one comparison and save what came: (phase, failure status or None)."""
    timeline_done = False
    related_saved = 0
    route = None
    try:
        # One sticky gateway key: warmup, Explore and every widget share one session.
        http = session or gateway_client.worker_key.session()
        events = trends_api.comparison_events(http, comparison_terms, window, 'US', pending[:],
                                   timeline=bool(unknown))
        for kind, parent, data in events:
            route = http.route
            if route:
                span.set_attribute('trends.provider', route)
            if kind == 'timeline':
                with observability.tracer.start_as_current_span('save timeline') as save:
                    saved, retry = save_batch(db, unknown, anchor, window, route, data)
                    save.set_attributes({'trends.weights.saved': len(saved), 'trends.weights.retry': len(retry)})
                observability.SAVED.add(len(saved), {'trends.record.kind': 'weight'})
                span.set_attribute('trends.weights.saved', len(saved))
                timeline_done = True
            else:
                with observability.tracer.start_as_current_span('save related', attributes={'trends.term': parent}):
                    related_queue.save(db, q, parent, jobs[parent]['depth'], route, data, window)
                observability.SAVED.add(1, {'trends.record.kind': 'related'})
                pending.remove(parent)
                related_saved += 1
                span.set_attribute('trends.related.saved', related_saved)
    except Exception as exc:
        span.record_exception(exc)
        kind, status, _ = q.gateway_failure(db, exc)
        if kind == 'unavailable' and not (timeline_done or related_saved):
            return 'no_route', status
        # Neither an unavailable gateway nor a network failure is the terms' fault:
        # they keep their attempts. The gateway's own pauses stop the queue (ADR-0010).
        increment = int(kind == 'error')
        delay = 60 if kind in ('network', 'unavailable') or isinstance(exc, ValueError) else 10
        failed_parent = pending[0] if pending and (timeline_done or not unknown) else None
        # 502s in a row: the comparison or the parent waits 60 s x 2^n, up to a day (ADR-0010).
        if kind == 'network' and not timeline_done:
            delay = q.network_delay(db, 'weight', [row['term'] for row in unknown])
        parent_delay = (q.network_delay(db, 'related', [failed_parent])
                        if kind == 'network' and failed_parent else delay)
        now = time.time()
        with write(db):
            if not timeline_done:
                defer(db, unknown, now, increment, delay)
            if failed_parent:
                wait = retry_delay(jobs[failed_parent]['attempts']) if increment else parent_delay
                # After FAILED_AFTER charged attempts the job ends as 'failed' (issue #71).
                db.execute("""UPDATE related_job SET ready=?,attempts=attempts+?,
                              state=CASE WHEN attempts+?>=? THEN 'failed' ELSE 'pending' END
                              WHERE term=?""", (now + wait, increment, increment, FAILED_AFTER, failed_parent))
        if timeline_done or related_saved:
            return 'saved', status
        return ('deferred' if kind == 'network' else 'error'), status
    return 'saved', None


def values(db):
    """Every measured weight with its 0-100 score and any sourced absolute estimates."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='weight'").fetchone():
        return {}
    rows = [dict(r) for r in db.execute('SELECT * FROM weight')]
    maximum = max((r['value'] for r in rows), default=1)
    result = {r['term']: {**r, 'score': 100 * r['value'] / maximum, 'absolute_estimates': []} for r in rows}
    for c in db.execute("SELECT * FROM calibration WHERE geo='US' AND window=?", (comparison_window(db),)):
        anchor = result.get(c['term'])
        if anchor:
            for item in result.values():
                item['absolute_estimates'].append(dict(
                    value=c['amount'] * item['value'] / anchor['value'], unit=c['unit'],
                    source=c['source'], anchor=c['term'], kind='estimate'))
    return result


def add_calibration(db, term, amount, unit, geo, window, source):
    if not math.isfinite(amount) or amount <= 0 or not source.strip():
        raise ValueError('Positive amount and source required')
    if geo != 'US' or window != comparison_window(db):
        raise ValueError('Calibration geography/window must match comparisons')
    if unit != 'searches_per_month':
        raise ValueError('Expected searches_per_month')
    if not db.execute('SELECT 1 FROM weight WHERE term=?', (term,)).fetchone():
        raise ValueError('Measure relative weight first')
    with db:
        db.execute('INSERT INTO calibration VALUES(?,?,?,?,?,?,?)',
                   (term, amount, unit, geo, window, source, time.time()))


if __name__ == '__main__':
    import argparse
    from pathlib import Path
    from trends.collector import queue_worker
    parser = argparse.ArgumentParser(description='Store a sourced calibration; never invent absolute demand.')
    parser.add_argument('term')
    parser.add_argument('amount', type=float)
    parser.add_argument('--source', required=True)
    parser.add_argument('--window', required=True)
    args = parser.parse_args()
    db = queue_worker.connect(Path(__file__).parent / 'data/queue/trends.sqlite')
    add_calibration(db, args.term, args.amount, 'searches_per_month', 'US', args.window, args.source)
    db.close()
