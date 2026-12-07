"""Issue #54 offline: stored node vectors and a judged neighbour's answer, with fake vectors."""
import contextlib
import io
import os
import sqlite3
import tempfile
import unittest

import numpy

from analyst import cascade, neighbours
from analyst.graph import Graph
from analyst.judge import JevJudge
from analyst.schema import migrate, set_topic
from tests.analyst.test_cascade import KEY, FakeJev, database


class Vectors:
    """Cloud terms on axis x; each grey term at cosine 0.62 to x with its remainder
    in the y-z plane at a chosen angle, so cosines between grey terms are exact."""
    name = 'fake-3d'

    def __init__(self, **angles):
        self.angle = {'capcut pro': 0.0, 'fiverr app': 3.0} | {k.replace('_', ' '): v for k, v in angles.items()}
        self.encoded = []

    def encode(self, terms):
        self.encoded += list(terms)
        out = []
        s = (1 - 0.62 ** 2) ** 0.5
        for t in terms:
            a = self.angle.get(t)
            out.append([1.0, 0.0, 0.0] if a is None else [0.62, s * numpy.cos(a), s * numpy.sin(a)])
        return numpy.array(out)


def grey_db(*terms):
    db = database()
    db.executemany('INSERT INTO query VALUES(?,?,?,?)', [(t, 'ugc portfolio', 3, 'pending') for t in terms])
    return db


def rows(db):
    return {t: (tier, reason, label, judge) for t, tier, reason, label, judge in
            db.execute('SELECT term,tier,reason,judge_label,judge FROM verdict')}


def angle_for(similarity):
    """Angle in the y-z plane that gives this cosine between two grey terms."""
    s2 = 1 - 0.62 ** 2
    return float(numpy.arccos((similarity - 0.62 ** 2) / s2))


