"""Related Trends queries, separately sourced from Search autocomplete."""
import json,time
from hub_client import VPNHubClient,VPNHubMaintenanceTimeout
from trends_api import BASE,protected_json
WINDOW='today 12-m'

def initialize(db):
 db.executescript('''CREATE TABLE IF NOT EXISTS related_job(term TEXT PRIMARY KEY,state TEXT DEFAULT 'pending',ready REAL DEFAULT 0,attempts INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS related_response(id INTEGER PRIMARY KEY,parent TEXT,geo TEXT,window TEXT,fetched REAL,provider TEXT,payload TEXT);
 CREATE TABLE IF NOT EXISTS related_edge(response_id INTEGER,parent TEXT,child TEXT,kind TEXT,rank INTEGER,value REAL,formatted TEXT,PRIMARY KEY(response_id,kind,child));''')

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

def fetch(term,provider):
 from curl_cffi import requests
 with VPNHubClient().session(provider=provider,ttl_seconds=300,wait_seconds=0,maintenance_wait_seconds=0) as route:
  with requests.Session(impersonate='chrome',trust_env=False,proxies=dict.fromkeys(('http','https'),route['local_proxy_url'])) as http:
   http.get(BASE+'/trends/',params={'geo':'US'},timeout=45).raise_for_status()
   req={'comparisonItem':[{'keyword':term,'time':WINDOW,'geo':'US'}],'category':0,'property':''}
   data=protected_json(http.get(BASE+'/trends/api/explore',params={'hl':'en-US','tz':0,'req':json.dumps(req)},timeout=45))
   widget=next((w for w in data.get('widgets',[]) if w.get('id','').startswith('RELATED_QUERIES')),None)
   if widget is None:raise ValueError('No related queries widget')
   return protected_json(http.get(BASE+'/trends/api/widgetdata/relatedsearches',params={'hl':'en-US','tz':0,'req':json.dumps(widget['request']),'token':widget['token']},timeout=45))

def save(db,q,term,depth,provider,payload):
 items=parse(payload)
 with db:
  rid=db.execute('INSERT INTO related_response(parent,geo,window,fetched,provider,payload) VALUES(?,?,?,?,?,?)',(term,'US',WINDOW,time.time(),provider,json.dumps(payload))).lastrowid
  for item in items:
   child=' '.join(item['term'].lower().split())
   q.enqueue(db,[child],term,depth+1)
   db.execute('INSERT OR IGNORE INTO related_edge VALUES(?,?,?,?,?,?,?)',(rid,term,child,item['kind'],item['rank'],item['value'],item['formatted']))
  db.execute("UPDATE related_job SET state='done' WHERE term=?",(term,))
 return len(items)

def step(db,q):
 if q.is_paused(db):return 'maintenance'
 import branch_policy
 with db:db.execute('INSERT OR IGNORE INTO related_job(term) SELECT term FROM query')
 row=db.execute(branch_policy.REACHABLE+"SELECT j.*,x.depth FROM related_job j JOIN query x USING(term) JOIN reachable USING(term) LEFT JOIN weight w USING(term) WHERE j.state='pending' AND j.ready<=? AND NOT EXISTS(SELECT 1 FROM branch_policy p WHERE p.term=j.term AND p.blocked=1) ORDER BY coalesce(w.value,-1) DESC,x.added LIMIT 1",(time.time(),)).fetchone()
 if row is None:return 'idle'
 route=None
 try:
  route=q.choose_route(db,VPNHubClient().status()['providers'])
  if route is None:return 'no_route'
  q._query_context.clear();q.report('step','related queries',terms=[row['term']],provider=route['id'])
  payload=fetch(row['term'],route['id'])
  count=save(db,q,row['term'],row['depth'],route['id'],payload)
  q.report('step','related saved',terms=[row['term']],suggestions_found=count)
  return 'saved'
 except VPNHubMaintenanceTimeout:return 'maintenance'
 except Exception as exc:
  code=getattr(getattr(exc,'response',None),'status_code',getattr(exc,'code',None))
  with db:db.execute('UPDATE related_job SET attempts=attempts+1,ready=? WHERE term=?',(time.time()+(0 if code==429 else 300),row['term']))
  if route:q.block_route(db,route,1800 if code==429 else 60)
  q.report('failed',type(exc).__name__,http_status=code,terms=[row['term']])
  return 'error'
