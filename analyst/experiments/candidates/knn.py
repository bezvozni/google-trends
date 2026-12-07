"""Reuse a Jev answer of the nearest already judged query (issue #54), leave-one-out on the eval.

The nearest other query of the same root with similarity >= threshold gives its label;
otherwise the candidate abstains (None) and the node would go to Jev. Direct neighbour only,
no chains. model= any embedding candidate module (default bge)."""
import importlib

import numpy


class Knn:
    def __init__(self, threshold, model):
        self.threshold = float(threshold)
        self.embed = importlib.import_module('analyst.experiments.candidates.' + model).make()
        self.name = 'knn-%s-%g' % (model, self.threshold)

    def load(self):
        self.embed.load()

    def prepare(self, items, context):
        self.labels = context['labels']        # only the eval being run (bench.context)
        self.terms = {}
        for t, r, _ in items:
            self.terms.setdefault(r, []).append(t)
        self.vec = {r: self.embed.encode(ts) for r, ts in self.terms.items()}
        self.index = {(t, r): i for r, ts in self.terms.items() for i, t in enumerate(ts)}

    def judge(self, term, root, topic=None):
        i = self.index[(term, root)]
        sims = self.vec[root] @ self.vec[root][i]
        sims[i] = -1.0
        j = int(numpy.argmax(sims))
        if sims[j] < self.threshold:
            return None, float(sims[j])
        return self.labels[(self.terms[root][j], root)], float(sims[j])


def make(threshold='0.95', model='bge', **opts):
    return Knn(threshold, model)
