"""Related Trends queries, separately sourced from Search autocomplete."""
from google_response import error_state, is_network_failure
import earnings_path  # Make the public workspace package available to standalone runs.
import json,time
from session_provider import VPNHubClient,VPNHubMaintenanceTimeout
from trends_api import fetch_related_queries
import serp_store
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

def fetch(term,provider,timeframe=WINDOW):
 from curl_cffi import requests
 with VPNHubClient().session(provider=provider,ttl_seconds=300,wait_seconds=0,maintenance_wait_seconds=0) as route:
  with requests.Session(impersonate='chrome',trust_env=False,proxies=dict.fromkeys(('http','https'),route['local_proxy_url'])) as http:
   return fetch_related_queries(http, term, timeframe, 'US')


def save(db,q,term,depth,provider,payload,timeframe=WINDOW):
 items=parse(payload)
 added = []
 with db:
  rid=db.execute('INSERT INTO related_response(parent,geo,window,fetched,provider,payload) VALUES(?,?,?,?,?,?)',(term,'US',timeframe,time.time(),provider,json.dumps(payload))).lastrowid
  for item in items:
   child=' '.join(item['term'].lower().split())
   added.extend(q.enqueue(db,[child],term,depth+1))
   db.execute('INSERT OR IGNORE INTO related_edge VALUES(?,?,?,?,?,?,?)',(rid,term,child,item['kind'],item['rank'],item['value'],item['formatted']))
  db.execute("UPDATE related_job SET state='done' WHERE term=?",(term,))
 return len(items), added


def batch_jobs(db, terms=None, limit=64):
    import branch_policy

    now = time.time()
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
        ORDER BY {serp_store.fiverr_priority('j.term')} DESC,
                 w.value DESC, x.depth, j.attempts, x.added, j.term
        LIMIT ?
    """, (now, terms is None, json.dumps(terms or []), window,
          now - serp_store.FRESH_SECONDS, limit))


def next_job(db):
    import branch_policy

    now = time.time()
    # A recent Fiverr match takes precedence over Trends weight.
    return db.execute(branch_policy.REACHABLE + f"""
        SELECT j.*, x.depth FROM related_job j JOIN query x USING(term)
        JOIN reachable USING(term) LEFT JOIN weight w USING(term)
        WHERE j.state='pending' AND j.ready<=? AND NOT EXISTS (
            SELECT 1 FROM branch_policy p WHERE p.term=j.term AND p.blocked=1
        )
        ORDER BY {serp_store.fiverr_priority('j.term')} DESC,
                 w.value DESC, x.depth, j.attempts, x.added, j.term
        LIMIT 1
        """, (now, now - serp_store.FRESH_SECONDS)).fetchone()


def step(db,q):
 if q.is_paused(db):return 'maintenance'
 with db:db.execute('INSERT OR IGNORE INTO related_job(term) SELECT term FROM query')
 row=next_job(db)
 if row is None:return 'idle'
 route=None
 try:
  route=q.choose_route(db,VPNHubClient().status()['providers'])
  if route is None:return 'no_route'
  q._query_context.clear();q.report('step','related queries',terms=[row['term']],provider=route['id'])
  timeframe=db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
  payload=fetch(row['term'],route['id'],timeframe)
  count, added=save(db,q,row['term'],row['depth'],route['id'],payload,timeframe)
  q.route_ok(db,route)
  q.report('step','related saved' if count else 'related empty',terms=[row['term']],
           suggestions_found=count,suggestions_added=added)
  return 'saved'
 except VPNHubMaintenanceTimeout:return 'maintenance'
 except Exception as exc:
  hub_delay = q.retry_hub_capacity(db, route, exc)
  if hub_delay is not None:
   with db:
    db.execute('UPDATE related_job SET ready=? WHERE term=?', (time.time() + hub_delay, row['term']))
   q.report('failed', type(exc).__name__, http_status=429, status='hub_capacity', terms=[row['term']])
   return 'error'
  code=getattr(getattr(exc,'response',None),'status_code',getattr(exc,'code',None))
  with db:db.execute('UPDATE related_job SET attempts=attempts+CASE WHEN ? THEN 0 ELSE 1 END,ready=? WHERE term=?',(error_state(exc)=='captcha_required' or is_network_failure(exc),time.time()+(0 if code==429 else 300),row['term']))
  if route:q.block_route(db,route,1800 if code==429 else 60,strike=code==429 or error_state(exc)=='captcha_required')
  status=error_state(exc)
  q.report('failed',type(exc).__name__,http_status=code,status=status,terms=[row['term']])
  return 'error'
