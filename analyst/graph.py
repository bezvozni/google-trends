"""Read-only view of the queue graph: roots, clouds and parent overlap.

Nodes come from ``query`` (filled by both sources, related queries and
autocomplete). The root of a node follows ``query.parent``. The cloud of a root
is its nodes at depth 1 (what Google returns for the root itself); the centroid
used for embeddings also includes the root. Depth 2 left the cloud in issue #52:
on the study copy it widened the grey zone and let off-topic meanings in.
"""

import collections


class Graph:
    def __init__(self, db):
        self.parent, self.depth = {}, {}
        for term, parent, depth in db.execute('SELECT term,parent,depth FROM query'):
            self.parent[term], self.depth[term] = parent, depth or 0
        self.root = {}
        for term in self.parent:
            self._find(term)
        self.cloud = collections.defaultdict(set)
        for term, depth in self.depth.items():
            if depth == 1:
                self.cloud[self.root[term]].add(term)
        self.children = collections.defaultdict(set)
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'related_edge' in tables:
            for parent, child in db.execute('SELECT parent,child FROM related_edge'):
                self.children[parent].add(child)

    def _find(self, term):
        path = []
        while term not in self.root:
            parent = self.parent.get(term)
            if parent is None or parent not in self.parent or len(path) > 100:
                self.root[term] = term
                break
            path.append(term)
            term = parent
        for node in path:
            self.root[node] = self.root[term]
        return self.root[term]

    def place(self, term, n=10):
        """(parent, up to n other queries under the same parent, sorted) or None for a root."""
        parent = self.parent.get(term)
        if parent is None:
            return None
        if not hasattr(self, '_under'):
            self._under = collections.defaultdict(list)
            for t, p in self.parent.items():
                self._under[p].append(t)
        return parent, sorted(t for t in self._under[parent] if t != term)[:n]

    def overlap(self, term):
        """Jaccard of the parent's related children with the root cloud, None if unknown."""
        parent = self.parent.get(term)
        children = self.children.get(parent)
        if not children:
            return None
        cloud = self.cloud[self.root[term]]
        return len(children & cloud) / len(children | cloud)
