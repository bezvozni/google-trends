"""Issue #80: the tier is a thin rule over marks (analyst/decide.py); the collector reads decision."""

import sqlite3
import unittest

from analyst import cascade, decide, marks
from analyst.graph import Graph
from analyst.judge import JevJudge
from analyst.schema import migrate, set_topic
from tests.analyst.test_cascade import KEY, FakeEmbedder, FakeJev, database

V = marks.jev_version(None)


def tiers_of(db, table):
    return dict(db.execute(f'SELECT term,tier FROM {table}'))


def facts_version(db, term):
    return db.execute("SELECT version FROM mark WHERE term=? AND name='jev'", (term,)).fetchone()[0]


class RuleTest(unittest.TestCase):
    def test_rule(self):
        def jev(label, version=V):
            return {'label': label, 'version': version}

        def rule(depth, embed, j=None, n=None):
            return decide.tier_of(depth, embed, j, n, 0.40, 0.70, V)

        self.assertEqual(rule(1, 0.1), ('main', 'depth'))
        self.assertEqual(rule(2, 0.75), ('main', 'embed>=0.7'))
        self.assertEqual(rule(2, 0.39), ('lower', 'embed<0.4'))
        self.assertEqual(rule(2, 0.55), ('grey', 'awaiting_jev'))
        self.assertEqual(rule(2, 0.55, jev('adjacent')), ('main', 'jev:adjacent'))
        self.assertEqual(rule(2, 0.95, jev('no')), ('lower', 'jev:no'), "Jev's answer wins over embeddings")
        self.assertEqual(rule(2, 0.55, None, jev('yes')), ('main', 'jev_neighbour:yes'))
        self.assertEqual(rule(2, 0.55, jev('yes', 'q1:-')), ('grey', 'awaiting_jev'), 'a stale answer does not decide')
        self.assertIsNone(rule(2, None))


