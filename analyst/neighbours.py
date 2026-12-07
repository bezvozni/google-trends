"""Node vectors and near-duplicate neighbours (issue #54).

Each node's embedding is kept in ``node_vector`` (unit length, float16 BLOB), so a
later run does not encode it again and ``python -m analyst similar`` can look up
close nodes. Before the judge is asked about a grey node, the cascade looks for a
node of the same root that the judge itself answered (reason ``judge``) with
cosine >= NEIGHBOUR and takes that answer. Verdicts taken from a neighbour are
never used as neighbours again: chains drift into groups of hundreds of
different queries.
"""
import numpy

from .embed import unit

NEIGHBOUR = 0.95
DTYPE = numpy.float16


def load(db, terms, model):
    """term -> unit vector for terms stored under this embedding model."""
    out = {}
    terms = list(terms)
    for start in range(0, len(terms), 500):
        chunk = terms[start:start + 500]
        marks = ','.join('?' * len(chunk))
        for term, blob in db.execute('SELECT term,vector FROM node_vector WHERE model=? AND term IN (%s)' % marks,
                                     [model] + chunk):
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
            db.executemany('INSERT OR REPLACE INTO node_vector VALUES(?,?,?)',
                           [(t, model, v.astype(DTYPE).tobytes()) for t, v in zip(missing, fresh)])
            db.commit()
        except BaseException:
            db.rollback()
            raise
        vectors.update(zip(missing, (v.astype(DTYPE).astype(numpy.float32) for v in fresh)))
    return [vectors[t] for t in terms]


class Index:
    """Judge answers of one run's roots that a near-duplicate may reuse."""

    def __init__(self, threshold=NEIGHBOUR):
        self.threshold = threshold
        self.items = {}    # root -> list of (term, vector, label, prob, judge)

    def fill(self, db, roots, model):
        rows = db.execute("SELECT term,root,judge_label,judge_p,judge FROM verdict WHERE reason='judge'").fetchall()
        rows = [r for r in rows if r[1] in roots]
        vectors = load(db, {r[0] for r in rows}, model)
        for term, root, label, prob, judge in rows:
            if term in vectors:
                self.add(root, term, vectors[term], label, prob, judge)

    def add(self, root, term, vector, label, prob, judge):
        self.items.setdefault(root, []).append((term, unit(numpy.asarray(vector, dtype=numpy.float32)), label, prob, judge))

    def find(self, root, term, vector):
        """(neighbour term, similarity, label, prob, judge) of the closest answered node, or None."""
        best = None
        vector = unit(numpy.asarray(vector, dtype=numpy.float32))
        for other, v, label, prob, judge in self.items.get(root, ()):
            if other == term:
                continue
            sim = float(v @ vector)
            if sim >= self.threshold and (best is None or sim > best[1]):
                best = (other, sim, label, prob, judge)
        return best


def similar(db, vector, model, top=20):
    """[(similarity, term, root, tier, reason)] of stored nodes closest to a unit vector."""
    rows = db.execute('SELECT term,vector FROM node_vector WHERE model=?', (model,)).fetchall()
    if not rows:
        return []
    terms = [t for t, _ in rows]
    matrix = numpy.stack([numpy.frombuffer(b, dtype=DTYPE) for _, b in rows]).astype(numpy.float32)
    sims = matrix @ unit(numpy.asarray(vector, dtype=numpy.float32))
    order = numpy.argsort(-sims)[:top]
    verdicts = {}
    for term, root, tier, reason in db.execute('SELECT term,root,tier,reason FROM verdict'):
        verdicts.setdefault(term, (root, tier, reason))
    return [(float(sims[i]),) + (terms[i],) + verdicts.get(terms[i], (None, None, None)) for i in order]
