"""Lexical baseline: the best word Jaccard of the term with the root or one of its depth-1 queries."""

import re


def words(text):
    return set(re.findall(r'[a-z0-9]+', text.lower()))


class Jaccard:
    kind, name = 'score', 'jaccard'

    def prepare(self, items, context):
        self.clouds = {r: [words(q) for q in [r] + context['clouds'].get(r, [])] for _, r, _ in items}

    def judge(self, term, root, topic=None):
        w = words(term)
        best = max((len(w & c) / len(w | c) for c in self.clouds[root] if w | c), default=0.0)
        return None, best


def make(**opts):
    return Jaccard()