class DecisionTest(unittest.TestCase):
    def test_decision_of_a_run(self):
        expected = {
            'ugc creator': 'main',
            'ugc content': 'main',
            'ugc jobs': 'main',
            'ugc portfolio': 'main',
            'ugc rates': 'main',
            'ugc examples': 'main',
            'lidl near me': 'lower',
        }
        for judge, judged in (
            (None, {'capcut pro': 'grey', 'fiverr app': 'grey'}),
            ('labels', {'capcut pro': 'main', 'fiverr app': 'lower'}),
        ):
            db = database()
            jev = JevJudge(KEY, 1.0, session=FakeJev({'capcut pro': 'adjacent', 'fiverr app': 'no'})) if judge else None
            result = cascade.run(db, Graph(db), FakeEmbedder(), jev)
            self.assertEqual(tiers_of(db, 'decision'), dict(expected, **judged))
            self.assertEqual(sum(result['decided'].values()), len(expected) + 2)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='verdict'").fetchone())

    def test_changed_description_puts_judged_nodes_back_to_grey_without_asking(self):
        db = database()
        cascade.run(
            db,
            Graph(db),
            FakeEmbedder(),
            JevJudge(KEY, 1.0, session=FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})),
        )
        set_topic(db, 'ugc creator', 'new text', 2.0)
        decide.run(db, Graph(db), 0.40, 0.70, 3.0)
        decided = tiers_of(db, 'decision')
        self.assertEqual(
            (decided['capcut pro'], decided['fiverr app'], decided['ugc examples']), ('grey', 'grey', 'main')
        )

    def test_run_without_a_key_keeps_answers_to_an_older_question(self):
        # Review of #84: #74 keeps old answers in force until a keyed run asks again.
        db = database()
        cascade.run(
            db,
            Graph(db),
            FakeEmbedder(),
            JevJudge(KEY, 1.0, session=FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})),
        )
        db.execute("UPDATE analyst_state SET value='1' WHERE key='judge_question'")
        db.execute("UPDATE mark SET version=? WHERE name LIKE 'jev%'", (marks.jev_version(None, 1),))
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        self.assertEqual(tiers_of(db, 'decision')['capcut pro'], 'main')
        fake = FakeJev({'capcut pro': 'no', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))  # a keyed run asks again
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(tiers_of(db, 'decision')['capcut pro'], 'lower')
        self.assertEqual(facts_version(db, 'capcut pro'), marks.jev_version(None))

    def test_a_new_rule_needs_no_new_measurements(self):
        db = database()
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        before = db.execute('SELECT count(*), max(at) FROM mark').fetchone()
        decide.run(db, Graph(db), 0.40, 0.61, 9.0)  # e.g. a lower main threshold
        self.assertEqual(tiers_of(db, 'decision')['capcut pro'], 'main')
        self.assertEqual(db.execute('SELECT count(*), max(at) FROM mark').fetchone(), before)

    def test_migration_starts_decision_from_the_old_table_once(self):
        from tests.analyst.test_marks import OLD_VERDICT

        db = sqlite3.connect(':memory:', isolation_level=None)
        db.execute(OLD_VERDICT)  # a database from before #80
        db.executemany(
            "INSERT INTO verdict(term,root,tier,reason,judged_at) VALUES(?,'r',?,?,1)",
            [('a', 'main', 'judge'), ('b', 'grey', 'awaiting_judge'), ('c', 'lower', 'embed_low')],
        )
        migrate(db)
        self.assertEqual(tiers_of(db, 'decision'), {'a': 'main', 'b': 'grey', 'c': 'lower'})
        db.execute('DELETE FROM decision')  # a decision run that legitimately wrote nothing
        migrate(db)  # the old table is gone: nothing to seed again
        self.assertEqual(tiers_of(db, 'decision'), {})

    def test_a_base_moved_before_drops_the_old_table_without_copying_it(self):
        # Review of #88: after #82/#84 verdict was a stale archive; a node moved to another root since then
        # must not come back from it.
        from tests.analyst.test_marks import OLD_VERDICT

        db = sqlite3.connect(':memory:', isolation_level=None)
        db.execute(OLD_VERDICT)
        db.execute(
            "INSERT INTO verdict(term,root,embed,tier,reason,judged_at) VALUES('moved','old "
            "root',0.9,'main','embed_high',1)"
        )
        migrate(db)
        db.execute('DELETE FROM decision')
        db.execute('DELETE FROM mark')  # as drop_stale left them after the move
        db.execute(OLD_VERDICT)  # the archive #82/#84 kept
        db.execute(
            "INSERT INTO verdict(term,root,embed,tier,reason,judged_at) VALUES('moved','old "
            "root',0.9,'main','embed_high',1)"
        )
        db.executemany("INSERT INTO analyst_state VALUES(?, 'x', 0)", [('marks_backfilled',), ('decision_seeded',)])
        migrate(db)
        self.assertEqual(tiers_of(db, 'decision'), {})
        self.assertEqual(db.execute('SELECT count(*) FROM mark').fetchone()[0], 0)
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='verdict'").fetchone())
        self.assertIsNone(
            db.execute("SELECT 1 FROM analyst_state WHERE key IN ('marks_backfilled','decision_seeded')").fetchone()
        )

    def test_migrate_command_moves_the_old_table_without_models(self):
        import contextlib
        import io
        import os
        import tempfile

        from analyst.__main__ import main
        from tests.analyst.test_marks import OLD_VERDICT

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'trends.sqlite')
            db = sqlite3.connect(path)
            db.execute(OLD_VERDICT)
            db.execute(
                "INSERT INTO verdict(term,root,embed,tier,reason,judged_at) VALUES('a','r',0.8,'main','embed_high',1)"
            )
            db.commit()
            db.close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(['migrate', '--db', path])
            self.assertIn('old table verdict moved and dropped', out.getvalue())
            db = sqlite3.connect(path)
            self.assertEqual(tiers_of(db, 'decision'), {'a': 'main'})
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='verdict'").fetchone())
            db.close()


if __name__ == '__main__':
    unittest.main()
