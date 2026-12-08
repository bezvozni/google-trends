"""Issue #80: the analyst's facts go to the shared table ``mark``, apart from the tier."""

import json
import sqlite3
import unittest

from analyst import cascade, marks
from analyst.graph import Graph
from analyst.judge import JevJudge
from analyst.schema import SCHEMA, migrate, set_topic
from tests.analyst.test_cascade import KEY, FakeEmbedder, FakeJev, database
from tests.paths import ROOT
from trends.db import mark_store

# The analyst's table before #80 (facts and tier in one row), as on databases not yet migrated.
OLD_VERDICT = """CREATE TABLE verdict(term TEXT NOT NULL, root TEXT NOT NULL, overlap REAL, embed REAL,
    judge_label TEXT, judge_p REAL, tier TEXT NOT NULL, reason TEXT NOT NULL, judge TEXT, judged_at REAL NOT NULL,
    PRIMARY KEY(term, root))"""


def facts(db, name):
    return {term: row for (term, _root), row in mark_store.read(db, name).items()}


class MarksTest(unittest.TestCase):
    def test_a_run_leaves_its_facts_in_mark(self):
        db = database()
        fake = FakeJev({'capcut pro': 'adjacent', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake), now=lambda: 5.0)
        embed = facts(db, 'embed')
        self.assertEqual(set(embed), {t for (t,) in db.execute('SELECT term FROM query')})
        self.assertAlmostEqual(embed['capcut pro']['value'], 0.62, places=2)
        self.assertEqual(embed['capcut pro']['source'], 'fake')
        self.assertEqual(embed['capcut pro']['root'], 'ugc creator')
        jev = facts(db, 'jev')
        self.assertEqual(set(jev), {'capcut pro', 'fiverr app'})  # only Jev's own answers
        self.assertEqual((jev['capcut pro']['label'], jev['fiverr app']['label']), ('adjacent', 'no'))
        self.assertAlmostEqual(jev['capcut pro']['value'], 0.9)
        self.assertEqual(jev['capcut pro']['source'], 'jev-1.14.0')
        self.assertEqual(jev['capcut pro']['version'], marks.jev_version(None))
        self.assertEqual(jev['capcut pro']['at'], 5.0)
        self.assertIn('ugc examples', facts(db, 'overlap'))

    def test_query_mark_shows_a_query_with_its_facts_in_one_row(self):
        db = database()
        fake = FakeJev({'capcut pro': 'adjacent', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        mark_store.put(db, [('capcut pro', '', 'cpc', 2.5, None, None, 'dataforseo', 'serp-v1', 0)])
        db.row_factory = sqlite3.Row
        rows = {r['term']: r for r in db.execute('SELECT * FROM query_mark')}
        self.assertEqual(len(rows), len(facts(db, 'embed')), 'one row per query')
        row = rows['capcut pro']
        self.assertEqual((row['root'], row['jev'], row['cpc']), ('ugc creator', 'adjacent', 2.5))
        self.assertAlmostEqual(row['embed'], 0.62, places=2)
        self.assertIsNone(rows['lidl near me']['jev'])

    def test_waiting_and_errors_are_not_facts(self):
        db = database()
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        self.assertEqual(facts(db, 'jev'), {})
        self.assertIn('capcut pro', facts(db, 'embed'))

    def test_neighbour_answer_names_its_source(self):
        db = database()
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        row = (
            'fiverr app',
            'ugc creator',
            None,
            0.6,
            'yes',
            0.8,
            'main',
            'neighbour: capcut pro (0.971)',
            'jev-1.14.0',
            7.0,
        )
        [(_, _, name, value, label, detail, source, _, at)] = [
            m for m in marks.from_row(row, 'bge', None) if m[2].startswith('jev')
        ]
        self.assertEqual(
            (name, value, label, detail, source, at), ('jev_neighbour', 0.971, 'yes', 'capcut pro', 'jev-1.14.0', 7.0)
        )

    def test_changed_description_keeps_the_old_answer_as_a_stale_fact(self):
        db = database()
        set_topic(db, 'ugc creator', 'old text', 1.0)
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        set_topic(db, 'ugc creator', 'new text', 2.0)
        old = facts(db, 'jev')['capcut pro']
        self.assertEqual(old['label'], 'yes')  # still there,
        self.assertEqual(old['version'], marks.jev_version('old text'))
        self.assertNotEqual(old['version'], marks.jev_version('new text'))  # and recognisably stale
        fake.labels['capcut pro'] = 'no'
        cascade.run(db, Graph(db), FakeEmbedder(), JevJudge(KEY, 1.0, session=fake))
        new = facts(db, 'jev')['capcut pro']
        self.assertEqual((new['label'], new['version']), ('no', marks.jev_version('new text')))

    def test_moved_node_loses_its_root_bound_marks(self):
        db = database()
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        db.execute("INSERT INTO mark(term,root,name,value,at) VALUES('lidl near me','','cpc',1.5,0)")
        db.execute("DELETE FROM query WHERE term='lidl near me'")
        cascade.run(db, Graph(db), FakeEmbedder(), None)
        self.assertNotIn('lidl near me', facts(db, 'embed'))
        self.assertIn('lidl near me', facts(db, 'cpc'), 'root-free facts are not the analyst\'s to drop')


class BackfillTest(unittest.TestCase):
    def old_database(self):
        """A database as the analyst left it before #80: verdicts without marks."""
        db = sqlite3.connect(':memory:', isolation_level=None)
        db.executescript(SCHEMA)
        db.execute('DROP TABLE decision')
        db.execute(OLD_VERDICT)
        db.executemany(
            "INSERT INTO analyst_state VALUES(?,?,0)",
            [('open_tier', '1'), ('embedder', json.dumps('BAAI/bge-base-en-v1.5')), ('judge_question', '2')],
        )
        db.execute("INSERT INTO root_topic VALUES('ai video','demand around AI-made video',0)")
        db.executemany(
            'INSERT INTO verdict VALUES(?,?,?,?,?,?,?,?,?,?)',
            [
                ('ai video editor', 'ai video', 0.1, 0.81, None, None, 'main', 'embed_high', None, 10.0),
                ('hire ai video editor', 'ai video', None, 0.55, 'yes', 0.93, 'main', 'judge', 'jev-1.14.0', 11.0),
                (
                    'hire ai video editors',
                    'ai video',
                    None,
                    0.56,
                    'yes',
                    0.93,
                    'main',
                    'neighbour: hire ai video editor (0.982)',
                    'jev-1.14.0',
                    12.0,
                ),
                ('ai video detector', 'ai video', None, 0.45, None, None, 'grey', 'judge_error: HTTP 500', None, 13.0),
            ],
        )
        return db

    def test_old_table_becomes_marks_and_decisions_then_is_dropped(self):
        db = self.old_database()
        before = dict(db.execute('SELECT term,tier FROM verdict'))
        migrate(db)
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='verdict'").fetchone(), 'dropped')
        self.assertEqual(dict(db.execute('SELECT term,tier FROM decision')), before)  # same expansion
        embed = facts(db, 'embed')
        self.assertEqual(len(embed), 4)
        self.assertEqual(embed['ai video editor']['source'], 'BAAI/bge-base-en-v1.5')
        jev = facts(db, 'jev')
        self.assertEqual(set(jev), {'hire ai video editor'})
        self.assertEqual(
            (
                jev['hire ai video editor']['label'],
                jev['hire ai video editor']['value'],
                jev['hire ai video editor']['at'],
            ),
            ('yes', 0.93, 11.0),
        )
        self.assertEqual(jev['hire ai video editor']['version'], marks.jev_version('demand around AI-made video', '2'))
        near = facts(db, 'jev_neighbour')['hire ai video editors']
        self.assertEqual((near['detail'], near['value']), ('hire ai video editor', 0.982))
        count = db.execute('SELECT count(*) FROM mark').fetchone()[0]
        db.execute("UPDATE mark SET value=0.99 WHERE term='ai video editor' AND name='embed'")
        migrate(db)  # a second migration adds and changes nothing
        self.assertEqual(db.execute('SELECT count(*) FROM mark').fetchone()[0], count)
        self.assertEqual(facts(db, 'embed')['ai video editor']['value'], 0.99)

    def test_answers_without_a_stored_question_version_are_version_1(self):
        db = self.old_database()
        db.execute("DELETE FROM analyst_state WHERE key='judge_question'")
        migrate(db)
        self.assertEqual(
            facts(db, 'jev')['hire ai video editor']['version'], marks.jev_version('demand around AI-made video', 1)
        )
        self.assertNotEqual(
            marks.jev_version('demand around AI-made video', 1), marks.jev_version('demand around AI-made video')
        )

    def test_mark_store_is_standard_library_only(self):
        # The collector, the analyst and the SERP collectors all import it.
        text = (ROOT / 'trends' / 'db' / 'mark_store.py').read_text(encoding='utf-8')
        self.assertNotRegex(text, r'^\s*(from|import)\s+(?!sqlite3\b)\w+', 'mark_store imports only the stdlib')


if __name__ == '__main__':
    unittest.main()
