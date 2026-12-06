"""Two workers on one database file: no task is taken twice, nothing fails as locked (issue #30)."""
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import threading
import time
import unittest

import pandas as pd

import claims
import graph_queue
import queue_worker as q
import weights

TERMS = [f'term {i:02d}' for i in range(12)]


class TwoWorkers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'test.sqlite'
        self.db = self.open()
        with self.db:
            q.enqueue(self.db, TERMS)

    def open(self):
        db = q.connect(self.path)
        self.addCleanup(db.close)
        return db

    def race(self, work, owners=('w0', 'w1'), turns=60):
        """Run work(db, owner) in one thread per owner, each on its own connection, until idle."""
        errors = []
        start = threading.Barrier(len(owners))

        def run(owner):
            db = None
            try:
                db = q.connect(self.path)  # a connection belongs to its thread
                start.wait()
                idle = 0
                for _ in range(turns):
                    phase = work(db, owner)
                    idle = idle + 1 if phase == 'idle' else 0
                    if idle >= 2:
                        return
            except Exception as exc:  # 'database is locked' would land here
                errors.append(exc)
            finally:
                if db is not None:
                    db.close()

        threads = [threading.Thread(target=run, args=(owner,)) for owner in owners]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        self.assertEqual(errors, [])

    def test_timeline_queries_are_each_fetched_once(self):
        fetched = []

        def fetch(term, _discover):
            fetched.append(term)
            time.sleep(0.02)  # the Google request, while the other worker picks
            return pd.DataFrame({term: [10, 20]}), [], 'test', None, 0

        self.race(lambda db, owner: q.step(db, fetch, owner=owner))
        self.assertEqual(sorted(fetched), sorted(set(fetched)))
        self.assertEqual(set(fetched), {r[0] for r in self.db.execute('SELECT term FROM query')})
        self.assertEqual(self.db.execute('SELECT count(*) FROM batch').fetchone()[0], len(fetched))
        self.assertEqual(self.db.execute("""SELECT count(*) FROM query
            WHERE state!='done' OR owner IS NOT NULL OR attempts!=1""").fetchone()[0], 0)

    def test_suggestions_are_each_fetched_once(self):
        fetched = []

        def fetch(term):
            fetched.append(term)
            time.sleep(0.02)
            return []

        self.race(lambda db, owner: graph_queue.step(db, q, fetch, owner=owner))
        self.assertEqual(Counter(fetched).most_common(1)[0][1], 1)
        self.assertEqual(set(fetched), set(TERMS))
        self.assertEqual(self.db.execute("SELECT count(*) FROM discovery WHERE state!='done'").fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM claim').fetchone()[0], 0)

    def test_comparisons_and_related_queries_are_each_asked_once(self):
        asked, related = [], []
        empty = {'default': {'rankedList': [{'rankedKeyword': []}, {'rankedKeyword': []}]}}

        def events(_http, terms, _window, _geo, pending, timeline=True):
            asked.append(tuple(terms))
            time.sleep(0.02)
            if timeline:
                yield 'timeline', None, pd.DataFrame({term: [50] * 5 for term in terms})
            for parent in pending:
                related.append(parent)
                yield 'related', parent, empty

        session = SimpleNamespace(route='test')
        turn = Counter()

        def work(db, owner):
            turn[owner] += 1
            return weights.step(db, q, related_first=turn[owner] % 2 == 0, session=session, owner=owner)

        with patch('trends_api.comparison_events', events):
            self.race(work)
        compared = Counter(row[0] for row in self.db.execute('SELECT term FROM comparison'))
        self.assertEqual(set(compared), set(TERMS))
        self.assertEqual(max(compared.values()), 1)
        self.assertEqual(Counter(related).most_common(1)[0][1], 1)
        self.assertEqual(self.db.execute("""SELECT count(*) FROM (SELECT parent FROM related_response
            GROUP BY parent,geo,window HAVING count(*)>1)""").fetchone()[0], 0)
        self.assertEqual(self.db.execute("""SELECT count(*) FROM (SELECT term FROM batch
            GROUP BY term,geo,timeframe HAVING count(*)>1)""").fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM claim').fetchone()[0], 0)

    def test_discovery_tick_never_repeats(self):
        ticks = []
        self.race(lambda db, owner: ticks.append(graph_queue.next_tick(db)) or
                  ('idle' if len(ticks) >= 80 else 'saved'), turns=40)
        self.assertEqual(len(ticks), len(set(ticks)))


class Claims(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'test.sqlite'
        self.a, self.b = q.connect(self.path), q.connect(self.path)
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)

    def test_one_owner_per_live_claim(self):
        self.assertEqual(claims.take(self.a, 'weight', ['x', 'y'], 'w0'), ['x', 'y'])
        self.assertEqual(claims.take(self.b, 'weight', ['x', 'z'], 'w1'), ['z'])
        self.assertEqual(claims.take(self.a, 'weight', ['x'], 'w0'), ['x'])
        self.assertEqual(claims.take(self.b, 'related', ['x'], 'w1'), ['x'])
        later = time.time() + claims.LEASE_SECONDS + 1
        with patch.object(claims.time, 'time', return_value=later):
            self.assertEqual(claims.take(self.b, 'weight', ['x'], 'w1'), ['x'])
        claims.release(self.b, 'w1', 'weight', ['x'])
        self.assertEqual(claims.take(self.a, 'weight', ['x'], 'w0', lambda term: False), [])
        self.assertIsNone(self.a.execute("SELECT 1 FROM claim WHERE kind='weight' AND term='x'").fetchone())

    def test_recover_leaves_a_live_neighbour_alone(self):
        now = time.time()
        with self.a:
            q.enqueue(self.a, ['mine', 'neighbour', 'dead', 'legacy'])
            self.a.executemany("UPDATE query SET state='running',attempts=1,owner=?,lease_until=? WHERE term=?", [
                ('w0', now + 600, 'mine'), ('w1', now + 600, 'neighbour'),
                ('w2', now - 1, 'dead'), (None, None, 'legacy')])
        claims.take(self.b, 'weight', ['n'], 'w1')
        claims.take(self.a, 'weight', ['m'], 'w0')
        q.recover_interrupted(self.a, 'w0')
        self.assertEqual(dict(self.a.execute("""SELECT term, state || ':' || attempts || ':' ||
            coalesce(owner,'-') FROM query WHERE term IN ('mine','neighbour','dead','legacy')""")), {
            'mine': 'pending:0:-', 'neighbour': 'running:1:w1', 'dead': 'pending:0:-', 'legacy': 'pending:0:-'})
        self.assertEqual([tuple(r) for r in self.a.execute('SELECT term, owner FROM claim')], [('n', 'w1')])

    def test_lost_query_result_is_not_written(self):
        with self.a:
            q.enqueue(self.a, ['solo'])
            self.a.execute("UPDATE query SET ready_at=1e12 WHERE term!='solo'")

        def fetch(term, _discover):
            # Another worker recovered the row meanwhile (its lease looked expired).
            with self.b:
                self.b.execute("UPDATE query SET owner='w9' WHERE term=?", (term,))
            return pd.DataFrame({term: [1]}), [], 'test', None, 0

        self.assertEqual(q.step(self.a, fetch, owner='w0'), 'error')
        self.assertEqual(self.a.execute('SELECT count(*) FROM batch').fetchone()[0], 0)
        self.assertEqual(tuple(self.a.execute("SELECT state, owner FROM query WHERE term='solo'").fetchone()),
                         ('running', 'w9'))

    def test_writer_waits_for_the_lock_instead_of_failing(self):
        self.assertEqual(self.a.execute('PRAGMA busy_timeout').fetchone()[0], 30000)
        held = threading.Event()

        def hold():
            other = q.connect(self.path)
            try:
                with claims.write(other):
                    other.execute("INSERT INTO setting VALUES('hold','1')")
                    held.set()
                    time.sleep(0.5)
            finally:
                other.close()

        thread = threading.Thread(target=hold)
        thread.start()
        held.wait(5)
        # Read, then write: a deferred transaction here fails at once as locked.
        with claims.write(self.a):
            self.a.execute('SELECT count(*) FROM setting').fetchone()
            self.a.execute("INSERT INTO setting VALUES('after','1')")
        thread.join()
        self.assertEqual(self.a.execute("SELECT count(*) FROM setting WHERE key IN ('hold','after')").fetchone()[0], 2)


if __name__ == '__main__':
    unittest.main()
