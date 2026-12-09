"""Roots come from data/queue/seeds.txt (#57); none built in, and a removed root stops (#102)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trends.collector import queue_worker as q
from trends.db import branch_policy


class SeedsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        patcher = patch.object(q, 'STATE', self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = q.connect(self.state / 't.sqlite')
        self.addCleanup(self.db.close)

    def write(self, text):
        (self.state / 'seeds.txt').write_text(text, encoding='utf-8')

    def apply(self):
        with q.write(self.db):
            return q.apply_seeds(self.db, q.seeds())

    def roots(self):
        return sorted(t for t, in self.db.execute('SELECT term FROM branch_root'))

    def test_the_file_is_read_with_comments_and_a_bom(self):
        self.assertIsNone(q.seeds())
        (self.state / 'seeds.txt').write_text('﻿# new collection\nAI Video\n\n  ai video  # same root\n',
                                              encoding='utf-8')
        self.assertEqual(q.seeds(), ['AI Video', 'ai video'])
        self.assertEqual(self.apply(), (['ai video'], []))
        self.assertEqual(self.roots(), ['ai video'])

    def test_no_file_and_no_roots_stops_with_a_clear_error(self):
        with self.assertRaises(q.NoRoots) as stop:
            self.apply()
        self.assertIn('seeds.txt', str(stop.exception))
        self.assertFalse(q.SEEDS_APPLIED in dict(self.db.execute('SELECT key, value FROM setting')))
        self.assertEqual(self.db.execute('SELECT count(*) FROM query').fetchone()[0], 0)

    def test_no_file_keeps_the_roots_in_the_database_and_adds_none(self):
        self.write('ai video\n')
        self.apply()
        (self.state / 'seeds.txt').unlink()
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.roots(), ['ai video'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM query').fetchone()[0], 1)

    def test_a_root_taken_out_of_the_file_is_no_longer_expanded(self):
        self.write('ai video\nugc ads\n')
        self.apply()
        with self.db:
            q.enqueue(self.db, ['ugc ads creator'], 'ugc ads', 1)
            q.enqueue(self.db, ['ai video editor'], 'ai video', 1)
        self.write('ai video\n')
        self.assertEqual(self.apply(), ([], ['ugc ads']))
        self.assertEqual(self.roots(), ['ai video'])
        self.assertEqual(set(branch_policy.reachable(self.db)), {'ai video', 'ai video editor'})
        # Its collected queries stay in the database.
        self.assertEqual(self.db.execute("SELECT count(*) FROM query WHERE term LIKE 'ugc%'").fetchone()[0], 2)
        # Back in the file, it is a root again.
        self.write('ai video\nugc ads\n')
        self.apply()
        self.assertEqual(self.roots(), ['ai video', 'ugc ads'])

    def test_roots_added_by_the_panel_are_not_the_files(self):
        self.write('ai video\n')
        self.apply()
        with self.db:
            q.enqueue(self.db, ['manual root'])
        self.write('ai video\n# nothing else\n')
        self.apply()
        self.assertEqual(self.roots(), ['ai video', 'manual root'])

    def test_a_query_named_in_the_file_becomes_a_root(self):
        self.write('ai video\n')
        self.apply()
        with self.db:
            q.enqueue(self.db, ['ai video editor'], 'ai video', 1)
        self.write('ai video\nai video editor\n')
        self.apply()
        self.assertEqual(self.roots(), ['ai video', 'ai video editor'])
        self.assertEqual(tuple(self.db.execute("SELECT parent, depth FROM query WHERE term='ai video editor'")
                               .fetchone()), (None, 0))

    def test_the_worker_without_roots_exits_with_the_message(self):
        with patch('sys.argv', ['queue_worker']), patch.object(q.time, 'sleep', side_effect=AssertionError):
            with self.assertRaises(SystemExit) as stop:
                q.main()
        self.assertIn('seeds.txt', str(stop.exception.code))
        # The supervisor drops stderr: the reason is in the worker's log.
        for handler in list(q._log.handlers):
            q._log.removeHandler(handler)
            handler.close()
        self.assertIn('No roots: create', (self.state / 'worker.log').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
