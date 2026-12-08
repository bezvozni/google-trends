"""Shared code of embedding candidates: cosine of the term to the centroid of its root's cloud.

The cloud is the root and its depth-1 queries (eval/clouds_*.csv), as in the analyst.
A root without a cloud in the eval (e.g. «ai video») uses the root text alone.
"""

import numpy


class EmbedCandidate:
    kind = 'score'

    def __init__(self, repo, prompt=None, device=None, batch=64, **model_kwargs):
        self.repo, self.prompt, self.device, self.batch, self.model_kwargs = (
            repo,
            prompt,
            device,
            int(batch),
            model_kwargs,
        )
        self.name = repo.split('/')[-1] + ('+' + prompt if prompt else '')
        self.vectors, self.centroid, self.model = {}, {}, None

    def load(self):
        from sentence_transformers import SentenceTransformer

        kwargs = {'model_kwargs': self.model_kwargs} if self.model_kwargs else {}
        device = None if 'device_map' in self.model_kwargs else self.device
        self.model = SentenceTransformer(self.repo, device=device, **kwargs)

    def encode(self, texts):
        if self.model is None:
            self.load()
        return numpy.asarray(
            self.model.encode(
                list(texts),
                batch_size=self.batch,
                normalize_embeddings=True,
                prompt=self.prompt,
                show_progress_bar=False,
            ),
            dtype=numpy.float32,
        )

    def prepare(self, items, context):
        terms = sorted({t for t, _, _ in items})
        self.vectors = dict(zip(terms, self.encode(terms), strict=False))
        for root in sorted({r for _, r, _ in items}):
            cloud = [root] + context['clouds'].get(root, [])
            v = self.encode(cloud).mean(axis=0)
            self.centroid[root] = v / numpy.linalg.norm(v)

    def judge(self, term, root, topic=None):
        if term not in self.vectors:
            self.vectors[term] = self.encode([term])[0]
        return None, float(self.vectors[term] @ self.centroid[root])
