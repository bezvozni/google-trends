"""Comparable weights from joint Trends batches, with explicit rounding bounds."""
import json,time,datetime,math
from hub_client import VPNHubClient,VPNHubMaintenanceTimeout

def initialize(db):
 db.executescript('''CREATE TABLE IF NOT EXISTS weight(term TEXT PRIMARY KEY,value REAL,low REAL,high REAL,anchor TEXT,measured REAL,status TEXT);
 CREATE TABLE IF NOT EXISTS comparison(id INTEGER PRIMARY KEY,term TEXT,anchor TEXT,window TEXT,provider TEXT,measured REAL,payload TEXT);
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

def step(db,q):
 if q.is_paused(db):return 'maintenance'
 import branch_policy
 row=db.execute(branch_policy.REACHABLE+"SELECT x.term,coalesce(r.attempts,0) attempts FROM query x JOIN reachable USING(term) LEFT JOIN weight w USING(term) LEFT JOIN weight_retry r USING(term) WHERE w.term IS NULL AND coalesce(r.ready,0)<=? ORDER BY x.depth,x.added LIMIT 1",(time.time(),)).fetchone()
 if row is None:return 'idle'
 anchors=db.execute("SELECT * FROM weight WHERE high/low<=2 ORDER BY value DESC").fetchall()
 anchor=anchors[row['attempts']%len(anchors)]
 window=db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
 route=None
 try:
  route=q.choose_route(db,VPNHubClient().status()['providers'])
  if route is None:return 'no_route'
  from curl_cffi import requests
  from trends_api import fetch_timeline
  q._query_context.clear();q.report('step','compare',terms=[row['term'],anchor['term']],provider=route['id'],timeframe=window)
  with VPNHubClient().session(provider=route['id'],ttl_seconds=300,wait_seconds=0,maintenance_wait_seconds=0) as lease:
   with requests.Session(impersonate='chrome',trust_env=False,proxies=dict.fromkeys(('http','https'),lease['local_proxy_url'])) as http:
    frame=fetch_timeline(http,[row['term'],anchor['term']],window,'US')
  with db:
   db.execute('INSERT INTO comparison(term,anchor,window,provider,measured,payload) VALUES(?,?,?,?,?,?)',(row['term'],anchor['term'],window,route['id'],time.time(),frame.to_json(date_format='iso')))
  value,low,high=ratio(frame,row['term'],anchor['term'])
  low*=anchor['low'];high*=anchor['high']
  with db:
   db.execute('INSERT OR REPLACE INTO weight VALUES(?,?,?,?,?,?,?)',(row['term'],value*anchor['value'],low,high,anchor['term'],time.time(),'measured'))
   db.execute('DELETE FROM weight_retry WHERE term=?',(row['term'],))
  q.report('step','weight saved',terms=[row['term']],rows=len(frame))
  return 'saved'
 except VPNHubMaintenanceTimeout:return 'maintenance'
 except Exception as exc:
  code=getattr(getattr(exc,'response',None),'status_code',getattr(exc,'code',None))
  with db:db.execute('INSERT OR REPLACE INTO weight_retry VALUES(?,?,?)',(row['term'],time.time()+(60 if isinstance(exc,ValueError) else 10),row['attempts']+1))
  if route and not isinstance(exc,ValueError):q.block_route(db,route,1800 if code==429 else 60)
  q.report('failed',type(exc).__name__,http_status=code,terms=[row['term']])
  return 'error'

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
