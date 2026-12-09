"""Jev asked now through the analyst's client (key only from TYPESAFE_API_KEY). budget=USD cap for the run."""

from analyst.judge import JevJudge


class JevLive:
    name = 'jev-live'

    def __init__(self, budget):
        self.judge_ = JevJudge.from_environment(float(budget))
        if self.judge_ is None:
            raise SystemExit('TYPESAFE_API_KEY is not set')
        self.examples = {}

    @property
    def cost_usd(self):
        return self.judge_.spent_usd

    def prepare(self, items, context):
        self.examples = {r: sorted(context['clouds'].get(r, []))[:20] for _, r, _ in items}

    def judge(self, term, root, topic=None):
        return self.judge_.ask(term, root, self.examples.get(root, []), topic)


def make(budget='0.05', **opts):
    return JevLive(budget)
