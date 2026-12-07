"""analyst/experiments bench (issue #55): metrics, cascade and the fixed eval sets, offline, no models."""
import csv
import tempfile
import unittest
from pathlib import Path

from analyst.experiments import bench
from analyst.experiments.candidates import jaccard, jev_saved, saved_labels

ROWS = [{'term': 'ugc rates', 'root': 'ugc creator', 'label': 'yes'},
        {'term': 'ugc jobs remote', 'root': 'ugc creator', 'label': 'adjacent'},
        {'term': 'ugc net exam', 'root': 'ugc creator', 'label': 'no'},
        {'term': 'lidl near me', 'root': 'ugc creator', 'label': 'no'}]
CTX = {'clouds': {'ugc creator': ['ugc creator jobs', 'ugc rates 2025']}, 'topics': {}}


class Fixed:
    """A label candidate with given answers."""
    name = 'fixed'

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def judge(self, term, root, topic=None):
        self.calls.append(term)
        return self.answers[term], 0.9


class Scores:
    kind, name = 'score', 'scores'
    S = {'ugc rates': 0.9, 'ugc jobs remote': 0.6, 'ugc net exam': 0.65, 'lidl near me': 0.2}

    def judge(self, term, root, topic=None):
        return None, self.S[term]


class BenchTest(unittest.TestCase):
    def test_label_metrics_and_abstain(self):
        cand = Fixed({'ugc rates': 'yes', 'ugc jobs remote': 'no', 'ugc net exam': 'adjacent', 'lidl near me': None})
        _, s = bench.run(cand, ROWS, CTX)
        self.assertEqual((s['n'], s['keep'], s['abstain']), (4, 2, 1))
        self.assertEqual((s['found'], s['lost'], s['extra']), (1, 1, 1))
        self.assertAlmostEqual(s['agreement'], 1 / 3)

    def test_score_metrics(self):
        _, s = bench.run(Scores(), ROWS, CTX)
        self.assertAlmostEqual(s['auc'], 0.75)
        self.assertAlmostEqual(s['best_acc'], 0.75)
        self.assertAlmostEqual(s['lo_1lost'], 0.9)        # at most one needed node below lo
        self.assertAlmostEqual(s['hi_1extra'], 0.2, places=6)

    def test_cascade_asks_the_candidate_only_in_the_grey_zone(self):
        cand = Fixed({'ugc jobs remote': 'adjacent', 'ugc net exam': 'no'})
        records, s = bench.run(cand, ROWS, CTX, cascade=(0.55, 0.70), scorer=Scores())
        self.assertEqual(sorted(cand.calls), ['ugc jobs remote', 'ugc net exam'])
        self.assertEqual([r['how'] for r in records], ['scorer_high', 'candidate', 'candidate', 'scorer_low'])
        self.assertEqual((s['cascade_lost'], s['cascade_extra'], s['cascade_grey_share']), (0, 0, 0.5))

    def test_results_row_is_appended(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'RESULTS.csv'
            bench.append_result({'candidate': 'a', 'agreement': 0.912345, 'ignored': 1}, path)
            bench.append_result({'candidate': 'b'}, path)
            rows = list(csv.DictReader(open(path, encoding='utf-8')))
            self.assertEqual([r['candidate'] for r in rows], ['a', 'b'])
            self.assertEqual(rows[0]['agreement'], '0.9123')

    def test_jaccard_and_saved_jev(self):
        j = jaccard.make()
        j.prepare([(r['term'], r['root'], None) for r in ROWS], CTX)
        self.assertAlmostEqual(j.judge('ugc rates', 'ugc creator')[1], 2 / 3)
        self.assertEqual(j.judge('lidl near me', 'ugc creator')[1], 0.0)
        row = bench.load_eval('old_roots_v1')[0]
        replay = jev_saved.make()
        replay.prepare([], bench.context('v1', 'old_roots_v1'))
        self.assertEqual(replay.judge(row['term'], row['root'])[0], row['label'])

    def test_labels_come_only_from_the_eval_being_run(self):
        ctx = bench.context('v1', 'old_roots_v1')
        self.assertEqual(len(ctx['labels']), 1000)
        self.assertFalse(any(root == 'ai video' for _, root in ctx['labels']))
        self.assertEqual(bench.context('v1')['labels'], {})


class EvalSetTest(unittest.TestCase):
    """The eval sets are fixed: only query texts, roots and labels; changing one means a new version."""
    def test_eval_files(self):
        for name, n in (('old_roots_v1', 1000), ('ai_video_v1', 734)):
            rows = bench.load_eval(name)
            self.assertEqual(len(rows), n, name)
            self.assertEqual(set(rows[0]), {'term', 'root', 'label', 'subset'})
            self.assertEqual(len({(r['term'], r['root']) for r in rows}), n)
            self.assertLessEqual({r['label'] for r in rows}, {'yes', 'adjacent', 'no'})
        self.assertEqual(len(bench.load_eval('old_roots_v1', 'bench300')), 300)
        ctx = bench.context()
        self.assertEqual(len(ctx['clouds']), 7)
        self.assertIn('ai video', ctx['topics'])
        self.assertEqual(len(saved_labels()), 1734)
        self.assertEqual(len(saved_labels('ai_video_v1.csv')), 734)


if __name__ == '__main__':
    unittest.main()
