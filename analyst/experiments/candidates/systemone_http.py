"""Any judge served with the Jev System One API, e.g. a local Kev server (`python -m kev.serve`).
url= the /v1/systemone endpoint. Local judges tried 07.12 (Kev-4B/9B, SemIf, Nimble) are not kept
here: weights stay outside git; see ../LOG.md for how they were run and what they scored."""

from analyst.judge import question


class SystemOne:
    def __init__(self, url, model):
        import requests

        self.url, self.model, self.name = url, model, 'systemone:' + model
        self.session = requests.Session()

    def prepare(self, items, context):
        self.examples = {r: sorted(context['clouds'].get(r, []))[:20] for _, r, _ in items}

    def judge(self, term, root, topic=None):
        body = {
            'model': self.model,
            'state': term,
            'questions': {'topic': question(root, self.examples.get(root, []), topic)},
        }
        answer = self.session.post(self.url, json=body, timeout=900).json()['answers']['topic']
        return answer['choice'], float(answer.get('probabilities', {}).get(answer['choice'], 0.0))


def make(url='http://127.0.0.1:8009/v1/systemone', model='local', **opts):
    return SystemOne(url, model)
