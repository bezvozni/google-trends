"""Embeddings. The real model is loaded lazily so tests run without it."""

import numpy

MODEL = 'BAAI/bge-base-en-v1.5'


class BgeEmbedder:
    def __init__(self, model=MODEL, device=None):
        from sentence_transformers import SentenceTransformer  # analyst/requirements.txt only

        self.model = SentenceTransformer(model, device=device)
        self.name = model

    def encode(self, terms):
        return numpy.asarray(self.model.encode(list(terms), batch_size=64, normalize_embeddings=True))


def unit(vector):
    norm = numpy.linalg.norm(vector)
    return vector / norm if norm else vector
