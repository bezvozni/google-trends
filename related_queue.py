"""Related Trends queries, separately sourced from Search autocomplete."""
import json,time
from trends_api import fetch_related_queries
import serp_store
import claims
from claims import write
WINDOW='today 12-m'

def initialize(db):
 db.executescript('''CREATE TABLE IF NOT EXISTS related_job(term TEXT PRIMARY KEY,state TEXT DEFAULT 'pending',ready REAL DEFAULT 0,attempts INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS related_response(id INTEGER PRIMARY KEY,parent TEXT,geo TEXT,window TEXT,fetched REAL,provider TEXT,payload TEXT);
 CREATE TABLE IF NOT EXISTS related_edge(response_id INTEGER,parent TEXT,child TEXT,kind TEXT,rank INTEGER,value REAL,formatted TEXT,PRIMARY KEY(response_id,kind,child));
 -- batch_jobs/next_job test NOT EXISTS per related_job row; without this every row scanned the whole table.
 CREATE INDEX IF NOT EXISTS related_response_parent ON related_response(parent,geo,window);''')
 serp_store.initialize(db)

def parse(payload):
 lists=payload.get('default',{}).get('rankedList')
 if not isinstance(lists,list) or len(lists)!=2:raise ValueError('Unexpected related queries response')
 out=[]
 for kind,group in zip(('trends_top','trends_rising'),lists):
  items=group.get('rankedKeyword',[])
  if not isinstance(items,list):raise ValueError('Invalid rankedKeyword')
  for rank,item in enumerate(items,1):
   term=item.get('query');value=item.get('value')
   if not isinstance(term,str) or not term.strip():raise ValueError('Missing related query')
   if value is not None and (isinstance(value,bool) or not isinstance(value,(int,float))):raise ValueError('Invalid related score')
   out.append(dict(term=term,kind=kind,rank=rank,value=value,formatted=item.get('formattedValue')))
 return out

def fetch(term,timeframe=WINDOW,session=None):
 """Warmup, explore and relatedsearches on one sticky gateway key; returns (payload, route)."""
 from gateway_client import worker_key
 http=session or worker_key.session()
 return fetch_related_queries(http, term, timeframe, 'US'),http.route


def save(db,q,term,depth,provider,payload,timeframe=WINDOW):
 items=parse(payload)
 added = []
 with write(db):
  rid=db.execute('INSERT INTO related_response(parent,geo,window,fetched,provider,payload) VALUES(?,?,?,?,?,?)',(term,'US',timeframe,time.time(),provider,json.dumps(payload))).lastrowid
  for item in items:
   child=' '.join(item['term'].lower().split())
   added.extend(q.enqueue(db,[child],term,depth+1))
   db.execute('INSERT OR IGNORE INTO related_edge VALUES(?,?,?,?,?,?,?)',(rid,term,child,item['kind'],item['rank'],item['value'],item['formatted']))
  db.execute("UPDATE related_job SET state='done' WHERE term=?",(term,))
  q.clear_network(db,'related',[term])
 return len(items), added


def batch_jobs(db, terms=None, limit=64, owner=None):
    import branch_policy
    import tiers

    now = time.time()
    owner = owner or claims.DEFAULT_OWNER
    window = db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
    return db.execute(branch_policy.REACHABLE + f"""
        SELECT j.*, x.depth FROM related_job j JOIN query x USING(term)
        JOIN reachable USING(term) LEFT JOIN weight w USING(term)
        WHERE j.ready<=?
          AND (? OR j.term IN (SELECT value FROM json_each(?)))
          AND NOT EXISTS (
              SELECT 1 FROM related_response s
              WHERE s.parent=j.term AND s.geo='US' AND s.window=?
          )
          AND NOT EXISTS (SELECT 1 FROM branch_policy p WHERE p.term=j.term AND p.blocked=1)
          AND {claims.free('related', 'j.term')}
          AND {tiers.gate(db, 'j.term', 'x.depth')}
        ORDER BY {serp_store.fiverr_priority('j.term')} DESC,
                 w.value DESC, x.depth, j.attempts, x.added, j.term
        LIMIT ?
    """, (now, terms is None, json.dumps(terms or []), window, now, owner,
          now - serp_store.FRESH_SECONDS, limit))


