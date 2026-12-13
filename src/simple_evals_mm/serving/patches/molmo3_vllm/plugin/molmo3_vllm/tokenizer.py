# SPDX-License-Identifier: Apache-2.0
"""Add Molmo3's extended grounding tokens to the tokenizer vLLM loads for a Molmo3 checkpoint.

Checkpoints ship a tokenizer without them, since transformers never sees them as text. vLLM needs
them in the prompt (input points) and in the `grounding_tokens` output, right after the model's
`vocab_size` rows, which is where `Molmo3VllmConfig.extended_token_layout` puts them.
"""
import json
from functools import lru_cache

from molmo3_vllm.document import N_PATCH_EXT

PATCH_LOCATION = 4   # each ViT patch is split into a 4x4 grid of locations
N_SUBPATCH_EXT = 9   # sub-patches per pooled token, up to video's 3x3


def extended_grounding_tokens() -> list:
    """The extended grounding tokens in id order: `<|PATCH_n|>` (the last one is end-of-points),
    `<|SUBPATCH_n|>`, `<|LOC_n|>`, `<|MASK|>` and `<|CENTER_PATCH_n|>`."""
    return ([f"<|PATCH_{i}|>" for i in range(N_PATCH_EXT + 1)]
            + [f"<|SUBPATCH_{i}|>" for i in range(N_SUBPATCH_EXT)]
            + [f"<|LOC_{i}|>" for i in range(PATCH_LOCATION ** 2)]
            + ["<|MASK|>"]
            + [f"<|CENTER_PATCH_{i}|>" for i in range(N_PATCH_EXT + 1)])


def add_extended_tokens(tokenizer, vocab_size: int) -> int:
    """Mint the extended grounding tokens right after the model's `vocab_size` rows, where vLLM
    reads them; returns how many were added (0 if they already are). Non-special, so they survive
    `skip_special_tokens`."""
    tokens = extended_grounding_tokens()
    if tokenizer.convert_tokens_to_ids(tokens[0]) == vocab_size:
        return 0
    if len(tokenizer) != vocab_size:
        raise ValueError(f"the tokenizer has {len(tokenizer)} tokens, so the extended tokens would "
                         f"not start at {vocab_size}, after the model's vocabulary")
    from tokenizers import AddedToken
    added = tokenizer.add_tokens([AddedToken(t, special=False, normalized=False) for t in tokens],
                                 special_tokens=False)
    assert tokenizer.convert_tokens_to_ids(tokens[0]) == vocab_size
    return added


@lru_cache(maxsize=16)
def _molmo3_vocab_size(path) -> int | None:
    """The checkpoint's `vocab_size` if it is a molmo3 model, else None."""
    from transformers.utils import cached_file
    try:
        config_file = cached_file(str(path), "config.json", _raise_exceptions_for_missing_entries=False)
    except Exception:
        return None
    if config_file is None:
        return None
    with open(config_file) as f:
        config = json.load(f)
    if config.get("model_type") != "molmo3":
        return None
    from molmo3_vllm.config import Molmo3VllmConfig
    return Molmo3VllmConfig(**config).vocab_size


def prepare_tokenizer(tokenizer, path):
    """Add the extended tokens for a molmo3 checkpoint; other tokenizers are returned untouched."""
    vocab_size = _molmo3_vocab_size(path)
    if vocab_size is None:
        return tokenizer
    add_extended_tokens(tokenizer, vocab_size)
    return tokenizer


class _AutoTokenizer:
    """Stands in for `AutoTokenizer` inside `vllm.tokenizers.hf`."""

    def __init__(self, auto):
        self._auto = auto

    def from_pretrained(self, path, *args, **kwargs):
        return prepare_tokenizer(self._auto.from_pretrained(path, *args, **kwargs), path)

    def __getattr__(self, name):
        return getattr(self._auto, name)


def install() -> None:
    """Route vLLM's HF tokenizer loading through `prepare_tokenizer`; idempotent."""
    import vllm.tokenizers.hf as hf
    if not isinstance(hf.AutoTokenizer, _AutoTokenizer):
        hf.AutoTokenizer = _AutoTokenizer(hf.AutoTokenizer)
