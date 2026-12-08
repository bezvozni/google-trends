"""EmbeddingGemma-300M (2025, Gemma license, gated): accept it on Hugging Face and `hf auth login` first."""

from ._embed import EmbedCandidate


def make(prompt=None, device=None, **opts):
    return EmbedCandidate('google/embeddinggemma-300m', prompt=prompt, device=device, **opts)