class NeighbourTest(unittest.TestCase):
    def test_close_node_takes_the_judged_answer_and_names_it(self):
        # 'capcut pro' is judged first (sorted order), 'capcut pro app' sits at 0.97 to it.
        db = grey_db('capcut pro app')
        fake = FakeJev({'capcut pro': 'adjacent', 'fiverr app': 'no'})
        result = cascade.run(db, Graph(db), Vectors(capcut_pro_app=angle_for(0.97)), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(sorted(c[1]['state'] for c in fake.calls), ['capcut pro', 'fiverr app'])
        tier, reason, label, judge = rows(db)['capcut pro app']
        self.assertEqual((tier, label, judge), ('main', 'adjacent', 'jev-1.14.0'))
        self.assertEqual(reason, 'neighbour: capcut pro (0.970)')
        self.assertEqual(result['neighbour'], 1)

    def test_below_the_threshold_the_judge_is_asked(self):
        db = grey_db('capcut pro app')
        fake = FakeJev({'capcut pro': 'yes', 'capcut pro app': 'no', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), Vectors(capcut_pro_app=angle_for(0.94)), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(rows(db)['capcut pro app'][:3], ('lower', 'judge', 'no'))

    def test_no_chains_through_a_neighbour(self):
        # a -> b at 0.97 (b takes a's answer); c is 0.97 to b but only ~0.88 to a: c must ask the judge.
        step = angle_for(0.97)
        db = grey_db('a1', 'a2', 'a3')
        fake = FakeJev({'a1': 'yes', 'a3': 'no', 'capcut pro': 'yes', 'fiverr app': 'no'})
        vectors = Vectors(a1=1.0, a2=1.0 + step, a3=1.0 + 2 * step)
        cascade.run(db, Graph(db), vectors, JevJudge(KEY, 1.0, session=fake))
        got = rows(db)
        self.assertEqual(got['a2'][1], 'neighbour: a1 (0.970)')
        self.assertEqual(got['a3'][:3], ('lower', 'judge', 'no'))
        self.assertIn('a3', [c[1]['state'] for c in fake.calls])

    def test_neighbour_answer_is_used_without_a_judge_and_across_runs(self):
        db = grey_db()
        cascade.run(db, Graph(db), Vectors(), JevJudge(KEY, 1.0, session=FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})))
        db.execute("INSERT INTO query VALUES('capcut pro free','ugc portfolio',3,'pending')")
        vectors = Vectors(capcut_pro_free=angle_for(0.99))
        cascade.run(db, Graph(db), vectors, None)
        self.assertEqual(rows(db)['capcut pro free'][:2], ('main', 'neighbour: capcut pro (0.990)'))
        # stored vectors are reused: only the new node was encoded
        self.assertEqual(vectors.encoded, ['capcut pro free'])

    def test_only_the_same_root_counts(self):
        db = grey_db()
        db.executemany('INSERT INTO query VALUES(?,?,?,?)', [('vpn', None, 0, 'pending'), ('vpn app', 'vpn', 1, 'pending'),
                                                             ('vpn deal', 'vpn app', 2, 'pending'),
                                                             ('capcut vpn', 'vpn deal', 3, 'pending')])
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no', 'capcut vpn': 'no', 'vpn deal': 'no'})
        cascade.run(db, Graph(db), Vectors(capcut_vpn=0.0, vpn_deal=1.5), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(rows(db)['capcut vpn'][:3], ('lower', 'judge', 'no'))

    def test_changed_description_forgets_neighbour_answers_too(self):
        db = grey_db('capcut pro app')
        fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
        cascade.run(db, Graph(db), Vectors(capcut_pro_app=angle_for(0.97)), JevJudge(KEY, 1.0, session=fake))
        self.assertEqual(set_topic(db, 'ugc creator', 'new meaning', 1.0), 3)
        self.assertNotIn('capcut pro app', rows(db))

    def test_answers_given_before_vectors_were_stored_are_neighbours_too(self):
        db = grey_db()
        cascade.run(db, Graph(db), Vectors(), JevJudge(KEY, 1.0, session=FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})))
        db.execute('DELETE FROM node_vector')          # as after a run of the analyst before #54
        db.execute("INSERT INTO query VALUES('capcut pro free','ugc portfolio',3,'pending')")
        vectors = Vectors(capcut_pro_free=angle_for(0.99))
        cascade.run(db, Graph(db), vectors, None)
        self.assertEqual(rows(db)['capcut pro free'][:2], ('main', 'neighbour: capcut pro (0.990)'))
        self.assertIn('capcut pro', vectors.encoded)
        self.assertEqual(db.execute("SELECT count(*) FROM node_vector WHERE term='capcut pro'").fetchone()[0], 1)

    def test_vectors_are_float16_and_another_model_is_encoded_again(self):
        db = grey_db()
        migrate(db)
        first = Vectors()
        neighbours.encode(db, first, ['capcut pro'], first.name)
        blob, model = db.execute('SELECT vector,model FROM node_vector').fetchone()
        self.assertEqual((len(blob), model), (3 * 2, 'fake-3d'))
        other = Vectors()
        other.name = 'fake-other'
        neighbours.encode(db, other, ['capcut pro'], other.name)
        self.assertEqual(other.encoded, ['capcut pro'])


class SimilarCommandTest(unittest.TestCase):
    def test_lists_closest_nodes_read_only(self):
        from analyst.__main__ import main, similar
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'q.sqlite')
            disk = sqlite3.connect(path, isolation_level=None)
            for line in database().iterdump():
                if not line.startswith(('BEGIN', 'COMMIT')):
                    disk.execute(line)
            disk.execute("INSERT INTO query VALUES('capcut pro app','ugc portfolio',3,'pending')")
            fake = FakeJev({'capcut pro': 'yes', 'fiverr app': 'no'})
            cascade.run(disk, Graph(disk), Vectors(capcut_pro_app=angle_for(0.97)), JevJudge(KEY, 1.0, session=fake))
            disk.close()
            before = os.path.getmtime(path)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(['similar', '--db', path, '--top', '3', 'capcut pro'])
            lines = [l.split('\t') for l in out.getvalue().splitlines()]
            self.assertEqual([l[1] for l in lines[:2]], ['capcut pro', 'capcut pro app'])
            self.assertEqual(lines[0][0], '1.000')
            self.assertEqual(lines[1][2:4], ['ugc creator', 'main'])
            # a query that is not a node is encoded by the given embedder
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                similar(['--db', path, '--top', '1', 'capcut pro free'], embedder=Vectors(capcut_pro_free=0.0))
            self.assertTrue(out.getvalue().startswith('1.000\tcapcut pro\t'))
            self.assertEqual(os.path.getmtime(path), before)
            bare = os.path.join(tmp, 'bare.sqlite')
            sqlite3.connect(bare).close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(['similar', '--db', bare, 'x'])
            self.assertIn('no node vectors yet', out.getvalue())


if __name__ == '__main__':
    unittest.main()
