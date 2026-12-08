"""Cascade B offline: fake embeddings and a fake Jev server, no model, no network."""

import json
import sqlite3
import unittest

import numpy

from analyst import cascade
from analyst.graph import Graph
from analyst.judge import PRICE_PER_INPUT_TOKEN, JevJudge

KEY = 'sk-test-not-a-real-key-123'

# root -> cloud (depth 1), depth 2 and depth-3 nodes whose cosine to the centroid we choose
NODES = [
    ('ugc creator', None, 0),
    ('ugc content', 'ugc creator', 1),
    ('ugc jobs', 'ugc creator', 1),
    ('ugc portfolio', 'ugc content', 2),
    ('ugc rates', 'ugc jobs', 2),
    ('ugc examples', 'ugc portfolio', 3),  # close   -> main by embeddings
    ('capcut pro', 'ugc portfolio', 3),  # grey    -> judge
    ('lidl near me', 'ugc rates', 3),  # far     -> lower by embeddings
    ('fiverr app', 'ugc rates', 3),
]  # grey    -> judge


def database():
    db = sqlite3.connect(':memory:', isolation_level=None)
    db.execute('CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER, state TEXT)')
    db.executemany('INSERT INTO query VALUES(?,?,?,?)', [(t, p, d, 'pending') for t, p, d in NODES])
    db.execute(
        'CREATE TABLE related_edge(response_id INTEGER,parent TEXT,child TEXT,kind TEXT,rank INTEGER,value '
        'REAL,formatted TEXT)'
    )
    db.execute("INSERT INTO related_edge VALUES(1,'ugc portfolio','ugc content','trends_top',1,100,'100')")
    db.execute("INSERT INTO related_edge VALUES(1,'ugc portfolio','ugc examples','trends_top',2,50,'50')")
    return db


class FakeEmbedder:
    """Cloud terms sit on axis x; each test term gets the cosine it needs to x.

    SIDE puts a term's remainder on +y or -y, so two grey terms are not neighbours
    of each other unless a test wants them to be."""

    name = 'fake'
    COS = {'ugc examples': 0.9, 'capcut pro': 0.62, 'lidl near me': 0.3, 'fiverr app': 0.6}
    SIDE = {'fiverr app': -1}

    def encode(self, terms):
        out = []
        for t in terms:
            c = self.COS.get(t, 1.0)
            out.append([c, self.SIDE.get(t, 1) * (1 - c * c) ** 0.5])
        return numpy.array(out)


class Response:
    def __init__(self, status, data=None, headers=None):
        self.status_code, self._data, self.headers = status, data, headers or {}

    def json(self):
        return self._data


class FakeJev:
    """Stands in for requests.Session against /v1/systemone."""

    def __init__(self, labels, busy_first=0, tokens=500):
        self.labels, self.busy, self.tokens, self.calls = labels, busy_first, tokens, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, json, headers))
        if self.busy:
            self.busy -= 1
            return Response(429, headers={'retry-after': '0'})
        label = self.labels[json['state']]
        probs = {k: 0.05 for k in ('yes', 'adjacent', 'no')}
        probs[label] = 0.9
        return Response(
            200,
            {
                'model': 'jev-1.14.0',
                'usage': {'input_tokens': self.tokens, 'output_tokens': 3},
                'answers': {'topic': {'type': 'choice', 'choice': label, 'confidence': 0.9, 'probabilities': probs}},
            },
        )


def outcomes(db):
    """term -> (tier, reason, label, judge) in short words, read from decision and marks (#80)."""
    jev = {
        (t, r): (label, s) for t, r, label, s in db.execute("SELECT term,root,label,source FROM mark WHERE name='jev'")
    }
    near = {
        (t, r): (label, s, d, v)
        for t, r, label, s, d, v in db.execute(
            "SELECT term,root,label,source,detail,value FROM mark WHERE name='jev_neighbour'"
        )
    }
    out = {}
    for term, root, tier, rule in db.execute('SELECT term,root,tier,rule FROM decision'):
        why = rule.split(' ', 1)[1]
        label = judge = None
        if why.startswith('jev:'):
            reason, (label, judge) = 'judge', jev[(term, root)]
        elif why.startswith('jev_neighbour:'):
            label, judge, other, cosine = near[(term, root)]
            reason = f'neighbour: {other} ({cosine:.3f})'
        else:
            reason = {'depth': 'depth', 'awaiting_jev': 'awaiting_judge'}.get(why) or (
                'embed_high' if why.startswith('embed>=') else 'embed_low' if why.startswith('embed<') else why
            )
        out[term] = (tier, reason, label, judge)
    return out


