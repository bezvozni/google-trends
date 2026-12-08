"""Node vectors and near-duplicate neighbours (issue #54).

Each node's embedding is kept in ``node_vector`` (unit length, float16 BLOB), so a
later run does not encode it again and ``python -m analyst similar`` can look up
close nodes. Before the judge is asked about a grey node, the cascade looks for a
node of the same root that the judge itself answered (mark ``jev``) with
cosine >= NEIGHBOUR and takes that answer. Verdicts taken from a neighbour are
never used as neighbours again: chains drift into groups of hundreds of
different queries.
"""

import numpy

from .embed import unit

NEIGHBOUR = 0.95
KEEP = ('yes', 'adjacent')
DTYPE = numpy.float16


def load(db, terms, model):
    """term -> unit vector for terms stored under this embedding model."""
    out = {}
    terms = list(terms)
    for start in range(0, len(terms), 500):
        chunk = terms[start : start + 500]
        marks = ','.join('?' * len(chunk))
        for term, blob in db.execute(
            f'SELECT term,vector FROM node_vector WHERE model=? AND term IN ({marks})', [model] + chunk
        ):
            out[term] = numpy.frombuffer(blob, dtype=DTYPE).astype(numpy.float32)
    return out


def encode(db, embedder, terms, model):
    """Unit vectors for terms: stored ones are reused, the rest are encoded and stored."""
    vectors = load(db, terms, model)
    missing = [t for t in terms if t not in vectors]
    if missing:
        fresh = [unit(numpy.asarray(v, dtype=numpy.float32)) for v in numpy.asarray(embedder.encode(missing))]
        db.execute('BEGIN IMMEDIATE')
        try:
            db.executemany(
                'INSERT OR REPLACE INTO node_vector VALUES(?,?,?)',
                [(t, model, v.astype(DTYPE).tobytes()) for t, v in zip(missing, fresh, strict=False)],
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        vectors.update(zip(missing, (v.astype(DTYPE).astype(numpy.float32) for v in fresh), strict=False))
    return [vectors[t] for t in terms]


class Index:
    """Judge answers of one run's roots that a near-duplicate may reuse."""

    def __init__(self, threshold=NEIGHBOUR):
        self.threshold = threshold
        self.answers = {}  # root -> list of (term, label, prob, judge)
        self.vectors = {}  # root -> list of unit vectors, same order
        self.matrix = {}  # root -> stacked vectors, rebuilt after an add

    def fill(self, db, roots, model, embedder):
        """All current Jev answers of these roots (marks ``jev``, #80); answers given before vectors were stored
        (or under another embedding model) get their vector encoded now."""
        from .marks import jev_version
        from .schema import answered_question, topics

        question, described = answered_question(db), topics(db)
        rows = [
            (t, r, label, p, judge)
            for t, r, label, p, judge, version in db.execute(
                "SELECT term,root,label,value,source,version FROM mark WHERE name='jev'"
            )
            if r in roots and version == jev_version(described.get(r), question)
        ]
        terms = sorted({r[0] for r in rows})
        vectors = dict(zip(terms, encode(db, embedder, terms, model), strict=False)) if terms else {}
        for term, root, label, prob, judge in rows:
            self.add(root, term, vectors[term], label, prob, judge)

    def add(self, root, term, vector, label, prob, judge):
        """Only answers that keep a node (yes, adjacent) are passed on: a near-duplicate of a
        «no» is asked itself, since a lost query costs more than some noise (#67)."""
        if label not in KEEP:
            return
        self.answers.setdefault(root, []).append((term, label, prob, judge))
        self.vectors.setdefault(root, []).append(unit(numpy.asarray(vector, dtype=numpy.float32)))
        self.matrix.pop(root, None)

    def find(self, root, term, vector):
        """(neighbour term, similarity, label, prob, judge) of the closest answered node, or None."""
        if root not in self.answers:
            return None
        if root not in self.matrix:
            self.matrix[root] = numpy.stack(self.vectors[root])
        sims = self.matrix[root] @ unit(numpy.asarray(vector, dtype=numpy.float32))
        for i, (other, *_) in enumerate(self.answers[root]):
            if other == term:
                sims[i] = -1.0
        i = int(numpy.argmax(sims))
        if sims[i] < self.threshold:
            return None
        other, label, prob, judge = self.answers[root][i]
        return other, float(sims[i]), label, prob, judge


def similar(db, vector, model, top=20):
    """[(similarity, term, root, tier, rule)] of stored nodes closest to a unit vector."""
    rows = db.execute('SELECT term,vector FROM node_vector WHERE model=?', (model,)).fetchall()
    if not rows:
        return []
    terms = [t for t, _ in rows]
    matrix = numpy.stack([numpy.frombuffer(b, dtype=DTYPE) for _, b in rows]).astype(numpy.float32)
    sims = matrix @ unit(numpy.asarray(vector, dtype=numpy.float32))
    order = numpy.argsort(-sims)[:top]
    decided = {}
    for term, root, tier, reason in db.execute('SELECT term,root,tier,rule FROM decision'):
        decided.setdefault(term, (root, tier, reason))
    return [(float(sims[i]),) + (terms[i],) + decided.get(terms[i], (None, None, None)) for i in order]
