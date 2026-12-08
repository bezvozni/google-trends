"""bge-base-en-v1.5 (2023, MIT): the analyst's embedder."""

from ._embed import EmbedCandidate


def make(device=None, **opts):
    return EmbedCandidate('BAAI/bge-base-en-v1.5', device=device, **opts)
