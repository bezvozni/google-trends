"""Issue #16: read-only collection health for the branch panel (/api/collection)."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import branch_ui
import collection_health as health
import queue_worker as queue

NOW = 1_800_001_800.0  # fixed clock, half past an hour


def stamp(t):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t)) + ',123'


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.path = Path(self.tmp.name)/'trends.sqlite'
        self.log = Path(self.tmp.name)/'worker.log'
        self.db = queue.connect(self.path)
        db = self.db
        with db:
            queue.enqueue(db, ['root', 'a', 'b', 'c', 'old'])
            db.execute('UPDATE query SET added=?', (NOW - 3 * 86400,))
            db.execute("UPDATE query SET added=? WHERE term IN ('a','b')", (NOW - 600,))      # this hour
            db.execute("UPDATE query SET added=? WHERE term='c'", (NOW - 5 * 3600,))          # today
            db.execute("UPDATE query SET state='done' WHERE term IN ('root','old')")
            db.execute("UPDATE query SET state='running',updated=? WHERE term='c'", (NOW - 20 * 60,))
            for i, (fetched, values) in enumerate([
                    (NOW - 300, [10, 100]),          # this hour, fine
                    (NOW - 2 * 3600, [0, 101]),      # today, one value out of range
                    (NOW - 3 * 3600, []),            # today, no points
                    (NOW - 2 * 86400, [50])], 1):    # older than a day
                db.execute('INSERT INTO batch(id,term,fetched,rows) VALUES(?,?,?,?)', (i, 'root', fetched, len(values)))
                db.executemany('INSERT INTO series VALUES(?,?,?,0)', [(i, 'd%d' % j, v) for j, v in enumerate(values)])
            db.execute("INSERT OR REPLACE INTO setting VALUES('branch_policy_runtime',?)",
                       (json.dumps(dict(version=1, pid=os.getpid(), seen=NOW - 60)),))
        lines = [f'{stamp(NOW - 7200)} 1 turn 1 error 3.0s',            # older than an hour
                 f'{stamp(NOW - 1800)} 1 turn 2 saved 100.0s',
                 f'{stamp(NOW - 1700)} 1 turn 3 error 3.0s',
                 f'{stamp(NOW - 1600)} 1 wait 10s: rate limited',
                 f'{stamp(NOW - 1500)} 1 turn 4 no_route 0.1s',
                 f'{stamp(NOW - 1400)} 1 turn 5 saved 90.0s',
                 f'{stamp(NOW - 1300)} 1 turn 6 crash 1.0s']
        self.log.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def snapshot(self, alive=lambda pid: True, now=NOW):
        return health.health(self.db, self.log, now=now, alive=alive)


class HealthTests(Fixture):
    def test_counts_queue_checks_and_hourly_chart(self):
        h = self.snapshot()
        self.assertEqual((h['series']['hour'], h['series']['day'], h['series']['last']), (1, 3, NOW - 300))
        self.assertEqual((h['nodes']['hour'], h['nodes']['day']), (2, 3))
        self.assertEqual((h['queue']['pending'], h['queue']['running']), (2, 1))
        self.assertEqual(h['checks'], dict(series_without_points=1, values_out_of_range=1, stuck_running=1))
        self.assertEqual(len(h['hourly']['series']), 24)
        self.assertEqual(sum(h['hourly']['series']), 3)
        self.assertEqual(sum(h['hourly']['nodes']), 3)
        self.assertEqual(h['hourly']['series'][-1], 1)  # the current hour is the last bucket
        self.assertLessEqual(h['hourly']['start'], NOW - 23 * 3600)
        self.assertEqual(h['verdict']['level'], 'green')
        self.assertEqual(h['verdict']['text'], 'Сбор идёт')

    def test_failed_share_from_worker_log(self):
        a = self.snapshot()['attempts']
        self.assertEqual((a['hour'], a['failed'], a['no_route']), (4, 2, 1))
        self.assertEqual(a['share'], 0.5)

    def test_rotated_log_is_read_when_current_is_short(self):
        rotated = self.log.read_text(encoding='utf-8')
        self.log.with_name('worker.log.1').write_text(rotated, encoding='utf-8')
        self.log.write_text(f'{stamp(NOW - 100)} 1 turn 7 saved 9.0s\n', encoding='utf-8')
        a = self.snapshot()['attempts']
        self.assertEqual((a['hour'], a['failed']), (5, 2))

    def test_missing_log_gives_no_share(self):
        self.log.unlink()
        a = self.snapshot()['attempts']
        self.assertEqual((a['hour'], a['share']), (0, None))

    def test_gateway_pause_is_yellow_with_time_and_reason(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO route_pause VALUES('gateway',?)", (NOW + 240,))
            self.db.execute("INSERT OR REPLACE INTO setting VALUES('gateway_pause_reason','rate limited')")
        v = self.snapshot()['verdict']
        self.assertEqual(v['level'], 'yellow')
        self.assertEqual(v['text'], 'Пауза шлюза до %s (Google ограничил частоту, шлюз ждёт)'
                         % time.strftime('%H:%M', time.localtime(NOW + 240)))
        # An expired pause is ignored.
        self.assertEqual(self.snapshot(now=NOW + 300)['pause']['active'], False)

    def test_empty_queue_is_yellow(self):
        with self.db:
            self.db.execute("UPDATE query SET state='done'")
            self.db.execute("UPDATE discovery SET state='done'")
            self.db.execute("UPDATE related_job SET state='done'")
        self.assertEqual(self.snapshot()['verdict']['code'], 'queue_empty')

    def test_no_new_series_is_red_with_minutes(self):
        # Keep the heartbeat fresh so only the series rule applies.
        with self.db:
            self.db.execute("UPDATE setting SET value=? WHERE key='branch_policy_runtime'",
                            (json.dumps(dict(version=1, pid=os.getpid(), seen=NOW + 40 * 60)),))
        v = self.snapshot(now=NOW + 40 * 60)['verdict']
        self.assertEqual((v['level'], v['code']), ('red', 'no_series'))
        self.assertEqual(v['text'], 'Нет новых рядов 45 мин')

    def test_stopped_or_silent_worker_is_red(self):
        v = self.snapshot(alive=lambda pid: False)['verdict']
        self.assertEqual((v['level'], v['code']), ('red', 'worker_stopped'))
        v = self.snapshot(alive=lambda pid: None, now=NOW + health.WORKER_SILENT + 60)['verdict']
        self.assertEqual((v['level'], v['code']), ('red', 'worker_silent'))
        with self.db:
            self.db.execute("DELETE FROM setting WHERE key='branch_policy_runtime'")
        self.assertEqual(self.snapshot()['verdict']['code'], 'worker_silent')

    def test_silence_threshold_outlasts_worker_watchdog(self):
        self.assertGreater(health.WORKER_SILENT, queue.STALL_SECONDS)

    def test_read_only(self):
        before = (self.db.total_changes, self.db.execute('PRAGMA data_version').fetchone()[0])
        self.snapshot()
        self.assertEqual(before, (self.db.total_changes, self.db.execute('PRAGMA data_version').fetchone()[0]))

    def test_pid_alive(self):
        self.assertIs(health.pid_alive(os.getpid()), True)
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        child.wait()
        self.assertIs(health.pid_alive(child.pid), False)
        self.assertIsNone(health.pid_alive(None))


class BlockScriptTests(unittest.TestCase):
    def test_block_script_renders(self):
        result = subprocess.run(['node', '--test', str(Path(__file__).with_name('test_collection_js.cjs'))],
                                cwd=queue.ROOT, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('pass 3', result.stdout)


class APITests(Fixture):
    def test_endpoint_and_block_assets(self):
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
            status, body = get('/api/collection')
            self.assertEqual(status, 200)
            value = json.loads(body)
            self.assertEqual(value['series']['day'] >= 0, True)
            self.assertIn(value['verdict']['level'], ('green', 'yellow', 'red'))
            self.assertEqual(value['attempts']['source'], str(self.path.parent/'worker.log'))
            self.assertEqual(self.path.stat().st_mtime_ns, mtime)
            status, page = get('/')
            self.assertIn('Состояние сбора'.encode(), page)
            self.assertIn(b'/branch_collection.js', page)
            self.assertEqual(get('/branch_collection.js')[0], 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
