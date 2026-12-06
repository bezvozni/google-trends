"""Issue #33: the panel shows every worker slot; a turn's rows are tied to its own terms."""
import json
import tempfile
import unittest
from pathlib import Path

import collection_health as health
import collection_live as live
import queue_worker as queue
import worker_slots

T0 = 1_800_000_000.0  # fixed clock
NOW = T0 + 95


def turn(db, slot, number, pid, started, ended, phase, terms, wait=None, reason=None):
    db.execute('INSERT INTO turn(slot,number,pid,started,ended,phase,terms,wait,reason) VALUES(?,?,?,?,?,?,?,?,?)',
               (slot, number, pid, started, ended, phase, json.dumps(terms), wait, reason))


class Fixture(unittest.TestCase):
    """Two workers whose turns overlap in time: slot 0 compares, slot 1 finds suggestions."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.path = Path(self.tmp.name)/'trends.sqlite'
        self.db = db = queue.connect(self.path)
        with db:
            queue.enqueue(db, ['root', 'cmp a', 'cmp b', 'sugg', 'slow'])
            db.execute("UPDATE query SET added=?,updated=?,state='done'", (T0 - 86400, T0 - 86400))
            db.execute("INSERT OR REPLACE INTO setting VALUES('worker_slots','2')")
            # Slot 0, turn 1 (T0, T0+30]: comparison of two terms, related for one, four new nodes.
            for term in ('cmp a', 'cmp b'):
                db.execute('INSERT INTO batch(term,fetched,rows) VALUES(?,?,?)', (term, T0 + 10, 54))
                db.execute('INSERT INTO comparison(term,anchor,measured) VALUES(?,?,?)', (term, 'root', T0 + 10))
            db.execute("INSERT INTO related_response(parent,fetched) VALUES('cmp a',?)", (T0 + 20,))
            for n in range(4):
                db.execute('INSERT INTO query(term,parent,depth,added,updated) VALUES(?,?,1,?,?)',
                           ('rel %d' % n, 'cmp a', T0 + 21, T0 + 21))
            # Slot 1, turn 1 (T0+5, T0+25], inside slot 0's turn: three suggestions for 'sugg'.
            for n in range(3):
                db.execute('INSERT INTO query(term,parent,depth,added,updated) VALUES(?,?,1,?,?)',
                           ('sug %d' % n, 'sugg', T0 + 15, T0 + 15))
            turn(db, 0, 1, 7, T0 - 20, T0 - 10, 'error', ['root'])
            turn(db, 0, 2, 7, T0, T0 + 30, 'saved', ['cmp a', 'cmp b'])
            turn(db, 1, 1, 8, T0 + 5, T0 + 25, 'saved', ['sugg'], 10, 'queue idle')
            turn(db, 1, 2, 8, T0 + 40, T0 + 41, 'no_route', [], 20, 'gateway pool busy')
            turn(db, 1, 3, 8, T0 + 92, T0 + 93, 'idle', [], 30, 'queue idle')
            # Slot 0, turn 3 is under way: it holds 'slow'.
            turn(db, 0, 3, 7, T0 + 90, None, None, [])
            db.execute("UPDATE query SET state='running',owner='w0',lease_until=?,updated=? WHERE term='slow'",
                       (T0 + 90 + 1800, T0 + 90))
            db.execute('INSERT INTO worker(slot,pid,version,started,seen,phase) VALUES(0,7,1,?,?,?)', (T0 - 100, T0 + 90, 'saved'))
            db.execute('INSERT INTO worker(slot,pid,version,started,seen,phase) VALUES(1,8,1,?,?,?)', (T0 - 100, T0 + 92, 'idle'))
            db.execute("INSERT OR REPLACE INTO route_pause VALUES('gateway:w1',?)", (T0 + 200,))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def snapshot(self, alive=lambda pid: True):
        return live.live(self.db, None, now=NOW, alive=alive)

    def health(self, alive=lambda pid: True):
        return health.health(self.db, None, now=NOW, alive=alive)


class FeedTests(Fixture):
    def test_feed_holds_both_slots_newest_end_first(self):
        feed = self.snapshot()['feed']
        self.assertEqual([(f['slot'], f['turn']) for f in feed], [(1, 3), (1, 2), (0, 2), (1, 1), (0, 1)])

    def test_overlapping_turns_keep_their_own_rows(self):
        feed = {(f['slot'], f['turn']): f for f in self.snapshot()['feed']}
        compare, suggest = feed[(0, 2)], feed[(1, 1)]
        self.assertEqual((compare['kind'], compare['query']), ('сравнение', 'cmp a, cmp b'))
        self.assertEqual((compare['series'], compare['related'], compare['new_nodes']), (2, 1, 4))
        self.assertEqual((suggest['kind'], suggest['query']), ('подсказки', 'sugg'))
        self.assertEqual((suggest['series'], suggest['related'], suggest['new_nodes']), (0, 0, 3))
        self.assertEqual(suggest['wait'], 10)

    def test_busy_gateway_pool_is_a_slot_pause(self):
        feed = {(f['slot'], f['turn']): f for f in self.snapshot()['feed']}
        self.assertEqual(feed[(1, 2)]['outcome'], 'slot_pause')

    def test_read_only(self):
        before = (self.db.total_changes, self.db.execute('PRAGMA data_version').fetchone()[0])
        self.snapshot()
        self.health()
        self.assertEqual(before, (self.db.total_changes, self.db.execute('PRAGMA data_version').fetchone()[0]))


class NowTests(Fixture):
    def test_every_slot_has_its_own_state(self):
        value = self.snapshot()
        first, second = value['slots']
        self.assertEqual(value['now'], first)
        self.assertEqual((first['slot'], first['state'], first['turn'], first['query']), (0, 'turn', 3, 'slow'))
        self.assertEqual(first['since'], T0 + 90)
        self.assertIsNone(first['pause'])
        self.assertEqual((second['slot'], second['state'], second['next_at']), (1, 'waiting', T0 + 123))
        self.assertEqual(second['pause'], dict(until=T0 + 200, reason='шлюз занят'))

    def test_a_turn_in_progress_counts_only_its_own_terms(self):
        with self.db:
            # Slot 1 saves a series while slot 0's turn is under way.
            self.db.execute("INSERT INTO batch(term,fetched,rows) VALUES('sugg',?,54)", (T0 + 91,))
        first = self.snapshot()['slots'][0]
        self.assertEqual(first['saved']['series'], 0)

    def test_stopped_and_missing_slots(self):
        with self.db:
            self.db.execute("UPDATE setting SET value='3' WHERE key='worker_slots'")
        slots = self.snapshot(alive=lambda pid: pid != 8)['slots']
        self.assertEqual([s['state'] for s in slots], ['turn', 'stopped', 'absent'])


class HealthTests(Fixture):
    def test_attempts_and_failed_share_per_slot(self):
        h = self.health()
        self.assertEqual(h['attempts']['source'], 'turn')
        self.assertEqual((h['attempts']['hour'], h['attempts']['failed'], h['attempts']['no_route']), (3, 1, 1))
        first, second = h['slots']
        self.assertEqual((first['attempts']['hour'], first['attempts']['share']), (2, 0.5))
        self.assertEqual((second['attempts']['hour'], second['attempts']['share']), (1, 0.0))
        self.assertEqual(second['pause']['reason'], 'шлюз занят')

    def test_one_slot_down_is_yellow_all_down_is_red(self):
        h = self.health(alive=lambda pid: pid != 8)
        self.assertEqual(h['worker']['pid'], 7)
        self.assertEqual((h['verdict']['level'], h['verdict']['code']), ('yellow', 'slot_down'))
        self.assertIn('слот 1 из 2', h['verdict']['text'])
        h = self.health(alive=lambda pid: False)
        self.assertEqual((h['verdict']['level'], h['verdict']['code']), ('red', 'worker_stopped'))

    def test_running_query_is_stuck_only_after_its_lease(self):
        with self.db:
            self.db.execute("UPDATE query SET updated=? WHERE term='slow'", (T0 - 3600,))
        self.assertEqual(self.health()['checks']['stuck_running'], 0)
        with self.db:
            self.db.execute("UPDATE query SET lease_until=? WHERE term='slow'", (NOW - 1,))
        self.assertEqual(self.health()['checks']['stuck_running'], 1)


class TurnRecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=queue.ROOT)
        self.db = queue.connect(Path(self.tmp.name)/'trends.sqlite')

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_worker_records_turn_terms_wait_and_prunes(self):
        queue._turn_terms.clear()
        queue._query_context.clear()
        queue.report('step', 'compare', terms=['a', 'b'])
        queue._query_context.update(terms=['c'])
        queue.report('step', 'timeline')
        queue.report('step', 'related queries', terms=['a'])
        number = worker_slots.turn_start(self.db, 1, 5)
        worker_slots.turn_end(self.db, number, 'saved', queue._turn_terms)
        worker_slots.turn_wait(self.db, number, 30, 'queue idle')
        row = self.db.execute('SELECT slot,number,phase,terms,wait,reason,ended>=started FROM turn').fetchone()
        self.assertEqual(tuple(row), (1, 5, 'saved', '["a", "b", "c"]', 30, 'queue idle', 1))
        worker_slots.prune_turns(self.db, now=10 ** 12)
        self.assertIsNone(self.db.execute('SELECT 1 FROM turn').fetchone())


if __name__ == '__main__':
    unittest.main()
