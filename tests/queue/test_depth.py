"""Issue #72: a node's depth is its shortest path from a root, not the first one found."""

import tempfile
import unittest
from pathlib import Path

from trends.collector import queue_worker as q


class ShortestDepthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=q.ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.db = q.connect(Path(self.tmp.name) / 'test.sqlite')
        self.addCleanup(self.db.close)
        with self.db:
            q.enqueue(self.db, ['root'])
            q.enqueue(self.db, ['a'], 'root', 1)
            q.enqueue(self.db, ['b'], 'a', 2)
            q.enqueue(self.db, ['deep'], 'b', 3)
            q.enqueue(self.db, ['leaf'], 'deep', 4)

    def node(self, term):
        return tuple(self.db.execute('SELECT parent, depth FROM query WHERE term=?', (term,)).fetchone())

    def test_shorter_path_moves_the_node_and_its_descendants_up(self):
        with self.db:
            added = q.enqueue(self.db, ['deep'], 'root', 1)
        self.assertEqual(added, [])
        self.assertEqual(self.node('deep'), ('root', 1))
        self.assertEqual(self.node('leaf'), ('deep', 2))
        self.assertEqual(self.node('b'), ('a', 2))

    def test_longer_or_equal_path_changes_nothing(self):
        with self.db:
            q.enqueue(self.db, ['deep'], 'leaf', 5)
            q.enqueue(self.db, ['deep'], 'a', 3)
        self.assertEqual(self.node('deep'), ('b', 3))
        self.assertEqual(self.node('leaf'), ('deep', 4))

    def test_a_node_added_as_root_gets_depth_zero(self):
        with self.db:
            q.enqueue(self.db, ['b'])
        self.assertEqual(self.node('b'), (None, 0))
        self.assertEqual(self.node('deep'), ('b', 1))
        self.assertEqual(self.node('leaf'), ('deep', 2))

    def test_cycle_terminates(self):
        with self.db:
            q.enqueue(self.db, ['root'], 'leaf', 5)  # Google suggests the root back
            q.enqueue(self.db, ['b'], 'root', 1)
        self.assertEqual(self.node('root'), (None, 0))
        self.assertEqual(self.node('b'), ('root', 1))
        self.assertEqual(self.node('deep'), ('b', 2))


if __name__ == '__main__':
    unittest.main()
