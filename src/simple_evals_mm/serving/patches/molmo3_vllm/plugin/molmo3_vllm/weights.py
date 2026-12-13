# SPDX-License-Identifier: Apache-2.0
"""Checkpoint weight names, rewritten to the layout the vLLM model's mapper expects."""
import re

_BLOCK_RE = re.compile(r"^(model\.transformer\.blocks\.\d+\.)(att_proj|attn_out|q_norm|k_norm|ff_proj|ff_out)\.")


def checkpoint_name(name: str) -> str:
    """A checkpoint weight name in the layout `hf_to_vllm_mapper` maps from.

    The checkpoint keeps the ViT at `model.vit.`, the connector at `model.connector.` and the decoder
    block weights directly under the block; the mapper expects them under `model.vision_backbone.`
    and the block's `self_attn.` / `mlp.`.
    """
    if name.startswith("model.vit."):
        return "model.vision_backbone.image_vit." + name[len("model.vit."):]
    if name.startswith("model.connector."):
        return "model.vision_backbone." + name[len("model.connector."):]
    if name.startswith("model.subpatch_pos_embed."):
        return "model.vision_backbone." + name[len("model."):]
    match = _BLOCK_RE.match(name)
    if match:
        group = "mlp" if match.group(2).startswith("ff_") else "self_attn"
        return f"{match.group(1)}{group}.{name[len(match.group(1)):]}"
    return name