def results(db):
    return {t: v[:3] for t, v in outcomes(db).items()}


class CascadeTest(unittest.TestCase):
    def test_zones(self):
        self.assertEqual(cascade.zone(0.39), 'lower')
        self.assertEqual(cascade.zone(0.40), 'grey')
        self.assertEqual(cascade.zone(0.699), 'grey')
        self.assertEqual(cascade.zone(0.70), 'main')

    def test_clear_cases_by_embeddings_grey_by_judge(self):
        db = database()
        fake = FakeJev({'capcut pro': 'adjacent', 'fiverr app': 'no'})
        judge = JevJudge(KEY, budget_usd=1.0, session=fake, sleep=lambda s: None)
        result = cascade.run(db, Graph(db), FakeEmbedder(), judge)
        v = results(db)
        self.assertEqual(v['ugc examples'], ('main', 'embed_high', None))
        self.assertEqual(v['lidl near me'], ('lower', 'embed_low', None))
        self.assertEqual(v['capcut pro'], ('main', 'judge', 'adjacent'))
        self.assertEqual(v['fiverr app'], ('lower', 'judge', 'no'))
        self.assertEqual(v['ugc content'][1], 'depth')
        self.assertEqual(sorted(c[1]['state'] for c in fake.calls), ['capcut pro', 'fiverr app'])
        self.assertEqual(result['judged'], 2)
        self.assertAlmostEqual(result['spent_usd'], 2 * 500 * PRICE_PER_INPUT_TOKEN)
        question = fake.calls[0][1]['questions']['topic']
        self.assertEqual(question['type'], 'choice')
        self.assertEqual(set(question['criteria']), {'yes', 'adjacent', 'no'})
        self.assertEqual(fake.calls[0][0], 'https://api.typesafe.ai/v1/systemone')

    def test_without_judge_grey_waits_and_is_retried_later(self):
        db = database()
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        v = results(db)
        self.assertEqual(v['capcut pro'], ('grey', 'awaiting_judge', None))
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'yes'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(results(db)['capcut pro'], ('main', 'judge', 'yes'))
        self.assertEqual(len(fake.calls), 2, 'only grey nodes are asked again')

    def test_budget_stops_spending(self):
        db = database()
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'yes'}, tokens=600)
        judge = JevJudge(KEY, budget_usd=(600 + 700) * PRICE_PER_INPUT_TOKEN - 1e-9, session=fake)
        result = cascade.run(db, Graph(db), FakeEmbedder(), judge)
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(result['budget_hit'])
        self.assertEqual(sum(1 for t, r, _label in results(db).values() if r == 'awaiting_judge'), 1)
        self.assertLessEqual(judge.spent_usd, judge.budget_usd)

    def test_busy_answers_are_retried_with_retry_after(self):
        db = database()
        slept = []
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'}, busy_first=2)
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake, sleep=slept.append))
        self.assertEqual(slept, [0.0, 0.0])
        self.assertEqual(results(db)['capcut pro'][0], 'main')

    def test_key_is_sent_only_in_the_header_and_never_stored(self):
        db = database()
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
        judge = JevJudge(KEY, 1.0, session=fake)
        cascade.run(db, Graph(db), FakeEmbedder(), judge)
        self.assertEqual(fake.calls[0][2]['Authorization'], 'Bearer ' + KEY)
        self.assertNotIn(KEY, json.dumps(fake.calls[0][1]))
        self.assertNotIn(KEY, repr(judge))
        dump = '\n'.join(db.iterdump())
        self.assertNotIn(KEY, dump)

    def test_overlap_is_recorded(self):
        db = database()
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        overlap = db.execute("SELECT value FROM mark WHERE term='ugc examples' AND name='overlap'").fetchone()[0]
        self.assertAlmostEqual(overlap, 1 / 3)  # {content} of {content, examples} | cloud {content, jobs}

    def test_missing_key_gives_no_judge(self):
        import os

        old = os.environ.pop('TYPESAFE_API_KEY', None)
        try:
            self.assertIsNone(JevJudge.from_environment(1.0))
        finally:
            if old is not None:
                os.environ['TYPESAFE_API_KEY'] = old


class Flaky(FakeJev):
    """A fake Jev that fails for chosen states: HTTP 500 or a timeout."""

    def __init__(self, labels, fail):
        super().__init__(labels)
        self.fail = fail

    def post(self, url, json=None, headers=None, timeout=None):
        mode = self.fail.get(json['state'])
        if mode == 'timeout':
            self.calls.append((url, json, headers))
            import requests

            raise requests.Timeout('read timed out')
        if mode == 500:
            self.calls.append((url, json, headers))
            return Response(500, {'detail': 'boom'})
        return super().post(url, json, headers, timeout)


