import unittest
from types import SimpleNamespace

import pandas as pd

from trends.collector import weights
from trends.google.gateway_client import GatewayError


class WeightTests(unittest.TestCase):
    def test_common_ratio(self):
        f = pd.DataFrame({'anchor': [50] * 10, 'query': [25] * 10, 'isPartial': [False] * 10})
        v, lo, hi = weights.ratio(f, 'query', 'anchor')
        self.assertEqual(v, 0.5)
        self.assertLess(lo, v)
        self.assertGreater(hi, v)

    def test_zero_not_a_measured_weight(self):
        with self.assertRaises(ValueError):
            weights.ratio(pd.DataFrame({'a': [100] * 10, 'b': [0] * 10}), 'b', 'a')

    def test_partial_excluded(self):
        f = pd.DataFrame({'a': [50] * 5 + [100], 'b': [25] * 5 + [0], 'isPartial': [False] * 5 + [True]})
        self.assertEqual(weights.ratio(f, 'b', 'a')[0], 0.5)


class WeightPriorityTests(unittest.TestCase):
    def test_new_related_terms_precede_roots_and_retries(self):
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE query(term, parent, depth, added);
                CREATE TABLE branch_root(term);
                CREATE TABLE branch_policy(term, blocked);
                CREATE TABLE edge(parent, child);
                CREATE TABLE weight(term);
                CREATE TABLE weight_retry(term, ready, attempts);
                CREATE TABLE claim(kind, term, owner, lease_until);
                CREATE TABLE related_response(id, parent, fetched);
                CREATE TABLE related_edge(response_id, child, kind, rank);
                CREATE TABLE decision(term, root, tier);
                INSERT INTO decision VALUES ('new top', 'root', 'main'), ('new rising', 'root', 'main');
                INSERT INTO branch_root VALUES ('root'), ('closed');
                INSERT INTO branch_policy VALUES ('closed', 1);
                INSERT INTO query VALUES ('root', NULL, 0, 1), ('closed', NULL, 0, 2),
                    ('old', 'root', 1, 3), ('new top', 'root', 2, 11), ('new rising', 'root', 2, 12),
                    ('hidden', 'closed', 1, 11), ('delayed', 'root', 1, 11), ('measured', 'root', 1, 11);
                INSERT INTO edge VALUES ('root','old'), ('root','new top'), ('root','new rising'),
                    ('closed','hidden'), ('root','delayed'), ('root','measured');
                INSERT INTO related_response VALUES (1, 'root', 10), (2, 'closed', 10);
                INSERT INTO related_edge VALUES (1,'old','trends_top',1), (1,'new top','trends_top',1),
                    (1,'new rising','trends_rising',2), (2,'hidden','trends_top',1),
                    (1,'delayed','trends_top',1), (1,'measured','trends_top',1);
                INSERT INTO weight_retry VALUES ('root',0,400), ('delayed',9999999999,1);
                INSERT INTO weight VALUES ('measured');
            """)
            self.assertEqual(weights.next_jobs(db).fetchone()['term'], 'new top')
            db.execute("INSERT INTO weight_retry VALUES ('new top',0,1)")
            self.assertEqual(weights.next_jobs(db).fetchone()['term'], 'new rising')
            db.execute("INSERT INTO weight VALUES ('new rising')")
            self.assertEqual(weights.next_jobs(db).fetchone()['term'], 'new top')
            db.execute("INSERT INTO weight VALUES ('new top')")
            self.assertEqual(weights.next_jobs(db).fetchone()['term'], 'root')


class WeightBatchTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path

        from trends.collector import queue_worker

        self.queue = queue_worker
        self.db = queue_worker.connect(Path(':memory:'))
        self.addCleanup(self.db.close)
        with self.db:
            # The reference weight is the first root of a new database (#70); these tests compare on 'vpn'.
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
        # The gateway session a batch runs on; comparison_events is patched.
        self.session = SimpleNamespace(route='test-route')

    def add_terms(self, terms):
        with self.db:
            self.queue.enqueue(self.db, terms)
            self.db.executemany('UPDATE query SET added=? WHERE term=?', enumerate(terms, 1))

    def run_batch(self, *, frame=None, error=None):
        from unittest.mock import patch

        with (
            patch(
                'trends.google.trends_api.comparison_events',
                return_value=iter([('timeline', None, frame)]),
                side_effect=error,
            ) as fetch,
            patch.object(weights.time, 'time', return_value=1000),
        ):
            result = weights.step(self.db, self.queue, session=self.session)
        fetch.assert_called_once()
        self.assertIs(fetch.call_args.args[0], self.session)
        return result, fetch.call_args.args[1]

    def test_one_five_term_request_saves_only_reliable_weights(self):
        import json

        self.add_terms(['one', 'two', 'three', 'four', 'later'])
        frame = pd.DataFrame(
            {
                'vpn': [50] * 5,
                'one': [25] * 5,
                'two': [0] * 5,
                'three': [100] * 5,
                'four': [10] * 5,
                'isPartial': [False] * 5,
            }
        )
        result, terms = self.run_batch(frame=frame)
        self.assertEqual((result, terms), ('saved', ['vpn', 'one', 'two', 'three', 'four']))
        self.assertEqual(
            dict(self.db.execute("SELECT term,value FROM weight WHERE status='measured'")),
            {'one': 0.5, 'three': 2, 'four': 0.2},
        )
        self.assertEqual(tuple(self.db.execute('SELECT * FROM weight_retry').fetchone()), ('two', 1060, 1))
        history = list(self.db.execute('SELECT term, measured, payload FROM comparison ORDER BY id'))
        self.assertEqual([(row['term'], row['measured']) for row in history], [(term, 1000) for term in terms[1:]])
        for row in history:
            self.assertEqual(set(json.loads(row['payload'])), {row['term'], 'vpn', 'isPartial'})

    def test_retries_with_similar_magnitude_are_batched_on_closer_anchor(self):
        self.add_terms(['weak one', 'strong', 'weak two', 'weak three', 'weak four', 'new'])
        with self.db:
            self.db.execute("INSERT INTO weight VALUES ('small',0.0025,0.002,0.003,'vpn',0,'measured')")
            weak = ['weak one', 'weak two', 'weak three', 'weak four']
            for term in [*weak, 'strong']:
                frame = pd.DataFrame(
                    {'vpn': [100] * 5 if term in weak else [0] * 5, term: [0] * 5 if term in weak else [100] * 5}
                )
                self.db.execute(
                    'INSERT INTO comparison(term,anchor,payload) VALUES (?,?,?)', (term, 'vpn', frame.to_json())
                )
                self.db.execute('INSERT INTO weight_retry VALUES (?,0,1)', (term,))
        frame = pd.DataFrame({'small': [50] * 5, **{term: [25] * 5 for term in weak}})
        result, terms = self.run_batch(frame=frame)
        self.assertEqual((result, terms), ('saved', ['small', *weak]))
        self.assertEqual(self.db.execute('SELECT term FROM weight_retry').fetchone()[0], 'strong')
        self.assertEqual(self.db.execute("SELECT count(*) FROM weight WHERE anchor='small'").fetchone()[0], 4)

    def test_unavailable_gateway_delays_nothing_and_charges_no_attempt(self):
        from trends.google.gateway_client import GatewayError

        terms = ['one', 'two', 'three', 'four']
        self.add_terms(terms)
        with self.db:
            self.db.execute("INSERT INTO weight_retry VALUES ('three',0,7)")
        result, requested = self.run_batch(error=GatewayError(503, 'session_ended'))
        self.assertEqual((result, requested), ('no_route', ['vpn', *terms]))
        self.assertEqual(
            [tuple(row) for row in self.db.execute('SELECT term,ready,attempts FROM weight_retry ORDER BY term')],
            [('three', 0, 7)],
        )
        self.assertEqual([r[0] for r in self.db.execute('SELECT key FROM route_pause')], ['gateway'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM comparison').fetchone()[0], 0)

    def test_rate_limit_pauses_gateway_by_retry_after_without_charging_attempts(self):
        terms = ['one', 'two']
        self.add_terms(terms)
        problem = GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', 45)
        result, _ = self.run_batch(error=problem)
        self.assertEqual(result, 'no_route')
        self.assertEqual(self.db.execute('SELECT count(*) FROM weight_retry').fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()[0], 1045)

    def test_partial_related_failure_keeps_weights_and_completed_parent(self):
        from unittest.mock import patch

        terms = ['one', 'two', 'three', 'four']
        self.add_terms(terms)
        frame = pd.DataFrame({'vpn': [50] * 5, **{term: [25] * 5 for term in terms}})
        payload = {
            'default': {
                'rankedList': [
                    {'rankedKeyword': [{'query': 'a shared child', 'value': 100}]},
                    {'rankedKeyword': [{'query': 'a growing child', 'value': 500}]},
                ]
            }
        }
        with self.db:
            self.queue.enqueue(self.db, ['vpn'])
        problem = GatewayError(503, 'rate_limited', True, 'unavailable', 'rate_limited', 300)

        def events(*args, **kwargs):
            yield 'timeline', None, frame
            yield 'related', 'vpn', payload
            raise problem

        with (
            patch('trends.google.trends_api.comparison_events', side_effect=events) as fetch,
            patch.object(weights.time, 'time', return_value=1000),
        ):
            self.assertEqual(weights.step(self.db, self.queue, session=self.session), 'saved')
        self.assertEqual(fetch.call_args.args[4], ['vpn', *terms])
        self.assertEqual(self.db.execute("SELECT count(*) FROM weight WHERE status='measured'").fetchone()[0], 4)
        self.assertEqual(self.db.execute('SELECT count(*) FROM comparison').fetchone()[0], 4)
        self.assertEqual(self.db.execute('SELECT count(*) FROM series').fetchone()[0], 25)
        self.assertEqual(
            tuple(self.db.execute('SELECT parent,geo,window FROM related_response').fetchone()),
            ('vpn', 'US', self.db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]),
        )
        self.assertEqual(self.db.execute("SELECT state FROM related_job WHERE term='vpn'").fetchone()[0], 'done')
        # The gateway's rate limit is not the parent's fault: no attempt charged, the
        # gateway's retry_after pauses everyone; the parent tries again after a minute.
        self.assertEqual(
            tuple(self.db.execute("SELECT state,attempts,ready FROM related_job WHERE term='one'").fetchone()),
            ('pending', 0, 1060),
        )
        self.assertEqual(self.db.execute("SELECT until FROM route_pause WHERE key='gateway'").fetchone()[0], 1300)
        self.assertEqual(self.db.execute('SELECT count(*) FROM weight_retry').fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM query WHERE parent='vpn'").fetchone()[0], 2)

    def test_completed_related_in_current_window_and_paused_branches_are_skipped(self):
        from trends.collector import related_queue

        self.add_terms(['one', 'two', 'three', 'four'])
        window = self.db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
        with self.db:
            self.db.execute('INSERT INTO related_job(term) SELECT term FROM query')
            self.db.execute("INSERT INTO related_response(parent,geo,window) VALUES('one','US',?)", (window,))
            self.db.execute("INSERT INTO related_response(parent,geo,window) VALUES('two','US','today 12-m')")
            self.db.execute("UPDATE related_job SET state='done' WHERE term IN ('one','two')")
            self.db.execute("INSERT INTO branch_policy VALUES('three',1,0)")
        self.assertEqual([r['term'] for r in related_queue.batch_jobs(self.db)], ['two', 'four'])
        self.assertEqual(list(related_queue.batch_jobs(self.db, ['one', 'three'])), [])

    def test_related_first_batches_already_measured_candidates_without_new_weight_requests(self):
        from unittest.mock import patch

        from trends.collector import related_queue

        terms = ['one', 'two', 'three', 'four']
        self.add_terms(terms)
        with self.db:
            self.queue.enqueue(self.db, ['vpn'])
            self.db.executemany("INSERT INTO weight VALUES(?,1,1,1,'vpn',0,'measured')", [(term,) for term in terms])
        payload = {'default': {'rankedList': [{}, {}]}}

        def events(http, comparison, window, geo, parents, **options):
            self.assertFalse(options['timeline'])
            self.assertEqual(len(comparison), 5)
            self.assertEqual(len(set(comparison)), 5)
            for parent in parents:
                yield 'related', parent, payload

        with patch('trends.google.trends_api.comparison_events', side_effect=events):
            self.assertEqual(weights.step(self.db, self.queue, related_first=True, session=self.session), 'saved')
        self.assertEqual(self.db.execute('SELECT count(*) FROM comparison').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM related_response').fetchone()[0], 5)
        self.assertEqual(len(list(related_queue.batch_jobs(self.db))), 0)

    def test_related_502_delays_the_parent_without_charging_it(self):
        """A 502 on a related-first turn: the first parent waits 60 s x 2^n, no attempt spent (ADR-0010)."""
        from unittest.mock import patch

        terms = ['one', 'two', 'three', 'four']
        self.add_terms(terms)
        with self.db:
            self.queue.enqueue(self.db, ['vpn'])
            self.db.executemany("INSERT INTO weight VALUES(?,1,1,1,'vpn',0,'measured')", [(term,) for term in terms])

        def events(http, comparison, window, geo, parents, **options):
            self.assertFalse(options['timeline'])
            raise GatewayError(502, 'request_failed:Timeout', True, 'failed')
            yield

        clock = [1000]
        with (
            patch('trends.google.trends_api.comparison_events', side_effect=events),
            patch.object(weights.time, 'time', side_effect=lambda: clock[0]),
        ):
            self.assertEqual(weights.step(self.db, self.queue, related_first=True, session=self.session), 'deferred')
            [(parent, ready, attempts)] = self.db.execute(
                'SELECT term, ready, attempts FROM related_job WHERE ready>0'
            ).fetchall()
            self.assertEqual((ready, attempts), (1060, 0))
            clock[0] = 1060
            self.assertEqual(weights.step(self.db, self.queue, related_first=True, session=self.session), 'deferred')
        # Its second 502 in a row waits twice as long; the gateway itself is not paused.
        self.assertEqual(
            tuple(self.db.execute('SELECT ready, attempts FROM related_job WHERE term=?', (parent,)).fetchone()),
            (1060 + 120, 0),
        )
        self.assertEqual(self.db.execute('SELECT count(*) FROM route_pause').fetchone()[0], 0)

    def test_group_google_keeps_refusing_is_not_compared_again_each_turn(self):
        """Issue #27: no related widget for the first parent and weights below joint
        resolution sent the same group back every related-first turn (60 s pause)."""
        from unittest.mock import patch

        from trends.google.google_response import GoogleResponseError

        measured = ['refused one', 'refused two']
        weak = ['weak one', 'weak two']
        self.add_terms([*measured, *weak, 'other one', 'other two', 'other three', 'other four'])
        with self.db:
            self.queue.enqueue(self.db, ['vpn'])
            self.db.executemany("INSERT INTO weight VALUES(?,1,1,1,'vpn',0,'measured')", [(term,) for term in measured])
            self.db.execute('INSERT INTO related_job(term) SELECT term FROM query')
            # The anchor's related queries are known, as for the live anchor in #27.
            window = self.db.execute("SELECT value FROM setting WHERE key='weight_window'").fetchone()[0]
            self.db.execute("INSERT INTO related_response(parent,geo,window) VALUES('vpn','US',?)", (window,))
        groups = []

        def events(http, comparison, window, geo, parents, **options):
            groups.append(tuple(comparison))
            if options['timeline']:
                # Every new term is far below the anchor: no weight is reliable.
                yield (
                    'timeline',
                    None,
                    pd.DataFrame({term: [100 if term == comparison[0] else 0] * 5 for term in comparison}),
                )
            raise GoogleResponseError('invalid_comparison_widget', None)

        clock = [1000]
        with (
            patch('trends.google.trends_api.comparison_events', side_effect=events),
            patch.object(weights.time, 'time', side_effect=lambda: clock[0]),
        ):
            # A related-first turn comes about once a minute: twelve of them.
            for _ in range(12):
                weights.step(self.db, self.queue, related_first=True, session=self.session)
                clock[0] += 65
        self.assertTrue(groups)
        for previous, current in zip(groups, groups[1:], strict=False):
            self.assertNotEqual(previous, current, groups)
        # Each charged failure doubles the pause: within 13 minutes at most
        # 60+120+240+480 s of waits fit, so no term is charged more than four times.
        charged = dict(
            self.db.execute('SELECT term, attempts FROM related_job WHERE term IN (?,?)', measured).fetchall()
        )
        charged.update(self.db.execute('SELECT term, attempts FROM weight_retry WHERE term IN (?,?)', weak).fetchall())
        self.assertEqual(set(charged), {*measured, *weak})
        for term, attempts in charged.items():
            self.assertTrue(1 <= attempts <= 4, (term, attempts, groups))
        self.assertEqual(weights.retry_delay(0), 60)
        self.assertEqual(weights.retry_delay(3), 480)
        self.assertEqual(weights.retry_delay(900), 24 * 3600)
