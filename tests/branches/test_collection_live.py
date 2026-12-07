"""Issue #25: live collection view for the branch panel (/api/collection/live)."""
import http.client
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import branch_ui
import collection_live as live
import queue_worker as queue

T0 = 1_800_000_000.0  # fixed clock


def line(t, message, pid=7):
    ms = int(round((t % 1) * 1000))
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(int(t)))},{ms:03d} {pid} {message}"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.path = Path(self.tmp.name)/'trends.sqlite'
        self.log = Path(self.tmp.name)/'worker.log'
        self.db = queue.connect(self.path)
        db = self.db
        with db:
            queue.enqueue(db, ['root', 'cmp a', 'cmp b', 'sugg', 'retry', 'slow'])
            db.execute('UPDATE query SET added=?,updated=?', (T0 - 86400, T0 - 86400))
            db.execute("UPDATE query SET state='done'", ())
            db.execute("UPDATE query SET state='pending' WHERE term IN ('retry','slow')")
            # Turn 1, (T0, T0+30]: comparison of two terms, related for one, four new nodes.
            for i, term in enumerate(['cmp a', 'cmp b']):
                db.execute('INSERT INTO batch(term,fetched,rows) VALUES(?,?,?)', (term, T0 + 10, 54))
                db.execute('INSERT INTO comparison(term,anchor,measured) VALUES(?,?,?)', (term, 'root', T0 + 10))
            db.execute("UPDATE query SET updated=? WHERE term IN ('cmp a','cmp b')", (T0 + 10,))
            db.execute("INSERT INTO related_response(parent,fetched) VALUES('cmp a',?)", (T0 + 20,))
            for n in range(4):
                db.execute('INSERT INTO query(term,parent,depth,added,updated) VALUES(?,?,1,?,?)',
                           ('rel %d' % n, 'cmp a', T0 + 21, T0 + 21))
            # Turn 2, (T0+30, T0+40]: suggestions for 'sugg', three new nodes.
            for n in range(3):
                db.execute('INSERT INTO query(term,parent,depth,added,updated) VALUES(?,?,1,?,?)',
                           ('sug %d' % n, 'sugg', T0 + 35, T0 + 35))
            # Turn 4, error: 'retry' goes back to pending.
            db.execute("UPDATE query SET updated=? WHERE term='retry'", (T0 + 62,))
            db.execute("INSERT OR REPLACE INTO setting VALUES('branch_policy_runtime',?)",
                       (json.dumps(dict(version=1, pid=7, seen=T0 + 90.5)),))
        self.lines = [
            line(T0 - 5, 'queue started'),
            line(T0 + 30.2, 'turn 1 saved 30.0s'),
            line(T0 + 40.1, 'turn 2 saved 9.8s'),
            line(T0 + 41.0, 'gateway paused 60s: gateway unavailable'),
            line(T0 + 41.0, 'turn 3 no_route 0.8s'),
            line(T0 + 41.5, 'wait 10s: gateway unavailable'),
            line(T0 + 63.0, 'turn 4 error 11.0s'),
            line(T0 + 70.0, 'turn 5 no_route 0.1s'),
            line(T0 + 70.2, 'wait 10s: rate limited'),
            line(T0 + 80.4, 'turn 6 idle 0.1s'),
            line(T0 + 80.5, 'wait 10s: queue idle'),
        ]
        self.write_log()

    def write_log(self, extra=()):
        self.log.write_text('\n'.join(self.lines + list(extra)) + '\n', encoding='utf-8')

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def snapshot(self, now=T0 + 95, alive=lambda pid: True, **kw):
        return live.live(self.db, self.log, now=now, alive=alive, **kw)


class FeedTests(Fixture):
    def test_turns_newest_first_with_query_and_outcome(self):
        feed = self.snapshot()['feed']
        self.assertEqual([f['turn'] for f in feed], [6, 5, 4, 3, 2, 1])
        f = {x['turn']: x for x in feed}
        self.assertEqual((f[1]['kind'], f[1]['query']), ('сравнение', 'cmp a, cmp b'))
        self.assertEqual((f[1]['series'], f[1]['points'], f[1]['related'], f[1]['new_nodes']), (2, 108, 1, 4))
        self.assertEqual(f[1]['text'], 'рядов 2 · точек 108 · связанных 1 · новых узлов 4')
        self.assertEqual((f[2]['kind'], f[2]['query'], f[2]['text']), ('подсказки', 'sugg', 'новых узлов 3'))
        self.assertEqual((f[3]['outcome'], f[3]['text'], f[3]['wait']), ('gateway_pause', 'ожидание шлюза: шлюз недоступен', 10))
        self.assertEqual((f[4]['outcome'], f[4]['query']), ('error', 'retry'))
        self.assertEqual((f[5]['outcome'], f[5]['text']), ('gateway_pause', 'ожидание шлюза: Google ограничил частоту, шлюз ждёт'))
        self.assertEqual((f[6]['outcome'], f[6]['text']), ('idle', 'нет готовой работы'))
        self.assertAlmostEqual(f[1]['duration'], 30.0)
        self.assertAlmostEqual(f[1]['end'], T0 + 30.2, places=2)

    def test_rows_on_a_turn_boundary_belong_to_one_turn(self):
        with self.db:  # saved just before turn 1 ended, within the slack of turn 2's start
            self.db.execute("INSERT INTO related_response(parent,fetched) VALUES('cmp b',?)", (T0 + 30.1,))
        f = {x['turn']: x for x in self.snapshot()['feed']}
        self.assertEqual((f[1]['related'], f[2]['related']), (2, 0))

    def test_feed_is_limited(self):
        feed = self.snapshot(feed_size=3)['feed']
        self.assertEqual([x['turn'] for x in feed], [6, 5, 4])

    def test_rotated_log_completes_a_short_log(self):
        self.log.with_name('worker.log.1').write_text('\n'.join(self.lines[:5]) + '\n', encoding='utf-8')
        self.log.write_text('\n'.join(self.lines[5:]) + '\n', encoding='utf-8')
        self.assertEqual([x['turn'] for x in self.snapshot()['feed']], [6, 5, 4, 3, 2, 1])

    def test_missing_log_gives_empty_feed(self):
        self.log.unlink()
        value = self.snapshot()
        self.assertEqual(value['feed'], [])
        self.assertEqual(value['now']['state'], 'turn')


