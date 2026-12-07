"""Issue #40, ADR-0010: the panel shows the gateway's outcomes as the worker now records them.

A 502 defers the task (turn phase 'deferred' with the time it waits until); the
gateway's waits (rate limited, resting routes, busy pool) are normal waits in
words, not faults; pages kept for the gateway are counted.
"""
import datetime
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import collection_health as health
import collection_live as live
import queue_worker as queue
import worker_slots

T0 = 1_800_000_000.0
NOW = T0 + 95


def clock(at):
    return time.strftime('%H:%M', time.localtime(at))


def turn(db, slot, number, pid, started, ended, phase, terms, wait=None, reason=None,
         deferred_until=None, deferred_code=None):
    db.execute('INSERT INTO turn(slot,number,pid,started,ended,phase,terms,wait,reason,deferred_until,deferred_code)'
               ' VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (slot, number, pid, started, ended, phase, json.dumps(terms), wait, reason,
                deferred_until, deferred_code))


class Fixture(unittest.TestCase):
    """Two slots: slot 0 had a 502 then a saved turn; slot 1 waited for the gateway."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.path = Path(self.tmp.name)/'trends.sqlite'
        self.log = Path(self.tmp.name)/'worker.log'
        self.db = db = queue.connect(self.path)
        with db:
            queue.enqueue(db, ['root', 'cmp a', 'later'])
            db.execute("UPDATE query SET added=?,updated=?,state='done'", (T0 - 86400, T0 - 86400))
            db.execute("UPDATE query SET state='pending' WHERE term='later'")
            db.execute("INSERT OR REPLACE INTO setting VALUES('worker_slots','2')")
            db.execute("INSERT INTO batch(term,fetched,rows) VALUES('cmp a',?,54)", (T0 + 50,))
            turn(db, 0, 1, 7, T0, T0 + 20, 'deferred', ['root'], deferred_until=T0 + 140,
                 deferred_code='attempts_exhausted')
            turn(db, 0, 2, 7, T0 + 40, T0 + 60, 'saved', ['cmp a'])
            turn(db, 1, 1, 8, T0 + 5, T0 + 6, 'no_route', [], 10, 'rate limited')
            turn(db, 1, 2, 8, T0 + 20, T0 + 21, 'no_route', [], 10, 'gateway route_resting')
            turn(db, 1, 3, 8, T0 + 35, T0 + 36, 'no_route', [], 10, 'gateway something_new')
            turn(db, 1, 4, 8, T0 + 80, T0 + 81, 'deferred', ['later'], deferred_until=T0 + 81 + 120,
                 deferred_code='request_failed:Timeout')
            db.execute('INSERT INTO worker(slot,pid,version,started,seen,phase) VALUES(0,7,1,?,?,?)',
                       (T0 - 100, T0 + 40, 'saved'))
            db.execute('INSERT INTO worker(slot,pid,version,started,seen,phase) VALUES(1,8,1,?,?,?)',
                       (T0 - 100, T0 + 80, 'deferred'))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def snapshot(self, now=NOW):
        return live.live(self.db, self.log, now=now, alive=lambda pid: True)

    def health(self, now=NOW):
        return health.health(self.db, self.log, now=now, alive=lambda pid: True)

    def beat(self, now):
        with self.db:
            self.db.execute('UPDATE worker SET seen=?', (now - 10,))


class DeferredTests(Fixture):
    def test_feed_shows_until_when_the_task_waits(self):
        feed = {(f['slot'], f['turn']): f for f in self.snapshot()['feed']}
        first = feed[(0, 1)]
        self.assertEqual(first['outcome'], 'deferred')
        self.assertEqual(first['text'], 'отложено до %s · шлюз не выполнил запрос (attempts_exhausted)'
                         % clock(T0 + 140))
        self.assertEqual(first['deferred_until'], T0 + 140)
        self.assertIsNone(feed[(0, 2)]['deferred_until'])

    def test_slot_after_a_deferred_turn(self):
        second = self.snapshot()['slots'][1]
        self.assertEqual(second['state'], 'between')
        self.assertEqual(second['phase'], 'ход 4: отложено до %s · шлюз не выполнил запрос '
                         '(request_failed:Timeout), следующий начинается' % clock(T0 + 201))

    def test_deferred_is_a_failed_attempt_counted_apart(self):
        h = self.health()
        a = h['attempts']
        self.assertEqual((a['hour'], a['failed'], a['deferred'], a['no_route']), (3, 2, 2, 3))
        first, second = h['slots']
        self.assertEqual((first['attempts']['deferred'], first['attempts']['share']), (1, 0.5))
        self.assertEqual((second['attempts']['deferred'], second['attempts']['share']), (1, 1.0))

    def test_older_turn_table_without_deferred_columns(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        for (sql,) in self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name!='turn' "
                                      "AND name NOT LIKE 'sqlite_%'"):
            db.execute(sql)
        db.execute('''CREATE TABLE turn(id INTEGER PRIMARY KEY, slot INTEGER NOT NULL, number INTEGER,
            pid INTEGER, started REAL NOT NULL, ended REAL, phase TEXT, terms TEXT, wait REAL, reason TEXT)''')
        db.execute("INSERT INTO setting VALUES('worker_slots','1')")
        db.execute("INSERT INTO worker VALUES(0,7,1,?,?,'error')", (T0 - 100, T0 + 40))
        db.execute("INSERT INTO turn(slot,number,pid,started,ended,phase,terms) VALUES(0,1,7,?,?,'error','[]')",
                   (T0, T0 + 20))
        value = live.live(db, None, now=NOW, alive=lambda pid: True)
        self.assertEqual([f['outcome'] for f in value['feed']], ['error'])

    def test_worker_stores_the_deferral_and_migrates_an_old_table(self):
        path = Path(self.tmp.name)/'old.sqlite'
        old = sqlite3.connect(path)
        old.execute('''CREATE TABLE turn(id INTEGER PRIMARY KEY, slot INTEGER NOT NULL, number INTEGER,
            pid INTEGER, started REAL NOT NULL, ended REAL, phase TEXT, terms TEXT, wait REAL, reason TEXT)''')
        old.commit()
        old.close()
        db = queue.connect(path)
        try:
            number = worker_slots.turn_start(db, 0, 1)
            worker_slots.turn_end(db, number, 'deferred', ['a'], T0 + 60, 'attempts_exhausted')
            row = db.execute('SELECT phase,deferred_until,deferred_code FROM turn WHERE id=?', (number,)).fetchone()
        finally:
            db.close()
        self.assertEqual(tuple(row), ('deferred', T0 + 60, 'attempts_exhausted'))


class GatewayWaitTests(Fixture):
    def test_gateway_waits_are_named_not_faults(self):
        feed = {(f['slot'], f['turn']): f for f in self.snapshot()['feed']}
        self.assertEqual([(feed[(1, n)]['outcome'], feed[(1, n)]['text']) for n in (1, 2, 3)], [
            ('gateway_pause', 'ожидание шлюза: Google ограничил частоту, шлюз ждёт'),
            ('gateway_pause', 'ожидание шлюза: маршруты шлюза отдыхают'),
            ('gateway_pause', 'ожидание шлюза: шлюз просит подождать: something_new')])

    def test_rate_limit_pause_is_yellow_and_named(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO route_pause VALUES('gateway',?)", (T0 + 3600,))
            self.db.execute("INSERT OR REPLACE INTO setting VALUES('gateway_pause_reason','rate limited')")
        self.beat(T0 + 3000)
        h = self.health(now=T0 + 3000)   # no series for 49 min: the pause still explains it
        self.assertEqual((h['verdict']['level'], h['verdict']['code']), ('yellow', 'gateway_pause'))
        self.assertEqual(h['pause']['reason'], 'Google ограничил частоту, шлюз ждёт')
        self.assertEqual(self.snapshot()['slots'][0]['pause']['reason'], 'Google ограничил частоту, шлюз ждёт')

    def test_no_series_counts_from_the_end_of_the_gateway_pause(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO route_pause VALUES('gateway',?)", (T0 + 2400,))
        # The pause ended 10 min ago; the last series is 49 min old: not a stall yet.
        self.beat(T0 + 3000)
        self.assertEqual(self.health(now=T0 + 3000)['verdict']['level'], 'green')
        self.beat(T0 + 2400 + 31 * 60)
        self.assertEqual(self.health(now=T0 + 2400 + 31 * 60)['verdict']['code'], 'no_series')

    def test_reason_text(self):
        self.assertEqual(health.reason_text(None), 'причина не записана')
        self.assertEqual(health.reason_text('gateway pool busy'), 'шлюз занят')
        self.assertEqual(health.reason_text('step crash'), 'сбой шага')
        self.assertTrue(health.gateway_reason('rate limited'))
        self.assertTrue(health.gateway_reason('gateway route_resting'))
        self.assertFalse(health.gateway_reason('queue idle'))


class CasesTests(Fixture):
    def write_cases(self, *ages):
        lines = [json.dumps(dict(at=datetime.datetime.fromtimestamp(NOW - age, datetime.timezone.utc)
                                 .isoformat(timespec='seconds'), problem='http_%d' % age, url='u', body='b'))
                 for age in ages]
        (Path(self.tmp.name)/'gateway-cases.jsonl').write_text('\n'.join(lines + ['not json', '{}']) + '\n',
                                                                 encoding='utf-8')

    def test_counts_hour_day_and_last(self):
        self.write_cases(90000, 7200, 1800, 60)
        cases = self.health()['cases']
        self.assertEqual((cases['hour'], cases['day']), (2, 3))
        self.assertAlmostEqual(cases['last'], NOW - 60, delta=1)
        self.assertEqual(cases['problem'], 'http_60')

    def test_no_file_is_zero(self):
        cases = self.health()['cases']
        self.assertEqual((cases['hour'], cases['day'], cases['last']), (0, 0, None))
        self.assertEqual(health.health(self.db, None, now=NOW, alive=lambda pid: True)['cases']['path'], None)


if __name__ == '__main__':
    unittest.main()