def grey_graph(n):
    """A root with a cloud and n grey nodes at depth 3."""
    db = database()
    db.executemany(
        'INSERT INTO query VALUES(?,?,?,?)', [(f'g{i:02d}', 'ugc portfolio', 3, 'pending') for i in range(n)]
    )
    return db


class GreyEmbedder(FakeEmbedder):
    """Every grey term gets its own axis for the remainder: no two are neighbours."""

    COS = dict(FakeEmbedder.COS, **{f'g{i:02d}': 0.62 for i in range(10)})

    def encode(self, terms):
        axes = sorted(self.COS)
        out = numpy.zeros((len(terms), 1 + len(axes)))
        for row, t in zip(out, terms, strict=False):
            c = self.COS.get(t, 1.0)
            row[0] = c
            if t in self.COS:
                row[1 + axes.index(t)] = (1 - c * c) ** 0.5
        return out


class JudgeErrorTest(unittest.TestCase):
    def test_errors_mid_batch_keep_paid_answers_and_real_spending(self):
        db = grey_graph(6)
        labels = {f'g{i:02d}': 'yes' for i in range(6)}
        labels.update({'capcut pro': 'no', 'fiverr app': 'adjacent'})
        fake = Flaky(labels, {'g01': 500, 'g03': 'timeout'})
        judge = JevJudge(KEY, 1.0, session=fake, sleep=lambda s: None)
        result = cascade.run(db, Graph(db), GreyEmbedder(), judge, batch=256)
        rows = results(db)  # #80: an error is not a fact; the node stays grey and is asked again
        self.assertEqual(rows['g01'], ('grey', 'awaiting_judge', None))
        self.assertEqual(rows['g03'], ('grey', 'awaiting_judge', None))
        for ok in ('g00', 'g02', 'g04', 'g05'):
            self.assertEqual(rows[ok][:2], ('main', 'judge'))
        self.assertEqual(result['judge_errors'], 2)
        self.assertFalse(result['judge_off'])
        paid = result['judged'] * 500 * PRICE_PER_INPUT_TOKEN
        self.assertAlmostEqual(result['spent_usd'], paid)
        state = dict(db.execute('SELECT key,value FROM analyst_state'))
        self.assertAlmostEqual(json.loads(state['judge_spent_usd']), round(paid, 6))
        # the next run asks only the two failed nodes again
        again = FakeJev(labels)
        cascade.run(db, Graph(db), GreyEmbedder(), JevJudge(KEY, 1.0, session=again))
        self.assertEqual(sorted(c[1]['state'] for c in again.calls), ['g01', 'g03'])

    def test_consecutive_errors_switch_the_judge_off_cleanly(self):
        db = grey_graph(8)
        fake = Flaky({}, {f'g{i:02d}': 500 for i in range(8)} | {'capcut pro': 500, 'fiverr app': 500})
        result = cascade.run(db, Graph(db), GreyEmbedder(), JevJudge(KEY, 1.0, session=fake), max_judge_errors=3)
        self.assertTrue(result['judge_off'])
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(result['spent_usd'], 0)
        grey = db.execute("SELECT count(*) FROM decision WHERE tier='grey'").fetchone()[0]
        self.assertEqual(grey, 10)
        state = dict(db.execute('SELECT key,value FROM analyst_state'))
        self.assertEqual(json.loads(state['judge_switched_off']), True)

    def test_unexpected_failure_still_writes_what_was_paid(self):
        db = grey_graph(3)

        class Broken(FakeJev):
            def post(self, url, json=None, headers=None, timeout=None):
                if json['state'] == 'g02':
                    raise RuntimeError('bug')
                return super().post(url, json, headers, timeout)

        fake = Broken({'g00': 'yes', 'g01': 'no', 'capcut pro': 'yes', 'fiverr app': 'yes'})
        judge = JevJudge(KEY, 1.0, session=fake)
        with self.assertRaises(RuntimeError):
            cascade.run(db, Graph(db), GreyEmbedder(), judge)
        judged = db.execute("SELECT count(*) FROM mark WHERE name='jev'").fetchone()[0]
        self.assertEqual(judged, len(fake.calls))  # the failing call never reached the fake's log
        state = dict(db.execute('SELECT key,value FROM analyst_state'))
        self.assertGreater(json.loads(state['judge_spent_usd']), 0)


