"""Comparable weights from joint Trends batches, with explicit rounding bounds."""
import json,time,datetime,math
import claims
from claims import write

def initialize(db):
 db.executescript('''CREATE TABLE IF NOT EXISTS weight(term TEXT PRIMARY KEY,value REAL,low REAL,high REAL,anchor TEXT,measured REAL,status TEXT);
 CREATE TABLE IF NOT EXISTS comparison(id INTEGER PRIMARY KEY,term TEXT,anchor TEXT,window TEXT,provider TEXT,measured REAL,payload TEXT);
 CREATE INDEX IF NOT EXISTS comparison_term_latest ON comparison(term,id DESC);
 CREATE TABLE IF NOT EXISTS weight_retry(term TEXT PRIMARY KEY,ready REAL,attempts INTEGER);
 CREATE TABLE IF NOT EXISTS calibration(term TEXT,amount REAL,unit TEXT,geo TEXT,window TEXT,source TEXT,recorded REAL);''')
 with db:
  if not db.execute("SELECT 1 FROM setting WHERE key='weight_window'").fetchone():
   end=datetime.date.today()-datetime.timedelta(days=1)
   db.execute("INSERT INTO setting VALUES('weight_window',?)",(f'{end-datetime.timedelta(days=365)} {end}',))
  db.execute("INSERT OR IGNORE INTO weight VALUES('vpn',1,1,1,NULL,?,'reference')",(time.time(),))

def ratio(frame,term,anchor):
 f=frame.loc[~frame['isPartial'].astype(bool)] if 'isPartial' in frame else frame
 if len(f)<4:raise ValueError('insufficient complete periods')
 a=f[anchor].astype(float);b=f[term].astype(float)
 if not all(math.isfinite(v) and 0<=v<=100 for v in list(a)+list(b)):raise ValueError('invalid values')
 if a.sum()==0 or b.sum()==0:raise ValueError('below joint resolution')
 low=(b-.5).clip(lower=0).sum()/(a+.5).sum()
 high=(b+.5).sum()/(a-.5).clip(lower=0).sum() if (a-.5).clip(lower=0).sum()>0 else float('inf')
 if not math.isfinite(high) or low<=0 or high/low>2:raise ValueError('rounding uncertainty too large')
 return float(b.sum()/a.sum()),float(low),float(high)

def next_jobs(db, limit=1, owner=None):
    import branch_policy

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
        ORDER BY n.term IS NULL,
                 CASE WHEN n.term IS NOT NULL THEN COALESCE(r.attempts,0) END,
                 n.best_rank, x.depth, x.added, x.term
        LIMIT ?
    """, (now, now, owner or claims.DEFAULT_OWNER, limit))


def next_job(db):
    return next_jobs(db).fetchone()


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
        import related_queue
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
        target = retry_target(db, row['term']) if row['attempts'] else None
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
    import related_queue

    with write(db):
        db.execute('INSERT OR IGNORE INTO related_job(term) SELECT term FROM query')
    rows, anchor = plan_batch(db, related_first, owner)
    if anchor is None:
        rows, anchor = plan_batch(db, not related_first, owner)
    if anchor is None:
        return 'idle'
    window = db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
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
    timeline_done = False
    related_saved = 0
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
    route = None
    try:
        from gateway_client import worker_key
        from trends_api import comparison_events

        q._query_context.clear()
        q.report('step', 'compare', terms=comparison_terms, transport='gateway', timeframe=window)
        # One sticky gateway key: warmup, Explore and every widget share one session.
        http = session or worker_key.session()
        events = comparison_events(http, comparison_terms, window, 'US', pending[:],
                                   timeline=bool(unknown))
        for kind, parent, data in events:
            route = http.route
            if kind == 'timeline':
                saved, retry = save_batch(db, unknown, anchor, window, route, data)
                timeline_done = True
                if saved:
                    q.report('step', 'weight saved', terms=saved, rows=len(data), provider=route)
                if retry:
                    q.report('failed', 'ValueError', status='below_joint_resolution', terms=retry)
            else:
                q.report('step', 'related queries', terms=[parent], provider=route, timeframe=window)
                count, added = related_queue.save(
                    db, q, parent, jobs[parent]['depth'], route, data, window)
                pending.remove(parent)
                related_saved += 1
                q.report('step', 'related saved' if count else 'related empty', terms=[parent],
                         provider=route, timeframe=window,
                         suggestions_found=count, suggestions_added=added)
    except Exception as exc:
        code = getattr(getattr(exc, 'response', None), 'status_code', None)
        kind, status, _ = q.gateway_failure(db, exc)
        if kind == 'unavailable' and not (timeline_done or related_saved):
            q.report('event', 'state_snapshot', active=False, terms=comparison_terms,
                     waiting_reason='gateway unavailable', gateway_error=getattr(exc, 'code', None))
            return 'no_route'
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
                db.execute("""UPDATE related_job SET state='pending',ready=?,attempts=attempts+?
                              WHERE term=?""", (now + wait, increment, failed_parent))
        q.report('failed', type(exc).__name__, http_status=code, status=status,
                 gateway_error=getattr(exc, 'code', None) if isinstance(getattr(exc, 'code', None), str) else None,
                 terms=[failed_parent] if failed_parent else comparison_terms)
        if timeline_done or related_saved:
            return 'saved'
        return 'deferred' if kind == 'network' else 'error'
    return 'saved'


def values(db):
 if not db.execute("SELECT 1 FROM sqlite_master WHERE name='weight'").fetchone():return {}
 rows=[dict(r) for r in db.execute('SELECT * FROM weight')];maximum=max((r['value'] for r in rows),default=1)
 result={r['term']:{**r,'score':100*r['value']/maximum,'absolute_estimates':[]} for r in rows}
 window=db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
 for c in db.execute("SELECT * FROM calibration WHERE geo='US' AND window=?",(window,)):
  anchor=result.get(c['term'])
  if anchor:
   for item in result.values():
    item['absolute_estimates'].append(dict(value=c['amount']*item['value']/anchor['value'],unit=c['unit'],source=c['source'],anchor=c['term'],kind='estimate'))
 return result

def add_calibration(db,term,amount,unit,geo,window,source):
 if not math.isfinite(amount) or amount<=0 or not source.strip():raise ValueError('Positive amount and source required')
 if geo!='US' or window!=db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]:raise ValueError('Calibration geography/window must match comparisons')
 if unit!='searches_per_month':raise ValueError('Expected searches_per_month')
 if not db.execute('SELECT 1 FROM weight WHERE term=?',(term,)).fetchone():raise ValueError('Measure relative weight first')
 with db:db.execute('INSERT INTO calibration VALUES(?,?,?,?,?,?,?)',(term,amount,unit,geo,window,source,time.time()))

if __name__=='__main__':
 import argparse
 from pathlib import Path
 import queue_worker
 p=argparse.ArgumentParser(description='Store a sourced calibration; never invent absolute demand.')
 p.add_argument('term');p.add_argument('amount',type=float);p.add_argument('--source',required=True);p.add_argument('--window',required=True)
 a=p.parse_args();db=queue_worker.connect(Path(__file__).parent/'data/queue/trends.sqlite')
 add_calibration(db,a.term,a.amount,'searches_per_month','US',a.window,a.source);db.close()
