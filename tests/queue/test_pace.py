"""The worker's own pace between turns that asked Google (issue #69)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trends.google import gateway_client
from trends.collector import graph_queue
from trends.collector import queue_worker as q
from trends.collector import weights


class PaceTests(unittest.TestCase):
    def test_only_turns_that_asked_google_wait(self):
        with patch.object(q, 'TURN_INTERVAL', 20):
            self.assertEqual(q.pace('saved', 5), 15)
            self.assertEqual(q.pace('deferred', 0), 20)
            self.assertEqual(q.pace('error', 19.5), 0.5)
            self.assertEqual(q.pace('saved', 25), 0)
            for phase in ('no_route', 'idle', 'maintenance', 'crash'):
                self.assertEqual(q.pace(phase, 0), 0)
        with patch.object(q, 'TURN_INTERVAL', 0):
            self.assertEqual(q.pace('saved', 0), 0)


class PacedLoopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        (self.state / 'seeds.txt').write_text('vpn\n', encoding='utf-8')
        for patcher in (patch.object(q, 'STATE', self.state),
                        patch.object(q, 'TURN_INTERVAL', 30),
                        patch.object(gateway_client, 'worker_key', gateway_client.StickyKey()),
                        patch.object(gateway_client, 'CASES', None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(q.use_slot, 0)
        self.addCleanup(self.close_log)

    def close_log(self):
        for handler in list(q._log.handlers):
            q._log.removeHandler(handler)
            handler.close()

    def test_saved_turns_start_turn_interval_apart(self):
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise KeyboardInterrupt

        with patch.object(weights, 'step', lambda *a, **k: 'saved'), \
                patch.object(graph_queue, 'step', lambda *a, **k: 'saved'), \
                patch.object(q.time, 'sleep', sleep), patch('sys.argv', ['queue_worker']):
            try:
                q.main()
            except KeyboardInterrupt:
                pass
        self.assertEqual(len(sleeps), 2)
        for seconds in sleeps:
            self.assertGreater(seconds, 25)
            self.assertLessEqual(seconds, 30)
        self.assertIn('s: pace', (self.state / 'worker.log').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
