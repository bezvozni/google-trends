import unittest,tempfile
from pathlib import Path
import queue_worker as q
class MaintenanceTests(unittest.TestCase):
 def test_pause_preserves_jobs_and_new_arrivals(self):
  with tempfile.TemporaryDirectory(dir=q.ROOT) as d:
   c=q.connect(Path(d)/'t.sqlite')
   with c:q.enqueue(c,['one'])
   q.set_paused(c,True)
   with c:q.enqueue(c,['two'])
   self.assertEqual(q.step(c,lambda *a:self.fail('network')), 'maintenance')
   self.assertEqual(c.execute("select count(*) from query where state='maintenance_pending'").fetchone()[0],2)
   q.set_paused(c,False)
   self.assertEqual(c.execute("select count(*) from query where state='pending'").fetchone()[0],2)
   c.close()
 def test_maintenance_does_not_spend_attempt_or_block_route(self):
  with tempfile.TemporaryDirectory(dir=q.ROOT) as d:
   c=q.connect(Path(d)/'t.sqlite')
   with c:q.enqueue(c,['one'])
   def fail(*a):raise q.VPNHubMaintenanceTimeout('test')
   self.assertEqual(q.step(c,fail),'maintenance')
   self.assertEqual(c.execute('select attempts from query').fetchone()[0],0)
   self.assertEqual(c.execute('select count(*) from route_pause').fetchone()[0],0)
   c.close()