class TopicTest(unittest.TestCase):
    """Issue #52: a root's topic description goes into the Jev question."""

    DESC = 'UGC creators paid by brands to make marketing videos. Not University Grants Commission.'

    def test_question_carries_the_description(self):
        from analyst.judge import question

        q = question('ugc creator', ['ugc content'], self.DESC)['instructions']
        self.assertIn('research topic "ugc creator". The topic means: ' + self.DESC, q)
        self.assertIn('directly related to the topic: ugc content.', q)
        self.assertNotIn('The topic means', question('ugc creator', ['ugc content'])['instructions'])

    def test_run_sends_the_stored_description(self):
        from analyst.schema import set_topic

        db = database()
        set_topic(db, 'ugc creator', self.DESC, 1.0)
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(len(fake.calls), 2)
        for _, body, _ in fake.calls:
            self.assertIn('The topic means: ' + self.DESC, body['questions']['topic']['instructions'])

    def test_changed_description_asks_judged_nodes_again(self):
        from analyst.schema import set_topic

        db = database()
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(set_topic(db, 'ugc creator', self.DESC, 2.0), 2)  # both judge answers stale
        self.assertEqual(set_topic(db, 'ugc creator', self.DESC, 3.0), 0)  # same text: nothing to redo
        kept = results(db)
        self.assertEqual(kept['capcut pro'], ('grey', 'awaiting_judge', None))  # #80: waits at once
        self.assertEqual(kept['ugc examples'][1], 'embed_high')  # embeddings do not depend on it
        fake.labels['capcut pro'] = 'no'
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(results(db)['capcut pro'], ('lower', 'judge', 'no'))
        self.assertIn(self.DESC, fake.calls[-1][1]['questions']['topic']['instructions'])

    def test_description_changed_during_a_run_is_not_overwritten(self):
        from analyst.schema import set_topic

        db = database()
        set_topic(db, 'ugc creator', 'old text', 1.0)

        class ChangesTopic(FakeJev):
            def post(self, url, json=None, headers=None, timeout=None):
                if len(self.calls) == 0:  # `analyst topic` runs while the hourly run waits for Jev
                    set_topic(db, 'ugc creator', 'new text', 2.0)
                return super().post(url, json, headers, timeout)

        fake = ChangesTopic({'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(len(fake.calls), 2)
        kept = results(db)  # #80: answered under the old text, so stale at once: they wait
        self.assertEqual(kept['capcut pro'], ('grey', 'awaiting_judge', None))
        self.assertEqual(kept['fiverr app'], ('grey', 'awaiting_judge', None))
        self.assertEqual(kept['ugc examples'][1], 'embed_high')
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(results(db)['capcut pro'], ('main', 'judge', 'yes'))
        self.assertIn('The topic means: new text', fake.calls[-1][1]['questions']['topic']['instructions'])

    def test_cloud_is_depth_one(self):
        g = Graph(database())
        self.assertEqual(g.cloud['ugc creator'], {'ugc content', 'ugc jobs'})

    def test_command_line(self):
        import contextlib
        import io
        import os
        import tempfile

        from analyst.__main__ import main
        from analyst.schema import topics

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'q.sqlite')
            disk = sqlite3.connect(path)
            disk.execute('CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER, state TEXT)')
            disk.execute("INSERT INTO query VALUES('ai video',NULL,0,'pending')")
            disk.commit()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(['topic', '--db', path, 'ai video', '  demand around\nAI-made video  '])
                main(['topic', '--db', path, 'ai video'])
                main(['topic', '--db', path, 'buy proxy', 'proxy servers'])
            self.assertEqual(topics(disk), {'ai video': 'demand around AI-made video', 'buy proxy': 'proxy servers'})
            lines = out.getvalue().splitlines()
            self.assertIn("topic of 'ai video' saved; 0 judge answers", lines[0])
            self.assertEqual(lines[1], 'demand around AI-made video')
            self.assertIn('(no such root in the queue yet)', lines[2])
            disk.close()
            # showing reads only: no file is created, no table added
            missing = os.path.join(tmp, 'none.sqlite')
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                main(['topic', '--db', missing, 'ai video'])
            self.assertFalse(os.path.exists(missing))
            bare = os.path.join(tmp, 'bare.sqlite')
            sqlite3.connect(bare).close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(['topic', '--db', bare, 'ai video'])
            self.assertEqual(out.getvalue().strip(), '(no description)')
            check = sqlite3.connect(bare)
            self.assertEqual(check.execute("SELECT count(*) FROM sqlite_master").fetchone()[0], 0)
            check.close()


if __name__ == '__main__':
    unittest.main()