def still_needed(db, window, seen=None):
    """Check after a claim: no saved response yet and the job unchanged since it was planned.

    seen maps term -> (state, ready, attempts) as read when planning; a job another
    worker finished or failed in between is not asked again at once.
    """
    def check(term):
        if db.execute("SELECT 1 FROM related_response WHERE parent=? AND geo='US' AND window=?",
                      (term, window)).fetchone():
            return False
        if seen is None:
            return True
        row = db.execute('SELECT state,ready,attempts FROM related_job WHERE term=?', (term,)).fetchone()
        return row is not None and tuple(row) == seen[term]
    return check


def next_job(db, owner=None):
    import branch_policy
    import tiers

    now = time.time()
    owner = owner or claims.DEFAULT_OWNER
    # A recent Fiverr match takes precedence over Trends weight.
    return db.execute(branch_policy.REACHABLE + f"""
        SELECT j.*, x.depth FROM related_job j JOIN query x USING(term)
        JOIN reachable USING(term) LEFT JOIN weight w USING(term)
        WHERE j.state='pending' AND j.ready<=? AND NOT EXISTS (
            SELECT 1 FROM branch_policy p WHERE p.term=j.term AND p.blocked=1
        ) AND {claims.free('related', 'j.term')}
          AND {tiers.gate(db, 'j.term', 'x.depth')}
        ORDER BY {serp_store.fiverr_priority('j.term')} DESC,
                 w.value DESC, x.depth, j.attempts, x.added, j.term
        LIMIT 1
        """, (now, now, owner, now - serp_store.FRESH_SECONDS)).fetchone()


def step(db,q,fetcher=fetch,owner=None):
 if q.is_paused(db):return 'maintenance'
 owner=owner or getattr(q,'OWNER',claims.DEFAULT_OWNER)
 with write(db):db.execute('INSERT OR IGNORE INTO related_job(term) SELECT term FROM query')
 row=next_job(db,owner)
 if row is None:return 'idle'
 if not q.gateway_ready(db):return 'no_route'
 window=db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
 seen={row['term']:(row['state'],row['ready'],row['attempts'])}
 if not claims.take(db,'related',[row['term']],owner,still_needed(db,window,seen)):return 'idle'
 try:return _run(db,q,fetcher,row)
 finally:claims.release(db,owner,'related',[row['term']])


def _run(db,q,fetcher,row):
 try:
  q._query_context.clear();q.report('step','related queries',terms=[row['term']],transport='gateway')
  timeframe=db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
  payload,route=fetcher(row['term'],timeframe)
  count, added=save(db,q,row['term'],row['depth'],route,payload,timeframe)
  q.report('step','related saved' if count else 'related empty',terms=[row['term']],provider=route,
           suggestions_found=count,suggestions_added=added)
  return 'saved'
 except Exception as exc:
  code=getattr(getattr(exc,'response',None),'status_code',None)
  kind,status,_=q.gateway_failure(db,exc)
  if kind=='unavailable':
   q.report('event','state_snapshot',active=False,terms=[row['term']],waiting_reason='gateway unavailable',gateway_error=getattr(exc,'code',None))
   return 'no_route'
  # A transient failure keeps the job's attempts; it waits 60 s x 2^n (ADR-0010).
  wait=q.network_delay(db,'related',[row['term']]) if kind=='network' else 300
  with write(db):db.execute('UPDATE related_job SET attempts=attempts+CASE WHEN ? THEN 0 ELSE 1 END,ready=? WHERE term=?',(kind=='network',time.time()+wait,row['term']))
  q.report('failed',type(exc).__name__,http_status=code,status=status,terms=[row['term']])
  return 'deferred' if kind=='network' else 'error'
