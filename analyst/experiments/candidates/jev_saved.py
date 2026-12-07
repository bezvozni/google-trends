"""Jev replayed from the saved eval labels: no request, no key. The reference itself, so alone it scores
100%; use it as the grey-zone judge with --cascade to see what the embedding cut costs."""
from . import saved_labels

PRICE = 490 * 0.042 / 1e6     # one question, measured 07.12


class JevSaved:
    name = 'jev-saved'

    def __init__(self):
        self.labels, self.cost_usd = saved_labels(), 0.0

    def judge(self, term, root, topic=None):
        self.cost_usd += PRICE
        return self.labels[(term, root)], 1.0


def make(**opts):
    return JevSaved()
