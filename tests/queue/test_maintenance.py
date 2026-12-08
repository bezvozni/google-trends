import tempfile
import unittest
from pathlib import Path

from trends.collector import graph_queue, weights
from trends.collector import queue_worker as q


class MaintenanceTests(unittest.TestCase):
    def test_pause_preserves_jobs_and_new_arrivals(self):
        with tempfile.TemporaryDirectory(dir=q.ROOT) as d:
            c = q.connect(Path(d) / 't.sqlite')
            with c:
                q.enqueue(c, ['one'])
            q.set_paused(c, True)
            with c:
                q.enqueue(c, ['two'])
            self.assertEqual(graph_queue.step(c, q, lambda *a: self.fail('network')), 'maintenance')
            self.assertEqual(weights.step(c, q), 'maintenance')
            self.assertEqual(c.execute("select count(*) from query where state='maintenance_pending'").fetchone()[0], 2)
            q.set_paused(c, False)
            self.assertEqual(c.execute("select count(*) from query where state='pending'").fetchone()[0], 2)
            c.close()

    def test_busy_gateway_does_not_spend_attempt_and_pauses_only_this_slot(self):
        from trends.google.gateway_client import GatewayError

        with tempfile.TemporaryDirectory(dir=q.ROOT) as d:
            c = q.connect(Path(d) / 't.sqlite')
            with c:
                q.enqueue(c, ['one'])

            def fail(*a):
                raise GatewayError(503, 'pool_busy')

            self.assertEqual(graph_queue.step(c, q, fail), 'no_route')
            self.assertEqual(
                c.execute('select attempts,state,ready_at from discovery').fetchone()[:], (0, 'pending', 0)
            )
            self.assertEqual([r[0] for r in c.execute('select key from route_pause')], ['gateway:w0'])
            self.assertEqual(q.pause_reason(c), 'gateway pool busy')
            c.close()
