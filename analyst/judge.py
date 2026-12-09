"""Cloud judge: TypeSafe Jev System One API (https://docs.typesafe.ai/api).

POST https://api.typesafe.ai/v1/systemone, ``Authorization: Bearer <key>``.
One state per request; a ``choice`` question returns ``choice`` and
``probabilities``; ``usage.input_tokens`` is billed (output is free).
The key comes only from the environment and is never logged or stored.
"""

import os
import threading
import time

URL = 'https://api.typesafe.ai/v1/systemone'
MODEL = 'jev-latest'
PRICE_PER_INPUT_TOKEN = 0.042 / 1e6
# Raised when the question changes; answers to an older question are asked again (#67).
QUESTION_VERSION = 2  # 2: the query's parent and siblings in the question
ESTIMATE_TOKENS = 700  # upper estimate of one request, used against the budget
CRITERIA = {
    'yes': 'the query is about the topic itself or its direct needs, services, tools or buyers',
    'adjacent': 'neighbouring theme: same audience, platform or industry, but not the topic itself',
    'no': 'unrelated to the topic: generic, news, shopping, entertainment or another field',
}


class BudgetExhausted(Exception):
    pass


class JudgeError(Exception):
    pass


def question(root, examples, description=None, place=None):
    """The Jev question; ``description`` (table root_topic) says what the topic means;
    ``place`` = (parent, siblings): where Google showed the query (#67). Fresh product names
    (google flow, perchance) mean nothing to Jev alone; next to «google ai» or «ai image
    generator» and their other related queries they read as the tools they are.

    Root words are often ambiguous (proxy servers vs proxy cards, UGC creators vs
    India's University Grants Commission); on the study copy a description removed
    most of such noise while keeping the real topic (issue #52).
    """
    text = f'The state is a Google search query. Decide how it relates to the research topic "{root}". '
    if description:
        text += f'The topic means: {description.strip()} '
    text += 'Queries Google returns as directly related to the topic: {}.'.format(', '.join(examples))
    if place and place[0]:
        parent, siblings = place
        text += f' Google showed this query as related to "{parent}"'
        text += (', together with: {}.'.format(', '.join(siblings))) if siblings else '.'
    return {'type': 'choice', 'criteria': dict(CRITERIA), 'instructions': text}


class JevJudge:
    def __init__(self, key, budget_usd, session=None, sleep=time.sleep, model=MODEL, url=URL):
        if not key:
            raise ValueError('no key')
        # One requests.Session per thread: cascade asks several nodes at once (#51).
        self._session, self._local = session, threading.local()
        self._lock = threading.Lock()
        self._headers = {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}
        self.budget_usd, self.spent_usd, self.tokens = budget_usd, 0.0, 0
        self.in_flight = 0  # requests under way; each counts against the budget at its estimate
        self.sleep, self.model, self.url, self.name = sleep, model, url, model

    @classmethod
    def from_environment(cls, budget_usd, **kwargs):
        key = os.environ.get('TYPESAFE_API_KEY')
        return cls(key, budget_usd, **kwargs) if key else None

    @property
    def session(self):
        if self._session is not None:
            return self._session
        if not hasattr(self._local, 'session'):
            import requests

            self._local.session = requests.Session()
        return self._local.session

    def __repr__(self):  # never show the key
        return f'JevJudge(model={self.model!r}, spent_usd={self.spent_usd:.5f})'

    def reserve(self):
        """Count one request against the budget before it is sent; False when it would pass it.

        Thread-safe: requests in flight together never pass the budget (#51). The cascade
        reserves in node order, so which nodes get the last of the budget is fixed."""
        with self._lock:
            if self.spent_usd + (self.in_flight + 1) * ESTIMATE_TOKENS * PRICE_PER_INPUT_TOKEN > self.budget_usd:
                return False
            self.in_flight += 1
            return True

    def ask(self, term, root, examples, description=None, place=None, reserved=False):
        """Return (label, probability). Raises BudgetExhausted before spending past the budget.

        ``reserved``: the caller already holds a reserve() for this request."""
        if not reserved and not self.reserve():
            raise BudgetExhausted()
        try:
            return self._ask(term, root, examples, description, place)
        finally:
            with self._lock:
                self.in_flight -= 1

    def _ask(self, term, root, examples, description, place):
        body = {
            'model': self.model,
            'state': term,
            'questions': {'topic': question(root, examples, description, place)},
        }
        for attempt in range(6):
            try:
                response = self.session.post(self.url, json=body, headers=self._headers, timeout=60)
            except (OSError, ValueError) as exc:  # requests' timeouts and connection errors derive from these
                raise JudgeError(f'Jev request failed: {type(exc).__name__}') from None
            if response.status_code in (429, 529):
                self.sleep(float(response.headers.get('retry-after') or 2**attempt))
                continue
            if response.status_code != 200:
                raise JudgeError(f'Jev answered HTTP {response.status_code}')
            try:
                data = response.json()
            except ValueError:
                raise JudgeError('Jev answered invalid JSON') from None
            tokens = int(data['usage']['input_tokens'])
            with self._lock:
                self.tokens += tokens
                self.spent_usd += tokens * PRICE_PER_INPUT_TOKEN
                self.name = data.get('model', self.model)
            answer = data['answers']['topic']
            label = answer['choice']
            return label, float(answer['probabilities'].get(label, 0.0))
        raise JudgeError('Jev stayed busy after retries')
