"""Qwen3-Embedding (2025, Apache-2.0). size=0.6B (default) or 4B; 4B splits GPU+RAM (about 4 GiB VRAM).
prompt=query uses the model's query instruction. Set USE_HUB_KERNELS=0 on Windows (no triton)."""

from ._embed import EmbedCandidate


def make(size='0.6B', prompt=None, device=None, gpu_gib='4', **opts):
    kwargs = {'use_kernels': False}
    try:
        import torch

        kwargs['torch_dtype'] = torch.bfloat16 if size == '4B' else torch.float16
    except ImportError:
        pass
    if size == '4B':
        kwargs.update(device_map='auto', max_memory={0: f'{gpu_gib}GiB', 'cpu': '40GiB'})
    return EmbedCandidate('Qwen/Qwen3-Embedding-' + size, prompt=prompt, device=device, **kwargs, **opts)