class NowTests(Fixture):
    def test_turn_in_progress_with_running_query(self):
        with self.db:
            self.db.execute("UPDATE query SET state='running',updated=? WHERE term='slow'", (T0 + 91,))
        n = self.snapshot()['now']
        self.assertEqual((n['state'], n['turn'], n['since'], n['query'], n['phase']),
                         ('turn', 7, T0 + 90.5, 'slow', 'ряд Trends'))

    def test_turn_in_progress_reports_what_it_saved(self):
        with self.db:
            self.db.execute("INSERT INTO batch(term,fetched,rows) VALUES('cmp c',?,54)", (T0 + 92,))
        n = self.snapshot()['now']
        self.assertEqual((n['state'], n['query'], n['saved']['series']), ('turn', 'cmp c', 1))
        self.assertIn('загружаются связанные', n['phase'])

    def test_waiting_gives_next_turn_time(self):
        with self.db:
            self.db.execute("UPDATE setting SET value=? WHERE key='branch_policy_runtime'",
                            (json.dumps(dict(version=1, pid=7, seen=T0 + 80.0)),))
        n = self.snapshot(now=T0 + 84)['now']
        self.assertEqual(n['state'], 'waiting')
        self.assertAlmostEqual(n['next_at'], T0 + 90.5, places=2)
        self.assertEqual(n['phase'], 'ожидание 10 с: нет готовой работы')

    def test_mid_turn_gateway_pause_line_does_not_end_the_turn(self):
        self.write_log([line(T0 + 92, 'gateway paused 300s: rate limited')])
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO route_pause VALUES('gateway',?)", (T0 + 392,))
            self.db.execute("INSERT OR REPLACE INTO setting VALUES('gateway_pause_reason','rate limited')")
        n = self.snapshot()['now']
        self.assertEqual(n['state'], 'turn')
        self.assertEqual(n['pause'], dict(until=T0 + 392, reason='Google ограничил частоту, шлюз ждёт', code='rate limited'))

    def test_stopped_and_silent_worker(self):
        self.assertEqual(self.snapshot(alive=lambda pid: False)['now']['state'], 'stopped')
        self.assertEqual(self.snapshot(now=T0 + 90.5 + 22 * 60, alive=lambda pid: None)['now']['state'], 'silent')


class ProgressTests(Fixture):
    def test_processed_rate_and_time_left(self):
        p = self.snapshot()['progress']
        # 6 seeds, 4 + 3 new nodes; done: root, cmp a, cmp b, sugg.
        self.assertEqual((p['total'], p['processed'], p['left']), (13, 4, 9))
        self.assertEqual((p['rate_hour'], p['new_hour']), (2, 7))   # cmp a, cmp b finished this hour
        self.assertEqual(p['eta_seconds'], round(9 / 2 * 3600))
        self.assertIs(p['growing'], True)

    def test_no_rate_gives_no_estimate(self):
        p = self.snapshot(now=T0 + 3 * 3600)['progress']
        self.assertEqual((p['rate_hour'], p['eta_seconds']), (0, None))


class SafetyTests(Fixture):
    def test_read_only(self):
        before = (self.db.total_changes, self.db.execute('PRAGMA data_version').fetchone()[0])
        self.snapshot()
        self.assertEqual(before, (self.db.total_changes, self.db.execute('PRAGMA data_version').fetchone()[0]))

    def test_fast_on_a_larger_queue(self):
        with self.db:
            self.db.executemany('INSERT INTO query(term,parent,depth,state,added,updated) VALUES(?,?,2,?,?,?)',
                                [('bulk %d' % i, 'root', 'done' if i % 5 else 'pending', T0 - 5000, T0 - 5000)
                                 for i in range(100_000)])
        started = time.perf_counter()
        self.snapshot()
        self.assertLess(time.perf_counter() - started, 0.5)


class LiveScriptTests(unittest.TestCase):
    def test_live_script_renders(self):
        result = subprocess.run(['node', '--test', str(Path(__file__).with_name('test_live_js.cjs'))],
                                cwd=queue.ROOT, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('pass 3', result.stdout)


class APITests(Fixture):
    def test_endpoint_and_assets(self):
        server = branch_ui.Server(('127.0.0.1', 0), self.path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def get(path):
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                try:
                    conn.request('GET', path)
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()
            mtime = self.path.stat().st_mtime_ns
            status, body = get('/api/collection/live')
            self.assertEqual(status, 200)
            value = json.loads(body)
            self.assertEqual([f['turn'] for f in value['feed']], [6, 5, 4, 3, 2, 1])
            self.assertIn(value['now']['state'], ('turn', 'waiting', 'between', 'stopped', 'silent', 'unknown'))
            self.assertEqual(value['source'], str(self.path.parent/'worker.log'))
            self.assertEqual(self.path.stat().st_mtime_ns, mtime)
            page = get('/')[1]
            for marker in ('collection-now', 'collection-feed', 'collection-progress', '/branch_live.js'):
                self.assertIn(marker.encode(), page)
            self.assertEqual(get('/branch_live.js')[0], 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
