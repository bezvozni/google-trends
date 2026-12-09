"""Issue #51: grey nodes are asked in parallel; spending, budget and errors stay exact."""

import threading
import time
import unittest

from analyst import cascade
from analyst.graph import Graph
from analyst.judge import ESTIMATE_TOKENS, PRICE_PER_INPUT_TOKEN, JevJudge
from tests.analyst.test_cascade import KEY, FakeEmbedder, FakeJev, Flaky, GreyEmbedder, grey_graph, results


class Slow(FakeJev):
    """Holds each answer a moment and records how many requests were in flight together."""

    def __init__(self, labels, **kwargs):
        super().__init__(labels, **kwargs)
        self.lock, self.now, self.most = threading.Lock(), 0, 0

    def post(self, url, json=None, headers=None, timeout=None):
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
        time.sleep(0.02)
        try:
            return super().post(url, json, headers, timeout)
        finally:
            with self.lock:
                self.now -= 1


def labels(n):
    out = {f'g{i:02d}': ('yes' if i % 2 else 'no') for i in range(n)}
    out.update({'capcut pro': 'yes', 'fiverr app': 'adjacent'})
    return out


class ParallelJudgeTest(unittest.TestCase):
    def test_questions_go_out_together_and_answers_match_one_at_a_time(self):
        one, many = grey_graph(10), grey_graph(10)
        slow = Slow(labels(10))
        cascade.run(one, Graph(one), GreyEmbedder(), JevJudge(KEY, 1.0, session=FakeJev(labels(10))))
        result = cascade.run(many, Graph(many), GreyEmbedder(), JevJudge(KEY, 1.0, session=slow), parallel=4)
        self.assertEqual(slow.most, 4)
        self.assertEqual(result['judged'], 12)
        self.assertEqual(results(many), results(one))

    def test_spending_is_exact(self):
        db = grey_graph(10)
        judge = JevJudge(KEY, 1.0, session=Slow(labels(10), tokens=321))
        result = cascade.run(db, Graph(db), GreyEmbedder(), judge, parallel=5)
        self.assertEqual(judge.tokens, 12 * 321)
        self.assertAlmostEqual(result['spent_usd'], 12 * 321 * PRICE_PER_INPUT_TOKEN)
        self.assertEqual(judge.in_flight, 0)

    def test_budget_counts_requests_in_flight(self):
        db = grey_graph(10)
        estimate = ESTIMATE_TOKENS * PRICE_PER_INPUT_TOKEN
        slow = Slow(labels(10), tokens=ESTIMATE_TOKENS)
        judge = JevJudge(KEY, 3 * estimate + 1e-12, session=slow)
        result = cascade.run(db, Graph(db), GreyEmbedder(), judge, parallel=8)
        self.assertEqual(len(slow.calls), 3)
        self.assertTrue(result['budget_hit'])
        self.assertLessEqual(judge.spent_usd, judge.budget_usd)
        waiting = sum(1 for _tier, reason, _label in results(db).values() if reason == 'awaiting_judge')
        self.assertEqual(waiting, 9)
        # reserved in node order: the first three grey nodes get the budget, whatever the timing
        self.assertEqual(sorted(c[1]['state'] for c in slow.calls), ['capcut pro', 'fiverr app', 'g00'])

    def test_interrupt_keeps_answers_in_flight(self):
        class Stopped(Slow):
            def post(self, url, json=None, headers=None, timeout=None):
                if json['state'] == 'g01':
                    raise KeyboardInterrupt
                return super().post(url, json, headers, timeout)

        db = grey_graph(6)
        fake = Stopped(labels(6))
        with self.assertRaises(KeyboardInterrupt):
            cascade.run(db, Graph(db), GreyEmbedder(), JevJudge(KEY, 1.0, session=fake), parallel=8)
        judged = {t for (t,) in db.execute("SELECT term FROM mark WHERE name='jev'")}
        self.assertEqual(judged, {c[1]['state'] for c in fake.calls})
        self.assertGreaterEqual(len(judged), 5)

    def test_errors_mid_batch_keep_paid_answers(self):
        db = grey_graph(6)
        fake = Flaky(labels(6), {'g01': 500, 'g03': 'timeout'})
        result = cascade.run(
            db, Graph(db), GreyEmbedder(), JevJudge(KEY, 1.0, session=fake, sleep=lambda s: None), parallel=4
        )
        rows = results(db)
        self.assertEqual(rows['g01'], ('grey', 'awaiting_judge', None))
        self.assertEqual(rows['g03'], ('grey', 'awaiting_judge', None))
        self.assertEqual(result['judge_errors'], 2)
        self.assertEqual(result['judged'], 6)
        self.assertAlmostEqual(result['spent_usd'], 6 * 500 * PRICE_PER_INPUT_TOKEN)

    def test_errors_in_a_row_switch_the_judge_off(self):
        db = grey_graph(8)
        fake = Flaky({}, {f'g{i:02d}': 500 for i in range(8)} | {'capcut pro': 500, 'fiverr app': 500})
        result = cascade.run(
            db, Graph(db), GreyEmbedder(), JevJudge(KEY, 1.0, session=fake), max_judge_errors=3, parallel=2
        )
        self.assertTrue(result['judge_off'])
        self.assertEqual(len(fake.calls), 4)  # two waves of two; nothing is asked after the switch

    def test_near_duplicate_waits_for_the_answer_in_flight(self):
        # capcut pro and fiverr app are neighbours here: the second takes the first's answer.
        class Twins(FakeEmbedder):
            SIDE = {}

        db = grey_graph(0)
        fake = Slow({'capcut pro': 'yes', 'fiverr app': 'no'})
        result = cascade.run(db, Graph(db), Twins(), JevJudge(KEY, 1.0, session=fake), parallel=8)
        self.assertEqual([c[1]['state'] for c in fake.calls], ['capcut pro'])
        self.assertEqual(result['neighbour'], 1)
        self.assertEqual(results(db)['fiverr app'][:2], ('main', 'neighbour: capcut pro (1.000)'))


if __name__ == '__main__':
    unittest.main()
