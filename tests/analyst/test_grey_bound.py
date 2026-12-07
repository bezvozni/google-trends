"""Issue #67: a lower bound that does not drop fresh tools, and the query's place in the Jev question."""
import unittest

from analyst import cascade
from analyst.graph import Graph
from analyst.judge import JevJudge, question
from tests.analyst.test_cascade import KEY, FakeEmbedder, FakeJev, database, verdicts


class Near(FakeEmbedder):
    """'capcut pro' sits where capcut sat for «ai video»: 0.545, under the old bound 0.55."""
    COS = dict(FakeEmbedder.COS, **{'capcut pro': 0.545})


class GreyBoundTest(unittest.TestCase):
    def test_bound_is_below_the_fresh_tools(self):
        self.assertLessEqual(cascade.LO, 0.40)
        self.assertEqual(cascade.zone(0.517), 'grey')     # dreamina
        self.assertEqual(cascade.zone(0.30), 'lower')     # lidl near me and the like

    def test_old_embed_low_verdicts_are_asked_again(self):
        db = database()
        cascade.run(db, Graph(db), Near(), None, lo=0.55)            # as before #67
        self.assertEqual(verdicts(db)['capcut pro'], ('lower', 'embed_low', None))
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), Near(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(verdicts(db)['capcut pro'], ('main', 'judge', 'yes'))
        self.assertEqual(verdicts(db)['lidl near me'], ('lower', 'embed_low', None))   # 0.3: still lower
        asked = [c[1]['state'] for c in fake.calls]
        self.assertIn('capcut pro', asked)
        self.assertNotIn('lidl near me', asked)

    def test_embed_high_verdicts_under_a_raised_upper_bound_are_asked_again(self):
        db = database()
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        self.assertEqual(verdicts(db)['ugc examples'][1], 'embed_high')      # 0.9
        fake = FakeJev({'ugc examples': 'no', 'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake), hi=0.95)
        self.assertEqual(verdicts(db)['ugc examples'], ('lower', 'judge', 'no'))

    def test_question_names_parent_and_siblings(self):
        q = question('ai video', ['ai video generator'], 'AI-made video.', ('google ai', ['google ai studio', 'google gemini']))
        self.assertTrue(q['instructions'].endswith(
            'Google showed this query as related to "google ai", together with: google ai studio, google gemini.'))
        self.assertNotIn('Google showed', question('ai video', ['x'])['instructions'])
        self.assertTrue(question('ai video', ['x'], None, ('google ai', []))['instructions'].endswith('related to "google ai".'))

    def test_run_sends_the_place_of_each_node(self):
        db = database()
        g = Graph(db)
        self.assertEqual(g.place('capcut pro'), ('ugc portfolio', ['ugc examples']))
        self.assertIsNone(g.place('ugc creator'))
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, g, FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        sent = {c[1]['state']: c[1]['questions']['topic']['instructions'] for c in fake.calls}
        self.assertIn('related to "ugc portfolio", together with: ugc examples.', sent['capcut pro'])
        self.assertIn('related to "ugc rates", together with: lidl near me.', sent['fiverr app'])


    def test_answers_to_an_older_question_are_asked_again(self):
        from analyst import judge as J
        db = database()
        fake = FakeJev({'capcut pro': 'no', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(len(fake.calls), 2, 'same question: asked once')
        db.execute("UPDATE analyst_state SET value='1' WHERE key='judge_question'")   # a base judged before #67
        fake.labels['capcut pro'] = 'yes'
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual(verdicts(db)['capcut pro'], ('main', 'judge', 'yes'))
        self.assertEqual(verdicts(db)['ugc examples'][1], 'embed_high')
        self.assertEqual(db.execute("SELECT value FROM analyst_state WHERE key='judge_question'").fetchone()[0],
                         str(J.QUESTION_VERSION))


if __name__ == '__main__':
    unittest.main()
