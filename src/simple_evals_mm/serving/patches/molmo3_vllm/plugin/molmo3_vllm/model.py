# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
#
# Molmo3 for vllm-omni: the language and vision model plus the pointing and segmentation head,
# whose per-request state and structured outputs need vllm-omni's extensions. Grounding-specific
# code is marked with "Grounding:" comments.
#
# Forked from vLLM 0.26.0's vllm/model_executor/models/molmo2.py and adapted. Molmo3 differs from
# Molmo2 in four ways that matter here, all marked with "Molmo3:" comments:
#   * the global/thumbnail crop emits <im_low> rather than <im_patch>, and those positions receive
#     connector features (Molmo2 only ever emits <im_patch>);
#   * <im_low> shares the <im_patch> input-embedding row (shared_low_high_embedding);
#   * the lm_head is additional_vocab_size rows wider, because logits are computed over
#     cat([embedding, new_embedding]);
#   * the connector may omit the pooling output projection and may add a per-slot positional
#     embedding and a post-norm.
#
# It also fixes a bug inherited from upstream: molmo2.py OVERWRITES the image position with the
# connector feature, while the reference model ADDS it to the image token's own embedding. The
# dropped term is ~1.8% of the feature norm, so it survives greedy decoding most of the time --
# upstream's Molmo2 still has it. Adding instead made all three Molmo3 parity cases exact.
import asyncio
import inspect
import json
import math
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from functools import partial
from itertools import islice
from typing import Annotated, Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from vllm.compilation.decorators import support_torch_compile
from vllm.config import CacheConfig, VllmConfig
from vllm.distributed import (
    get_pp_group,
    get_tensor_model_parallel_rank,
    get_tensor_model_parallel_world_size,
    split_tensor_along_last_dim,
    tensor_model_parallel_all_gather,
)
from vllm.logger import init_logger
from vllm.model_executor.layers.activation import MulAndSilu, SiluAndMul, get_act_fn
from vllm.model_executor.layers.attention import Attention, MMEncoderAttention
from vllm.model_executor.layers.layernorm import RMSNorm
from vllm.model_executor.layers.linear import (
    ColumnParallelLinear,
    MergedColumnParallelLinear,
    QKVParallelLinear,
    RowParallelLinear,
)
from vllm.model_executor.layers.logits_processor import LogitsProcessor
from vllm.model_executor.layers.quantization import QuantizationConfig
from vllm.model_executor.layers.rotary_embedding import get_rope
from vllm.model_executor.layers.vocab_parallel_embedding import (
    ParallelLMHead,
    VocabParallelEmbedding,
)
from vllm.model_executor.models.module_mapping import MultiModelKeys
from vllm.multimodal import MULTIMODAL_REGISTRY
from vllm.sequence import IntermediateTensors
from vllm.utils.tensor_schema import TensorSchema, TensorShape

from vllm.model_executor.models.interfaces import (
    MultiModalEmbeddings,
    SupportsLoRA,
    SupportsMultiModal,
    SupportsPP,
    SupportsQuant,
)
from vllm.model_executor.models.utils import (
    AutoWeightsLoader,
    WeightsMapper,
    _merge_multimodal_embeddings,
    extract_layer_index,
    make_empty_intermediate_tensors_factory,
    make_layers,
    maybe_prefix,
)
from vllm_omni.model_executor.models.output_templates import OmniOutput

from molmo3_vllm.crop_layout import image_size_from_url
from molmo3_vllm.grounding import (
    CROP_PAYLOAD_KEYS,
    crop_metadata_from_payload,
    decode_request,
    extended_completion_text,
    pack_crop_metadata,
    FeedbackSource,
    GroundingImageInputs,
    GroundingState,
    Molmo3GroundingHead,
    _payload_rows,
)
from molmo3_vllm.serving import (
    GROUNDING_MARKER_RE,
    PLACEHOLDER,
    TOKEN_MODES,
    message_texts,
    mixes_images_and_video,
    resolve_grounding_mode,
    rewrite_echoed_groundings,
    strip_response_format,
    validate_extended_text,
    extended_patch_count,
    image_urls,
    place_input_points,
    parse_extended_input_ids,
    substitute_extended_stream,
    substitute_extended_token_ids,
    GroundingStreamCollapser,
    collapse_grounding_stream,
    fallback_max_tokens,
    JsonObjectsStream,
    name_groundings_in_stream,
    resolve_max_tokens,
)
from molmo3_vllm.config import IMAGE_POOLING, VIDEO_POOLING
from molmo3_vllm.processing import (
    Molmo3DummyInputsBuilder,
    Molmo3MultiModalProcessor,
    Molmo3ProcessingInfo,
    model_settings,
    processor_settings,
    request_max_crops,
)
from molmo3_vllm.scheduler import install as install_scheduler_patch
from molmo3_vllm.step_tokens import StepTokens
from molmo3_vllm.weights import checkpoint_name
from molmo3_vllm.state import (
    ImageCacheLayout,
    Molmo3CpuImageStore,
    INDEX_DIGITS,
    Molmo3ImageCache,
    decode_ints,
    encode_ints,
)

logger = init_logger(__name__)


# Special tokens. These should be present in any tokenizer we use
# because the preprocessor relies on them.
from molmo3_vllm.processing import IMAGE_PROMPT, VIDEO_PROMPT

# Where each request's grounding state lives. The runner hands the model that request's own
# `model_intermediate_buffer` entry every step -- the same dict object each time -- and pops it
# together with its own request record once the request finishes
# (worker/gpu_model_runner.py:479). So the entry *is* the request's identity: state kept in it needs
# no request id, and cannot be mis-attributed when the batch reorders. It does reorder: when a
# request finishes, the ones below it compact up, so a row index means nothing across steps.
_GROUNDING_KEY = "molmo3_grounding_state"

# Per-forward phase timing (prefill vs decode, LM vs grounding head). Off by default:
# it synchronizes three times per forward, which is fine at max_num_seqs=1 but would
# serialize a loaded server.
_FORWARD_TIMING = os.environ.get("MOLMO3_FORWARD_TIMING") == "1"


# Grounding: per-step bookkeeping the omni runner adds to the forward kwargs
# (worker/gpu_model_runner.py:_build_model_kwargs_extra). Everything else in kwargs is a normal
# vLLM forward argument and is passed through to the text model unchanged.
OMNI_FORWARD_KWARGS = (
    "model_intermediate_buffer",
    "runtime_additional_information",
    "request_token_spans",
    "request_sample_eligible",
    "omni_query_start_loc",
    "sampling_extra_args",
)


class Molmo3ImageInputs(TensorSchema):
    """
    Dimensions:
        - nc: The total number of crops (dynamic)
        - np: The total number of patches per crop
        - cps: Number of channels * patch_size * patch_size
        - npp: Number of pooled patches (dynamic)
        - pp: pooling_size * pooling_size
        - ni: Number of images
        - nt: Number of image tokens (dynamic)
    """

    pixel_values: Annotated[torch.Tensor, TensorShape("nc", "np", "cps")]

    token_pooling: Annotated[torch.Tensor, TensorShape("npp", "pp")]
    """
    An index tensor that maps image features to their corresponding
    patch tokens before pooling.
    """

    num_pooled_patches: Annotated[torch.Tensor, TensorShape("ni")]

    num_patches: Annotated[torch.Tensor, TensorShape("ni")]
    """ViT patches per image (its crops times patches per crop), where its raster starts."""

    image_tokens: Annotated[torch.BoolTensor, TensorShape("nt")]

    num_image_tokens: Annotated[torch.Tensor, TensorShape("ni")]

    image_grids: Annotated[torch.Tensor, TensorShape("ni", "g")]
    """(resized_h, resized_w, h, w) pooled-token grid dims, for the grounding crop metadata."""

    patch_pos_ids: Annotated[torch.Tensor | None, TensorShape("nc", "np", 3)] = None
    """Per-ViT-patch (t, h, w) lattice coords, for `subpatch_pos_embed`. Absent on a checkpoint
    that does not use it, and batched like `pixel_values`."""

    original_sizes: Annotated[torch.Tensor, TensorShape("ni", "s")]
    """(width, height) of each source image, for scaling decoded points back to pixels."""


class Molmo3VideoInputs(TensorSchema):
    """
    Dimensions:
        - nc: The total number of frames (dynamic)
        - np: The total number of patches per frame
        - cps: Number of channels * patch_size * patch_size
        - npp: Number of pooled patches (dynamic)
        - pp: pooling_size * pooling_size
        - nv: Number of videos
        - nt: Number of video tokens (dynamic)
    """

    pixel_values_videos: Annotated[torch.Tensor, TensorShape("nc", "np", "cps")]

    token_pooling: Annotated[torch.Tensor, TensorShape("npp", "pp")]
    """
    An index tensor that maps image features to their corresponding
    patch tokens before pooling.
    """

    num_pooled_patches: Annotated[torch.Tensor, TensorShape("nv")]

    video_tokens: Annotated[torch.BoolTensor, TensorShape("nt")]

    num_video_tokens: Annotated[torch.Tensor, TensorShape("nv")]

    patch_pos_ids: Annotated[torch.Tensor | None, TensorShape("nc", "np", 3)] = None
    """Per-ViT-patch (t, h, w) lattice coords, for `subpatch_pos_embed`; batched like
    `pixel_values_videos`."""

    num_frames: Annotated[torch.Tensor, TensorShape("nv")]

    timestamps: Annotated[torch.Tensor, TensorShape("nc")]
    """Seconds, one per frame -- the same values the prompt prints before each frame."""

    original_sizes: Annotated[torch.Tensor, TensorShape("nv", "s")]
    """(width, height) of each source video's frames, for scaling decoded points to pixels."""


@dataclass
class VitConfig:
    """Config for a vision transformer"""

    hidden_size: int = 1152
    intermediate_size: int = 4304
    num_hidden_layers: int = 27
    num_attention_heads: int = 16
    num_key_value_heads: int = 16
    head_dim: int = 72
    hidden_act: str = "gelu_pytorch_tanh"
    layer_norm_eps: float = 1e-6
    image_default_input_size: tuple[int, int] = (378, 378)
    image_patch_size: int = 14
    image_num_pos: int = 577

    def __post_init__(self):
        self.image_default_input_size = tuple(self.image_default_input_size)  # type: ignore[assignment]

    @property
    def image_num_patch(self):
        h, w = self.image_default_input_size
        return h // self.image_patch_size, w // self.image_patch_size


@dataclass
class AdapterConfig:
    """Config for a vit-llm adapter"""

    vit_layers: tuple[int, int] = (-3, -9)
    pooling_attention_mask: bool = False
    hidden_size: int = 1152
    num_attention_heads: int = 16
    num_key_value_heads: int = 16
    head_dim: int = 72
    hidden_act: str = "silu"
    intermediate_size: int = 18944
    text_hidden_size: int = 3584
    # Molmo3 connector options
    positional_embeddings: int | None = None
    pooling_out_layer: bool = True
    post_norm: bool = False
    post_norm_eps: float = 1e-6


@dataclass
class TextConfig:
    """Configuration for a text model transformer"""

    hidden_size: int = 3584
    """
    The hidden size of the model.
    """

    num_attention_heads: int = 28
    """
    The number of self-attention heads.
    """

    num_key_value_heads: int = 4
    """
    The number of heads to use for keys and values.
    """

    head_dim: int = 128
    """
    The head dimensionality for the attention mechanism.
    """

    vocab_size: int = 152064
    """Vocabulary size of the model."""

    additional_vocab_size: int = 128
    """Number of additional tokens to have the input embeddings for"""

    qkv_bias: bool = True
    """
    Do QKV projection a bias
    """

    num_hidden_layers: int = 48
    """
    The number of layers/blocks.
    """

    intermediate_size: int = 18944
    """
    The hidden size for the MLP.
    """

    hidden_act: str = "silu"
    """
    The activation function to use within the MLP layers.
    """

    max_position_embeddings: int = 4096
    """
    Max positional embeddings to use in RoPE cache
    """

    rope_theta: float = 1000000.0
    """
    RoPE theta parameter.
    """

    use_qk_norm: bool = False
    """
    Apply layer norm to the keys and queries within the attention mechanism.
    This can help stabilize training.
    """

    qk_norm_type: str = "olmo"
    """
    The type of layer norm to use for the keys and queries.
    Can be "olmo" or "qwen3".
    """

    layer_norm_eps: float = 1e-6
    """
    epsilon for layer norms
    """

    norm_after: bool = False
    """Apply layer norm before and after the attention and MLP blocks."""

    rope_scaling_layers: tuple[int, ...] | None = None
    """
    RoPE scaling layers.
    """


class ViTMLP(nn.Module):
    """MLP used in Vision Transformer."""

    def __init__(
        self,
        dim: int,
        hidden_dim: int,
        hidden_act: str,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()
        self.w1 = ColumnParallelLinear(
            dim,
            hidden_dim,
            bias=True,
            quant_config=quant_config,
            prefix=f"{prefix}.w1",
        )
        # Activation function.
        self.act = get_act_fn(hidden_act)
        self.w2 = RowParallelLinear(
            hidden_dim,
            dim,
            bias=True,
            quant_config=quant_config,
            prefix=f"{prefix}.w2",
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x, _ = self.w1(x)
        x = self.act(x)
        x, _ = self.w2(x)
        return x


class ViTMultiHeadDotProductAttention(nn.Module):
    """Multi-head attention used in Vision Transformer."""

    def __init__(
        self,
        hidden_size: int,
        num_heads: int,
        num_key_value_heads: int,
        head_dim: int,
        use_bias: bool = True,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()

        self.hidden_size = hidden_size
        self.total_num_heads = num_heads
        tp_size = get_tensor_model_parallel_world_size()

        assert self.hidden_size % self.total_num_heads == 0
        assert self.total_num_heads % tp_size == 0

        self.num_heads = self.total_num_heads // tp_size
        self.head_dim = head_dim

        assert self.head_dim == self.hidden_size // self.total_num_heads

        self.total_num_kv_heads = num_key_value_heads
        if self.total_num_kv_heads >= tp_size:
            assert self.total_num_kv_heads % tp_size == 0
        else:
            assert tp_size % self.total_num_kv_heads == 0

        self.num_kv_heads = max(1, self.total_num_kv_heads // tp_size)

        self.q_size = self.num_heads * self.head_dim
        self.kv_size = self.num_kv_heads * self.head_dim

        self.merged_qkv = QKVParallelLinear(
            self.hidden_size,
            self.head_dim,
            self.total_num_heads,
            self.total_num_kv_heads,
            bias=use_bias,
            quant_config=quant_config,
            prefix=f"{prefix}.merged_qkv",
        )
        self.wo = RowParallelLinear(
            self.total_num_heads * self.head_dim,
            self.hidden_size,
            bias=use_bias,
            quant_config=quant_config,
            prefix=f"{prefix}.wo",
        )
        self.scale = self.head_dim**-0.5
        self.attn = MMEncoderAttention(
            self.num_heads,
            self.head_dim,
            self.scale,
            num_kv_heads=self.num_kv_heads,
            prefix=f"{prefix}.attn",
        )

    def forward(self, inputs: torch.Tensor) -> torch.Tensor:
        qkv, _ = self.merged_qkv(inputs)
        xq, xk, xv = qkv.split([self.q_size, self.kv_size, self.kv_size], dim=-1)

        output = self.attn(xq, xk, xv)

        output, _ = self.wo(output)

        return output


class Molmo3VisionBlock(nn.Module):
    """Residual attention block used in Vision Transformer."""

    def __init__(
        self,
        config: VitConfig,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()
        self.attention = ViTMultiHeadDotProductAttention(
            hidden_size=config.hidden_size,
            num_heads=config.num_attention_heads,
            num_key_value_heads=config.num_key_value_heads,
            head_dim=config.head_dim,
            quant_config=quant_config,
            prefix=f"{prefix}.attention",
        )
        self.feed_forward = ViTMLP(
            dim=config.hidden_size,
            hidden_dim=config.intermediate_size,
            hidden_act=config.hidden_act,
            quant_config=quant_config,
            prefix=f"{prefix}.feed_forward",
        )
        self.attention_norm = nn.LayerNorm(
            config.hidden_size,
            eps=config.layer_norm_eps,
        )
        self.ffn_norm = nn.LayerNorm(
            config.hidden_size,
            eps=config.layer_norm_eps,
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = x + self.attention(self.attention_norm(x))
        x = x + self.feed_forward(self.ffn_norm(x))
        return x


class Molmo3VisionBlockCollection(nn.Module):
    """Collection of residual attention blocks used in Vision Transformer."""

    def __init__(
        self,
        config: VitConfig,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()
        self.resblocks = nn.ModuleList(
            [
                Molmo3VisionBlock(
                    config,
                    quant_config,
                    prefix=f"{prefix}.resblocks.{layer_idx}",
                )
                for layer_idx in range(config.num_hidden_layers)
            ]
        )

    def forward(self, x: torch.Tensor) -> list[torch.Tensor]:
        hidden_states = []
        for r in self.resblocks:
            x = r(x)
            hidden_states.append(x)
        return hidden_states


class Molmo3VisionTransformer(nn.Module):
    """Vision Transformer used in Vision Backbone."""

    def __init__(
        self,
        config: VitConfig,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()
        scale = config.hidden_size**-0.5
        self.num_prefix_tokens: int = 0  # no class embeddings
        self.patch_num = config.image_num_patch
        self.positional_embedding = nn.Parameter(
            torch.randn(config.image_num_pos, config.hidden_size) * scale,
        )
        image_patch_size = config.image_patch_size
        self.patch_embedding = nn.Linear(
            image_patch_size * image_patch_size * 3,
            config.hidden_size,
            bias=True,
        )
        self.transformer = Molmo3VisionBlockCollection(
            config,
            quant_config,
            prefix=maybe_prefix(prefix, "transformer"),
        )

    def add_pos_emb(self, x: torch.Tensor, patch_num: int) -> torch.Tensor:
        pos_emb = self.positional_embedding

        pos_emb = pos_emb.reshape(
            (
                int(math.sqrt(pos_emb.shape[0])),
                int(math.sqrt(pos_emb.shape[0])),
                pos_emb.shape[1],
            )
        )

        (patch_num_0, patch_num_1) = patch_num

        if pos_emb.shape[0] != patch_num_0 or pos_emb.shape[1] != patch_num_1:
            # from https://github.com/facebookresearch/mae/blob/main/util/pos_embed.py
            pos_emb = pos_emb.unsqueeze(0).permute(0, 3, 1, 2)
            pos_emb = F.interpolate(
                pos_emb,
                size=(patch_num_0, patch_num_1),
                mode="bicubic",
                align_corners=False,
                antialias=True,
            )
            pos_emb = pos_emb.permute(0, 2, 3, 1).squeeze(0)

        pos_emb = pos_emb.reshape(-1, pos_emb.shape[-1])
        x = x + pos_emb[None, :, :].to(x.dtype)
        return x

    def forward(
        self,
        x: torch.Tensor,
        patch_num: int | None = None,
    ) -> list[torch.Tensor]:
        """
        : param x: (batch_size, num_patch, n_pixels)
        """
        if patch_num is None:
            patch_num = self.patch_num

        x = self.patch_embedding(x)

        x = self.add_pos_emb(x, patch_num)

        hidden_states = self.transformer(x)
        return hidden_states


class Molmo3AddPosEmbed(nn.Module):
    """Molmo3: learned per-slot bias over the pooling window.

    A module rather than a bare parameter so the checkpoint key is
    `...positional_embeddings.bias` (molmo_point_connector.py:88-95).
    """

    def __init__(self, in_features: int, n_pos: int) -> None:
        super().__init__()
        self.bias = nn.Parameter(torch.zeros([n_pos, in_features]))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x + self.bias[None, : x.shape[-2], :]


class Molmo3SubpatchPosEmbed(nn.Module):
    """A (t, h, w) sinusoidal position embedding added to the ViT features before pooling.

    Port of the native `NDSinusoidalLinearPositionalEmbedding` as
    molmo3 uses it: three axes, a 512-wide sinusoid each, concatenated and projected to the ViT
    feature width. Only `proj` is trained; the table is built lazily into a plain attribute rather
    than a buffer, which is what keeps it out of the meta-device init that would zero it.
    """

    NDIM = 3
    SINUSOID_DIM = 512
    MAX_POSITIONS = 4096

    def __init__(self, d_vit: int) -> None:
        super().__init__()
        self.proj = nn.Linear(self.SINUSOID_DIM * self.NDIM, d_vit, bias=True)
        self._table: torch.Tensor | None = None

    @staticmethod
    def _sinusoidal_table(max_pos: int, dim_size: int) -> torch.Tensor:
        pe = torch.zeros(max_pos, dim_size)
        pos = torch.arange(max_pos).unsqueeze(1).float()
        div = torch.exp(torch.arange(0, dim_size, 2).float() * (-math.log(10000.0) / dim_size))
        pe[:, 0::2] = torch.sin(pos * div)
        pe[:, 1::2] = torch.cos(pos * div)
        return pe

    def _lookup_table(self, needed: int, device, dtype) -> torch.Tensor:
        table = self._table
        if (table is None or table.shape[0] < needed
                or table.device != device or table.dtype != dtype):
            size = max(needed, self.MAX_POSITIONS)
            table = self._sinusoidal_table(size, self.SINUSOID_DIM).to(device=device, dtype=dtype)
            self._table = table
        return table

    def forward(self, position_ids: torch.Tensor) -> torch.Tensor:
        """`position_ids` is [batch, seq, 3] of non-negative ints; returns [batch, seq, d_vit]."""
        assert position_ids.shape[-1] == self.NDIM
        table = self._lookup_table(
            int(position_ids.max()) + 1, position_ids.device, self.proj.weight.dtype)
        combined = torch.cat([table[position_ids[..., i]] for i in range(self.NDIM)], dim=-1)
        return self.proj(combined.to(self.proj.weight.dtype))


class ImagePoolingAttention(nn.Module):
    """Multi-head attention used for image pooling"""

    def __init__(
        self,
        input_dim: int,
        hidden_size: int,
        num_heads: int,
        num_key_value_heads: int,
        head_dim: int,
        use_bias: bool = True,
        use_pytorch_sdpa: bool = False,
        use_out_proj: bool = True,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()

        self.input_dim = input_dim
        self.hidden_size = hidden_size
        self.total_num_heads = num_heads
        tp_size = get_tensor_model_parallel_world_size()

        assert self.hidden_size % self.total_num_heads == 0
        assert self.total_num_heads % tp_size == 0

        self.num_heads = self.total_num_heads // tp_size
        self.head_dim = head_dim

        assert self.head_dim == self.hidden_size // self.total_num_heads

        self.total_num_kv_heads = num_key_value_heads
        if self.total_num_kv_heads >= tp_size:
            assert self.total_num_kv_heads % tp_size == 0
        else:
            assert tp_size % self.total_num_kv_heads == 0

        self.num_kv_heads = max(1, self.total_num_kv_heads // tp_size)

        self.kv_size = self.num_kv_heads * self.head_dim

        self.q_proj = ColumnParallelLinear(
            self.input_dim,
            self.total_num_heads * self.head_dim,
            bias=use_bias,
            quant_config=quant_config,
            prefix=f"{prefix}.q_proj",
        )
        self.merged_kv = MergedColumnParallelLinear(
            self.input_dim,
            [self.total_num_kv_heads * self.head_dim] * 2,
            bias=use_bias,
            quant_config=quant_config,
            prefix=f"{prefix}.merged_kv",
        )
        # Molmo3: pooling_out_layer=False builds the pooling attention without an output
        # projection (molmo_point_connector.py:123-130). The merged heads are already hidden_size
        # wide, so the result passes straight through.
        if use_out_proj:
            self.o_proj = RowParallelLinear(
                self.total_num_heads * self.head_dim,
                self.hidden_size,
                bias=use_bias,
                quant_config=quant_config,
                prefix=f"{prefix}.o_proj",
            )
        else:
            assert self.total_num_heads * self.head_dim == self.hidden_size
            self.o_proj = None
        self.scale = self.head_dim**-0.5
        self.use_pytorch_sdpa = use_pytorch_sdpa
        if use_pytorch_sdpa:
            self.attn = None
        else:
            self.attn = MMEncoderAttention(
                self.num_heads,
                self.head_dim,
                self.scale,
                num_kv_heads=self.num_kv_heads,
                prefix=f"{prefix}.attn",
            )

    def forward_sdpa(
        self,
        query: torch.Tensor,
        key: torch.Tensor,
        value: torch.Tensor,
        attn_mask: torch.Tensor | None = None,
    ) -> torch.Tensor:
        bsz, q_len, _ = query.size()
        kv_len = key.size(1)

        query = query.view(bsz, q_len, self.num_heads, self.head_dim)
        key = key.view(bsz, kv_len, self.num_kv_heads, self.head_dim)
        value = value.view(bsz, kv_len, self.num_kv_heads, self.head_dim)

        query, key, value = (x.transpose(1, 2) for x in (query, key, value))

        out = F.scaled_dot_product_attention(
            query,
            key,
            value,
            attn_mask=attn_mask,
            is_causal=False,
            enable_gqa=self.num_heads > self.num_kv_heads,
        ).transpose(1, 2)

        return out.reshape(bsz, q_len, -1)

    def forward(
        self,
        inputs_q: torch.Tensor,
        inputs_kv: torch.Tensor,
        attn_mask: torch.Tensor | None = None,
    ) -> torch.Tensor:
        xq, _ = self.q_proj(inputs_q)
        kv, _ = self.merged_kv(inputs_kv)
        xk, xv = kv.split([self.kv_size, self.kv_size], dim=-1)

        if self.use_pytorch_sdpa:
            output = self.forward_sdpa(xq, xk, xv, attn_mask)
        else:
            output = self.attn(xq, xk, xv)

        if self.o_proj is not None:
            output, _ = self.o_proj(output)

        return output


class ImageProjectorMLP(nn.Module):
    """MLP used for the image projector"""

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int,
        output_dim: int,
        hidden_act: str,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()

        self.merged_linear = MergedColumnParallelLinear(
            input_dim,
            [hidden_dim] * 2,
            bias=False,
            quant_config=quant_config,
            prefix=f"{prefix}.merged_linear",
        )
        # Activation function.
        assert hidden_act == "silu"
        self.act_fn = SiluAndMul()

        # Feed-forward output projection.
        self.down_proj = RowParallelLinear(
            hidden_dim,
            output_dim,
            bias=False,
            quant_config=quant_config,
            prefix=f"{prefix}.down_proj",
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x, _ = self.merged_linear(x)
        x = self.act_fn(x)
        x, _ = self.down_proj(x)
        return x


class Molmo3VisionBackbone(nn.Module, SupportsQuant):
    packed_modules_mapping = {
        "merged_qkv": ["wq", "wk", "wv"],  # vision backbone
        "merged_kv": ["k_proj", "v_proj"],  # image_pooling_2d
        "merged_linear": ["gate_proj", "up_proj"],
    }

    # Runs after the top-level mapper, so image_pooling_2d/image_projector
    # source names are already renamed to q/k/v_proj and gate/up_proj.
    hf_to_vllm_mapper = WeightsMapper(
        orig_to_new_stacked={
            "wq": ("merged_qkv", "q"),
            "wk": ("merged_qkv", "k"),
            "wv": ("merged_qkv", "v"),
            "k_proj": ("merged_kv", 0),
            "v_proj": ("merged_kv", 1),
            "gate_proj": ("merged_linear", 0),
            "up_proj": ("merged_linear", 1),
        },
    )

    def __init__(
        self,
        vit_config: VitConfig,
        adapter_config: AdapterConfig,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
        subpatch_pos_embed: bool = False,
    ) -> None:
        super().__init__()
        self.vit_config = vit_config
        self.adapter_config = adapter_config

        self.vit_layers = []
        for layer in adapter_config.vit_layers:
            if layer >= 0:
                self.vit_layers.append(layer)
            else:
                self.vit_layers.append(layer + vit_config.num_hidden_layers)

        last_layer_needed = max(self.vit_layers) + 1
        if last_layer_needed < vit_config.num_hidden_layers:
            vit_config.num_hidden_layers = last_layer_needed
        self.image_vit = Molmo3VisionTransformer(
            vit_config,
            quant_config,
            prefix=f"{prefix}.image_vit",
        )

        self.num_prefix_tokens: int = self.image_vit.num_prefix_tokens

        pool_dim = vit_config.hidden_size * len(adapter_config.vit_layers)
        self.image_pooling_2d = ImagePoolingAttention(
            input_dim=pool_dim,
            hidden_size=adapter_config.hidden_size,
            num_heads=adapter_config.num_attention_heads,
            num_key_value_heads=adapter_config.num_key_value_heads,
            head_dim=adapter_config.head_dim,
            use_pytorch_sdpa=adapter_config.pooling_attention_mask,
            use_out_proj=adapter_config.pooling_out_layer,
            quant_config=quant_config,
            prefix=f"{prefix}.image_pooling_2d",
        )
        # Molmo3: learned per-slot bias over the pooling window, and an optional norm after the
        # projector (molmo_point_connector.py:88-95, :206-207).
        # Added to the ViT features BEFORE pooling, unlike `positional_embeddings` below, which
        # the connector adds to the pooling window.
        self.subpatch_pos_embed = (
            Molmo3SubpatchPosEmbed(pool_dim) if subpatch_pos_embed else None
        )
        if adapter_config.positional_embeddings:
            self.positional_embeddings = Molmo3AddPosEmbed(
                pool_dim, adapter_config.positional_embeddings
            )
        else:
            self.positional_embeddings = None
        if adapter_config.post_norm:
            self.post_norm = RMSNorm(
                adapter_config.text_hidden_size, eps=adapter_config.post_norm_eps
            )
        else:
            self.post_norm = None
        self.image_projector = ImageProjectorMLP(
            input_dim=adapter_config.hidden_size,
            hidden_dim=adapter_config.intermediate_size,
            output_dim=adapter_config.text_hidden_size,
            hidden_act=adapter_config.hidden_act,
            quant_config=quant_config,
            prefix=f"{prefix}.image_projector",
        )

    @property
    def dtype(self) -> torch.dtype:
        return self.image_vit.patch_embedding.weight.dtype

    @property
    def device(self) -> torch.device:
        return self.image_vit.patch_embedding.weight.device

    def encode_image(self, images: torch.Tensor) -> torch.Tensor:
        """
        : param images: (batch_size, num_crops, num_patch, n_pixels)
        """
        B, T, N, D = images.shape
        images = images.view(B * T, N, D)
        image_features = self.image_vit(images)

        features = []
        for layer in self.vit_layers:
            features.append(image_features[layer])
        image_features = torch.cat(features, dim=-1)

        if self.num_prefix_tokens > 0:
            image_features = image_features[:, 1:]
        image_features = image_features.view(B, T, N, -1)
        return image_features

    def forward(
        self,
        images: torch.Tensor,
        token_pooling: torch.Tensor,
        patch_pos_ids: torch.Tensor | None = None,
        return_raster: bool = False,
    ) -> tuple:
        """Returns (pooled connector features, pre-pooling ViT features for the grounding head),
        plus the `[batch, n_crops*n_patch, dim]` ViT raster when `return_raster`."""
        # image_features shape:
        # (batch_size, num_crops(=num_image), num_patch, nximage_emb_dim)
        batch_size, num_image = images.shape[:2]
        images = images.to(device=self.device)
        if images.dtype == torch.uint8:
            images = images.float() / 255.0 * 2 - 1   # SigLIP normalization, as transformers' processor
        images = images.to(dtype=self.dtype)
        image_features = self.encode_image(images)

        dim = image_features.shape[-1]
        valid = token_pooling >= 0
        valid_token = torch.any(valid, -1)

        # Use `token_pooling` to arange the features for image pooling
        batch_idx = torch.arange(
            token_pooling.shape[0],
            dtype=torch.long,
            device=token_pooling.device,
        )
        batch_idx = torch.tile(
            batch_idx.view(batch_size, 1, 1),
            [1, token_pooling.shape[1], token_pooling.shape[2]],
        )

        flat_features = image_features.reshape(batch_size, -1, dim)
        if self.subpatch_pos_embed is not None:
            if patch_pos_ids is None:
                raise ValueError("subpatch_pos_embed requires patch_pos_ids")
            # Before the gather, so the pooled features and the dense ones the grounding head keys
            # off both carry it.
            pos = self.subpatch_pos_embed(
                patch_pos_ids.reshape(batch_size, -1, 3).clamp(min=0))
            flat_features = flat_features + pos.to(dtype=flat_features.dtype)

        # Now [batch, num_features, num_pooled_patches, dim]
        to_pool = flat_features[batch_idx, torch.clip(token_pooling, 0)]
        to_pool = to_pool * valid.to(self.dtype)[:, :, :, None]

        # Grounding: the head's sub-patch and location keys are projections of the ViT features as
        # they are *here* -- after the validity mask, before the positional embedding and before the
        # connector. Matches the native ImageCache.vit_features and transformers.
        vit_features = to_pool

        to_pool = to_pool.reshape([-1, token_pooling.shape[-1], dim])
        to_pool_mask = valid.reshape([-1, valid.shape[-1]])

        # Molmo3: the pos embed is added to the already-zeroed tensor and is NOT re-zeroed when
        # pooling_attention_mask is set, so it leaks into the query by design.
        if self.positional_embeddings is not None:
            to_pool = self.positional_embeddings(to_pool)

        if self.adapter_config.pooling_attention_mask:
            attn_mask = to_pool_mask.reshape([-1, 1, 1, to_pool_mask.shape[-1]])
        else:
            attn_mask = None
            to_pool = to_pool * to_pool_mask.to(to_pool.dtype)[:, :, None]

        # Molmo3: always a masked mean; Molmo2 branches to a plain mean here.
        denom = to_pool_mask.view(-1, to_pool.shape[-2]).float().sum(-1)
        denom = torch.where(denom == 0, torch.ones_like(denom), denom)
        query = to_pool.sum(-2, keepdim=True) / denom[:, None, None].to(to_pool.dtype)

        pooled_features = self.image_pooling_2d(query, to_pool, attn_mask=attn_mask)

        # MLP layer to map the feature.
        pooled_features = self.image_projector(pooled_features)
        if self.post_norm is not None:
            pooled_features = self.post_norm(pooled_features)
        pooled_features = pooled_features.reshape(
            [batch_size, -1, pooled_features.shape[-1]]
        )
        pooled = pooled_features.view(-1, pooled_features.shape[-1])[valid_token.flatten()]
        if return_raster:
            return pooled, vit_features, flat_features
        return pooled, vit_features

    def load_weights(self, weights: Iterable[tuple[str, torch.Tensor]]) -> set[str]:
        loader = AutoWeightsLoader(self)
        return loader.load_weights(weights, mapper=self.hf_to_vllm_mapper)


class Molmo3Attention(nn.Module):
    """Molmo3's LLM Attention."""

    def __init__(
        self,
        config: TextConfig,
        rope_parameters: dict[str, Any],
        cache_config: CacheConfig | None = None,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()
        self.hidden_size = config.hidden_size
        self.tp_size = get_tensor_model_parallel_world_size()
        self.total_num_heads = config.num_attention_heads

        assert self.hidden_size % self.total_num_heads == 0
        assert self.total_num_heads % self.tp_size == 0

        self.num_heads = self.total_num_heads // self.tp_size
        self.total_num_kv_heads = config.num_key_value_heads
        if self.total_num_kv_heads >= self.tp_size:
            assert self.total_num_kv_heads % self.tp_size == 0
        else:
            assert self.tp_size % self.total_num_kv_heads == 0
        self.num_kv_heads = max(1, self.total_num_kv_heads // self.tp_size)
        self.head_dim = config.head_dim

        self.q_size = self.num_heads * self.head_dim
        self.kv_size = self.num_kv_heads * self.head_dim
        self.max_position_embeddings = config.max_position_embeddings
        self.rope_theta = config.rope_theta

        # Attention input projection. Projects x -> (q, k, v)
        self.qkv_proj = QKVParallelLinear(
            self.hidden_size,
            self.head_dim,
            self.total_num_heads,
            self.total_num_kv_heads,
            bias=config.qkv_bias,
            quant_config=quant_config,
        )

        self.tp_rank: int | None = None
        self.k_norm: nn.Module | None = None
        self.q_norm: nn.Module | None = None
        self.qk_norm_type: str | None = None
        if config.use_qk_norm:
            k_norm_size = (
                self.head_dim
                if config.qk_norm_type == "qwen3"
                else self.total_num_kv_heads * self.head_dim
            )
            self.tp_rank = get_tensor_model_parallel_rank()
            self.k_norm = RMSNorm(k_norm_size, eps=config.layer_norm_eps)
            q_norm_size = (
                self.head_dim
                if config.qk_norm_type == "qwen3"
                else self.total_num_heads * self.head_dim
            )
            self.q_norm = RMSNorm(q_norm_size, eps=config.layer_norm_eps)
            self.qk_norm_type = config.qk_norm_type
        # Rotary embeddings. Rope scaling is only applied on full attention layers.
        layer_idx = extract_layer_index(prefix)
        if (
            config.rope_scaling_layers is not None
            and layer_idx not in config.rope_scaling_layers
        ):
            rope_theta = rope_parameters["rope_theta"]
            rope_parameters = {"rope_type": "default", "rope_theta": rope_theta}
        self.rotary_emb = get_rope(
            self.head_dim,
            max_position=self.max_position_embeddings,
            rope_parameters=rope_parameters,
        )
        self.scaling = self.head_dim**-0.5
        self.attn = Attention(
            self.num_heads,
            self.head_dim,
            self.scaling,
            num_kv_heads=self.num_kv_heads,
            cache_config=cache_config,
            quant_config=quant_config,
            prefix=f"{prefix}.attn",
        )

        # Attention output projection.
        self.o_proj = RowParallelLinear(
            self.total_num_heads * self.head_dim,
            self.hidden_size,
            bias=False,
            quant_config=quant_config,
        )

    def _apply_qk_norm(
        self,
        q: torch.Tensor,
        k: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        if self.tp_size > 1:
            q = tensor_model_parallel_all_gather(q.contiguous())
            k = tensor_model_parallel_all_gather(k.contiguous())
        q = self.q_norm(q)
        k = self.k_norm(k)
        if self.tp_size > 1:
            splitter = partial(split_tensor_along_last_dim, num_partitions=self.tp_size)
            q = splitter(q)[self.tp_rank]
            k = splitter(k)[self.tp_rank]
        return q, k

    def forward(
        self,
        positions: torch.Tensor,
        hidden_states: torch.Tensor,
        **kwargs: object,
    ) -> torch.Tensor:
        qkv, _ = self.qkv_proj(hidden_states)
        q, k, v = qkv.split([self.q_size, self.kv_size, self.kv_size], dim=-1)
        if (
            self.q_norm is not None
            and self.k_norm is not None
            and self.qk_norm_type == "olmo"
        ):
            q, k = self._apply_qk_norm(q, k)
        elif self.q_norm is not None and self.k_norm is not None:
            q_by_head = q.view(
                *q.shape[:-1],
                q.shape[-1] // self.head_dim,
                self.head_dim,
            )
            q_by_head = self.q_norm(q_by_head)
            q = q_by_head.view(q.shape)
            k_by_head = k.view(
                *k.shape[:-1],
                k.shape[-1] // self.head_dim,
                self.head_dim,
            )
            k_by_head = self.k_norm(k_by_head)
            k = k_by_head.view(k.shape)
        q, k = self.rotary_emb(positions, q, k)
        attn_output = self.attn(q, k, v)

        output, _ = self.o_proj(attn_output)
        return output


class LanguageModelMLP(nn.Module):
    """Molmo3's LLM mlp."""

    def __init__(
        self,
        input_dim: int,
        intermediate_size: int,
        hidden_act: str,
        quant_config: QuantizationConfig | None = None,
    ) -> None:
        super().__init__()

        self.up_gate_proj = MergedColumnParallelLinear(
            input_dim,
            [intermediate_size] * 2,
            bias=False,
            quant_config=quant_config,
        )
        # Activation function.
        assert hidden_act == "silu"
        self.act_fn = MulAndSilu()
        # Feed-forward output projection.
        self.down_proj = RowParallelLinear(
            intermediate_size,
            input_dim,
            bias=False,
            quant_config=quant_config,
        )

    def forward(
        self,
        x: torch.Tensor,
    ) -> torch.Tensor:
        up_gate, _ = self.up_gate_proj(x)
        x = self.act_fn(up_gate)
        x, _ = self.down_proj(x)
        return x


class Molmo3DecoderLayer(nn.Module):
    def __init__(
        self,
        config: TextConfig,
        rope_parameters: dict[str, Any],
        cache_config: CacheConfig | None = None,
        quant_config: QuantizationConfig | None = None,
        prefix: str = "",
    ) -> None:
        super().__init__()
        # Attention block.
        self.self_attn = Molmo3Attention(
            config,
            rope_parameters,
            cache_config,
            quant_config,
            prefix=f"{prefix}.self_attn",
        )

        # MLP block.
        self.mlp = LanguageModelMLP(
            config.hidden_size,
            config.intermediate_size,
            config.hidden_act,
            quant_config,
        )

        # LayerNorm
        self.input_layernorm = RMSNorm(config.hidden_size, eps=config.layer_norm_eps)
        self.post_attention_layernorm = RMSNorm(
            config.hidden_size,
            eps=config.layer_norm_eps,
        )

    def forward(
        self,
        positions: torch.Tensor,
        hidden_states: torch.Tensor,
        residual: torch.Tensor | None,
        **kwargs: object,
    ) -> tuple[torch.Tensor, tuple[torch.Tensor, torch.Tensor] | None]:
        # Self Attention
        if residual is None:
            residual = hidden_states
            hidden_states = self.input_layernorm(hidden_states)
        else:
            hidden_states, residual = self.input_layernorm(hidden_states, residual)
        hidden_states = self.self_attn(
            positions=positions,
            hidden_states=hidden_states,
            **kwargs,
        )

        hidden_states, residual = self.post_attention_layernorm(hidden_states, residual)
        hidden_states = self.mlp(hidden_states)
        return hidden_states, residual


class Molmo3DecoderNormAfterLayer(Molmo3DecoderLayer):
    def forward(
        self,
        positions: torch.Tensor,
        hidden_states: torch.Tensor,
        residual: torch.Tensor | None,
        **kwargs: object,
    ) -> tuple[torch.Tensor, tuple[torch.Tensor, torch.Tensor] | None]:
        # Self Attention
        residual = hidden_states
        hidden_states = self.self_attn(
            positions=positions,
            hidden_states=hidden_states,
            **kwargs,
        )

        hidden_states = self.input_layernorm(hidden_states)
        hidden_states = hidden_states + residual
        residual = hidden_states

        hidden_states = self.mlp(hidden_states)
        hidden_states = self.post_attention_layernorm(hidden_states)
        hidden_states = hidden_states + residual
        residual = None
        return hidden_states, residual


@support_torch_compile
class Molmo3TextModel(nn.Module, SupportsQuant):
    def __init__(self, *, vllm_config: VllmConfig, prefix: str = ""):
        super().__init__()

        config = vllm_config.model_config.hf_config
        cache_config = vllm_config.cache_config
        quant_config = vllm_config.quant_config

        self.config = config

        if hasattr(config, "text_config"):
            hf_text_config = config.text_config
        else:
            hf_text_config = config.llm_config

        kwargs = {}
        for field in fields(TextConfig):
            kwargs[field.name] = getattr(hf_text_config, field.name)
        text_config = TextConfig(**kwargs)

        # The config's `vocab_size` already counts the additional rows
        self.embedding_size = text_config.vocab_size
        self.embed_tokens = VocabParallelEmbedding(
            self.embedding_size,
            text_config.hidden_size,
            quant_config=quant_config,
        )

        decoder_layer = (
            Molmo3DecoderNormAfterLayer
            if text_config.norm_after
            else Molmo3DecoderLayer
        )
        self.start_layer, self.end_layer, self.layers = make_layers(
            text_config.num_hidden_layers,
            lambda prefix: decoder_layer(
                text_config,
                hf_text_config.rope_parameters,
                cache_config=cache_config,
                quant_config=quant_config,
                prefix=prefix,
            ),
            prefix=f"{prefix}.layers",
        )

        self.norm = RMSNorm(text_config.hidden_size, eps=text_config.layer_norm_eps)

        # Grounding: set by forward() on the last PP rank, see the note there.
        self.pre_norm_hidden_states: torch.Tensor | None = None

        self.make_empty_intermediate_tensors = make_empty_intermediate_tensors_factory(
            ["hidden_states", "residual"],
            text_config.hidden_size,
        )

    def embed_input_ids(self, input_ids: torch.Tensor) -> torch.Tensor:
        return self.embed_tokens(input_ids)

    def forward(
        self,
        input_ids: torch.Tensor | None,
        positions: torch.Tensor,
        intermediate_tensors: IntermediateTensors | None = None,
        inputs_embeds: torch.Tensor | None = None,
        **kwargs: object,
    ) -> torch.Tensor:
        if get_pp_group().is_first_rank:
            if inputs_embeds is not None:
                hidden_states = inputs_embeds
            else:
                hidden_states = self.embed_tokens(input_ids)
            residual = None
        else:
            assert intermediate_tensors is not None
            hidden_states = intermediate_tensors["hidden_states"]
            residual = intermediate_tensors["residual"]

        # Apply blocks one-by-one.
        for layer in islice(self.layers, self.start_layer, self.end_layer):
            hidden_states, residual = layer(
                positions,
                hidden_states,
                residual,
                **kwargs,
            )
        if not get_pp_group().is_last_rank:
            return IntermediateTensors(
                {"hidden_states": hidden_states, "residual": residual}
            )
        # Grounding: the head reads the hidden state *before* ln_f, through its own x_norm. The
        # fused RMSNorm already returns it as its second value (hidden_states + residual), which
        # the text-only fork discards. Stashed on the module rather than returned so the return
        # type stays a plain tensor, which is what the runner and the PP path expect.
        if residual is not None:
            hidden_states, pre_norm_hidden_states = self.norm(hidden_states, residual)
        else:
            pre_norm_hidden_states = hidden_states
            hidden_states = self.norm(hidden_states)
        self.pre_norm_hidden_states = pre_norm_hidden_states
        return hidden_states

    def load_weights(self, weights: Iterable[tuple[str, torch.Tensor]]) -> set[str]:
        return AutoWeightsLoader(self).load_weights(weights)


def _seconds_ms(frame_times: torch.Tensor | None, rows: int, device) -> torch.Tensor:
    """`[rows, 2]` (whole seconds, milliseconds) per row; zeros when there are no frame times."""
    if frame_times is None:
        return torch.zeros([rows, 2], dtype=torch.long, device=device)
    ms = torch.round(frame_times.double() * 1000).long().to(device)
    return torch.stack([ms // 1000, ms % 1000], dim=-1)


def _grounding_payload(
    spans: list[tuple[int, int]],
    triples: list,
    masks: list,
    preprocessor_metadata: list,
    mask_anchors: list,
    no_points: list | None = None,
    ) -> dict[str, list] | None:
    """Pack this step's per-row grounding outputs into the payload, as lists in batch order.

    A list is the routing-safe encoding: the runner indexes lists by request index, whereas a
    stacked tensor is only sliced per request when its leading dimension happens to equal the
    step's row count (utils/mm_outputs.py:to_payload_element) -- true for decode steps but not
    for prefill. Emitting only what this step produced keeps the payload small; the output
    processor concatenates along dim 0 across steps, so the caller ends up with every point and
    mask.
    """
    triples_per_request, masks_per_request, anchors_per_request = [], [], []
    metadata_per_request, any_metadata = [], False
    any_triples = any_masks = False
    no_point_per_request = [
        torch.tensor([p] if p is not None else [], dtype=torch.float32)
        for p in (no_points or [None] * len(spans))]
    for index in range(len(spans)):
        triple = triples[index]
        mask = masks[index]
        # The image preprocessor's layout (crop geometry and pooling map), so a consumer can decode
        # triples and masks without the image or the processor. It still goes out under `crop_*`
        # keys, which is the client-facing contract `crop_metadata_from_payload` reads. Only a
        # prime produces it, and a prime runs in this same forward, so this is the one step that
        # can send it -- the payload rides the tensor channel and CONCAT_DIM0-accumulates, so a
        # second copy would be appended rather than replace. (A preempted request that re-primes
        # does send a second copy; `crop_metadata_from_payload` dedupes that.)
        metadata = preprocessor_metadata[index]
        metadata_per_request.append(metadata)
        any_metadata |= metadata is not None
        # At most one of each per request per step: a step samples one token per request.
        if triple is not None:
            triples_per_request.append(
                torch.as_tensor(np.asarray(triple)[None], dtype=torch.int32))
            any_triples = True
        else:
            triples_per_request.append(torch.zeros([0, 3], dtype=torch.int32))
        if mask is not None:
            masks_per_request.append(mask[None].float().cpu())
            anchors_per_request.append(
                torch.tensor([mask_anchors[index] or 0], dtype=torch.int32))
            any_masks = True
        else:
            masks_per_request.append(torch.zeros([0], dtype=torch.float32))
            anchors_per_request.append(torch.zeros([0], dtype=torch.int32))

    payload: dict[str, list[torch.Tensor]] = {}
    if any(len(p) for p in no_point_per_request):
        # The first patch decision's end-of-points probability, sent once per request
        payload["no_point"] = no_point_per_request
    if any_triples:
        payload["point_triples"] = triples_per_request
    if any_masks:
        payload["mask_scores"] = masks_per_request
        # Parallel to mask_scores, one anchor per mask, so the client can place each on its image.
        payload["mask_anchors"] = anchors_per_request
    if any_metadata:
        # One key per entry rather than a nested dict: the wire field is typed
        # `dict[str, torch.Tensor] | None`. Each key is a *list* indexed by request
        # (`to_payload_element`), which also stops a bare tensor being sliced as if its first
        # dimension were the batch's.
        # Each entry is `(metas, image_ids)` from one absorb, so the ids say which images these
        # are -- a later chunk's images carry higher ids and the client joins them by id.
        packed = [None if meta is None else pack_crop_metadata(meta[0], meta[1])
                  for meta in metadata_per_request]
        for key in CROP_PAYLOAD_KEYS:
            payload[f"crop_{key}"] = [
                None if meta is None else meta[key] for meta in packed]
    return payload or None


@MULTIMODAL_REGISTRY.register_processor(
    Molmo3MultiModalProcessor,
    info=Molmo3ProcessingInfo,
    dummy_inputs=Molmo3DummyInputsBuilder,
)
class Molmo3ForConditionalGeneration(
    nn.Module, SupportsMultiModal, SupportsPP, SupportsLoRA, SupportsQuant
):
    # Grounding: keep the raw token ids in `forward`. A multimodal model is normally called with
    # `input_ids=None` because the runner supplies `inputs_embeds`, but `_prepare_mm_inputs`
    # (v1/worker/gpu_model_runner.py:3482) passes them through when a model asks -- and the head
    # needs them twice, to find the image positions when priming and to dispatch on the token being
    # fed. Costs a slice of a buffer the runner already keeps.
    requires_raw_input_tokens = True

    hf_to_vllm_mapper = WeightsMapper(
        orig_to_new_substr={
            # vision backbone mapping
            "image_pooling_2d.wq": "image_pooling_2d.q_proj",
            "image_pooling_2d.wk": "image_pooling_2d.k_proj",
            "image_pooling_2d.wv": "image_pooling_2d.v_proj",
            "image_pooling_2d.wo": "image_pooling_2d.o_proj",
            "image_projector.w1": "image_projector.gate_proj",
            "image_projector.w3": "image_projector.up_proj",
            "image_projector.w2": "image_projector.down_proj",
            # language backbone mapping
            "att_proj": "qkv_proj",
            "attn_out": "o_proj",
            "q_norm": "q_norm",
            "k_norm": "k_norm",
            "ff_proj": "up_gate_proj",
            "ff_out": "down_proj",
            "attn_norm": "input_layernorm",
            "ff_norm": "post_attention_layernorm",
        },
        orig_to_new_prefix={
            # vision backbone mapping
            "model.vision_backbone.": "vision_backbone.",
            # language backbone mapping
            "model.transformer.blocks.": "model.layers.",
            "model.transformer.ln_f.": "model.norm.",
            # Grounding: flat under `model.` in the checkpoint, gathered into one module here.
            "model.x_norm.": "grounding.x_norm.",
            "model.patch_k.": "grounding.patch_k.",
            "model.subpatch_loc_k.": "grounding.subpatch_loc_k.",
            "model.patch_q.": "grounding.patch_q.",
            "model.subpatch_q.": "grounding.subpatch_q.",
            "model.loc_q.": "grounding.loc_q.",
            "model.mask_q.": "grounding.mask_q.",
            "model.build_subpatch_embeddings.": "grounding.build_subpatch_embeddings.",
            "model.subpatch_hidden.": "grounding.subpatch_hidden.",
            "model.build_location_embeddings.": "grounding.build_location_embeddings.",
            "model.subpatch_conv.": "grounding.subpatch_conv.",
            "model.mask_affinity.": "grounding.mask_affinity.",
        },
    )

    packed_modules_mapping = {
        "qkv_proj": ["qkv_proj"],
        "up_gate_proj": ["up_gate_proj"],  # language model
        "merged_qkv": ["wq", "wk", "wv"],  # vision backbone
        "merged_kv": ["k_proj", "v_proj"],  # image_pooling_2d
        "merged_linear": ["gate_proj", "up_proj"],  # image_projector
    }

    # Grounding: tells the omni runner that forward returns an OmniOutput whose multimodal_outputs
    # should be collected per request (worker/gpu_model_runner.py:extract_multimodal_outputs).
    have_multimodal_outputs = True

    # Grounding: ask for `request_sample_eligible` in the forward kwargs -- "this request's prefill
    # completes on this step", which is where the head has to run for the first predicted token.
    requires_request_sample_eligibility = True

    # Grounding: only the grounding registers belong on the wire, not the request's hidden states
    # ([total_rows, 2560], ~8 MB fp32 for a short response). This flag suppresses the runner's staged
    # CPU copy, which leaves `_resolve_req_hidden_states` with nothing to slice, so the payload's
    # `hidden` key -- surfaced to the caller as `latent` -- is omitted.
    #
    # It only works in combination with prefix caching being off: the omni prefix cache supplies
    # `combined_hidden_states`, which that function prefers over the staged copy, and the hidden
    # states came back regardless while caching was enabled. Re-enabling prefix caching would put
    # them back on the wire.
    omni_pooler_payload_include_hidden = False

    @classmethod
    def get_placeholder_str(cls, modality: str, i: int) -> str | None:
        if modality.startswith("image"):
            return IMAGE_PROMPT
        if modality.startswith("video"):
            return VIDEO_PROMPT

        raise ValueError("Only image or video modality is supported")

    def __init__(self, *, vllm_config: VllmConfig, prefix: str = ""):
        super().__init__()
        config = vllm_config.model_config.hf_config
        quant_config = vllm_config.quant_config
        multimodal_config = vllm_config.model_config.multimodal_config
        self.config = config
        self.multimodal_config = multimodal_config

        kwargs = {}
        for field in fields(VitConfig):
            kwargs[field.name] = getattr(config.vit_config, field.name)
        vit_config = VitConfig(**kwargs)

        kwargs = {}
        for field in fields(AdapterConfig):
            # Tolerant of checkpoints converted before the Molmo3 connector fields existed.
            if hasattr(config.adapter_config, field.name):
                kwargs[field.name] = getattr(config.adapter_config, field.name)
        adapter_config = AdapterConfig(**kwargs)

        with self._mark_tower_model(vllm_config, {"image", "video"}):
            self.vision_backbone = Molmo3VisionBackbone(
                vit_config,
                adapter_config,
                quant_config,
                prefix=maybe_prefix(prefix, "vision_backbone"),
                subpatch_pos_embed=getattr(config, "subpatch_pos_embed", False),
            )

        with self._mark_language_model(vllm_config):
            self.model = Molmo3TextModel(
                vllm_config=vllm_config,
                prefix=maybe_prefix(prefix, "model"),
            )

        self.img_patch_id = config.image_patch_id
        # Molmo3's global/thumbnail crop emits <im_low> rather than <im_patch>, and those positions
        # receive connector features too.
        self.img_low_res_id = config.image_low_res_id
        self.shared_low_high_embedding = getattr(config, "shared_low_high_embedding", True)
        self.add_image_features = getattr(config, "add_image_features", True)

        if hasattr(config, "text_config"):
            hf_text_config = config.text_config
        else:
            hf_text_config = config.llm_config

        # Logits cover cat([embedding, new_embedding]), all `vocab_size` rows
        self.lm_vocab_size = hf_text_config.vocab_size
        self.lm_head = ParallelLMHead(
            self.lm_vocab_size,
            hf_text_config.hidden_size,
            quant_config=quant_config,
        )
        self.logits_processor = LogitsProcessor(self.lm_vocab_size)
        # Video pools 3x3 where images pool 2x2. The hand-off and image store hold the larger
        # sub-patch count, and image rows are padded to it after the connector.
        pooling_size, video_pooling = IMAGE_POOLING, VIDEO_POOLING
        self.image_pool_size = pooling_size[0] * pooling_size[1]
        self.video_vit_grid = (config.vision_config.grid_size, config.vision_config.grid_size)
        self.grounding = Molmo3GroundingHead(
            config, hf_text_config.layer_norm_eps, pooling_size=pooling_size)

        pool_size = max(self.image_pool_size, int(video_pooling[0]) * int(video_pooling[1]))
        self.grounding.raster_per_token = max(self.grounding.raster_per_token, pool_size)
        q, s, l = config.point_query_dims

        # Fail at startup rather than degrade: the grounding hand-off assumes one worker sees a
        # request's whole step. Pipeline parallelism splits the forward across processes -- the
        # columns split off in embed_input_ids would live on the first stage while the head runs on
        # the last -- and speculative decoding makes decode spans multi-token, breaking the
        # one-grounding-token-per-step state machine that resolve() implements.
        if vllm_config.parallel_config.pipeline_parallel_size != 1:
            raise NotImplementedError(
                "Molmo3 grounding does not support pipeline parallelism: embed_input_ids and the "
                "grounding head must run in the same worker")
        if vllm_config.speculative_config is not None:
            raise NotImplementedError(
                "Molmo3 grounding does not support speculative decoding: it resolves exactly one "
                "grounding token per decode step")

        # Width of the tensor we use to pass image features, ViT features, and image metadata
        # from `embed_multimodal` to `embed_input_ids`
        # Per image-token row: connector output, compressed ViT features, validity mask, then the
        # crop-metadata integers -- token_pooling, image_grids, the source size and the image index,
        # all `encode_ints`-encoded because the columns ride the (possibly bf16) embeddings. The
        # per-image scalars are replicated across the image's rows; the index is what separates one
        # image's rows from the next's when a request carries several.
        self.grounding_hand_off_width = (
            hf_text_config.hidden_size + pool_size * config.subpatch_dim + pool_size
            + INDEX_DIGITS * pool_size + 8 + 4 + 4 + self._raster_hand_off_width(pool_size) + 2)

        # Used to side-channel to the grounding-features from `embed_input_ids` to
        # `forward` since vLLM does not give us an API channel to do this
        self._step_grounding_features: torch.Tensor | None = None
        self._step_extended_rows: list | None = None

        # Where the per-image-token grounding features live. Host memory by default: the head reads
        # them sparsely (see Molmo3CpuImageStore), and keeping them off the GPU keeps them out of
        # `gpu_memory_utilization`'s budget, which the startup profile cannot see them in. The KV
        # cache group is still available -- it keeps the features on the GPU and inside admission
        # control, at ~18 KB per token position.
        layout = ImageCacheLayout(
            pool_size=pool_size,
            d_vit=config.subpatch_dim,
            d_model=hf_text_config.hidden_size,
            q=q, s=s, l=l,
            n_locations=config.n_locations,
            diffusion_width=self.grounding.diffusion_width,
        )
        store = os.environ.get("MOLMO3_GROUNDING_STORE", "cpu")
        if store == "kv":
            self.image_cache = Molmo3ImageCache(
                vllm_config,
                prefix=maybe_prefix(
                    prefix, f"grounding_image.{hf_text_config.num_hidden_layers}"),
                layout=layout,
            )
        elif store == "cpu":
            # No KV cache group is created at all in this mode, so nothing is reserved for it.
            self.image_cache = Molmo3CpuImageStore(layout)
        else:
            raise ValueError(
                f"MOLMO3_GROUNDING_STORE={store!r}; expected 'cpu' or 'kv'")

        # Used to side-channel to compute_logits what the head resolved this step (the patch /
        # sub-patch / location argmax, not the token the LM predicted), so it can hard-mask the
        # next token's logits. Each entry carries its batch row, because the head does not run for
        # every row `compute_logits` receives (see the row check there).
        self._step_sampled: list[tuple[int, int, dict]] = []
        self._step_num_rows = 0
        # Built on first use, because the device is not settled at construction time.
        self._grounding_ids_tensor: torch.Tensor | None = None

        self.make_empty_intermediate_tensors = (
            self.model.make_empty_intermediate_tensors
        )

    @property
    def dtype(self):
        return next(self.parameters()).dtype

    def _parse_and_validate_image_input(
        self,
        **kwargs: object,
    ) -> Molmo3ImageInputs | None:
        pixel_values = kwargs.pop("pixel_values", None)
        if pixel_values is None:
            return None

        token_pooling = kwargs.pop("image_token_pooling", None)
        num_pooled_patches = kwargs.pop("image_num_pooled_patches", None)
        num_patches = kwargs.pop("image_num_patches", None)
        image_tokens = kwargs.pop("image_tokens", None)
        num_image_tokens = kwargs.pop("num_image_tokens", None)
        image_grids = kwargs.pop("image_grids", None)
        original_sizes = kwargs.pop("image_original_sizes", None)

        accum_patches = [0] + num_patches.cumsum(dim=0)[:-1].tolist()
        patch_offset = 0
        new_token_pooling = token_pooling.clone()
        for i, n in enumerate(num_pooled_patches):
            cur_slice = token_pooling[patch_offset : patch_offset + n]
            index_offset = int(accum_patches[i])
            new_token_pooling[patch_offset : patch_offset + n] = torch.where(
                cur_slice >= 0,
                cur_slice + index_offset,
                cur_slice,
            )
            patch_offset += n

        return Molmo3ImageInputs(
            pixel_values=pixel_values,
            token_pooling=new_token_pooling,
            num_pooled_patches=num_pooled_patches,
            num_patches=num_patches,
            image_tokens=image_tokens,
            num_image_tokens=num_image_tokens,
            image_grids=image_grids,
            original_sizes=original_sizes,
            # Absent for a checkpoint without `subpatch_pos_embed`; the backbone raises if the
            # module is built and these did not arrive, rather than silently skipping the add.
            patch_pos_ids=kwargs.pop("image_patch_pos_ids", None),
        )

    def _parse_and_validate_video_input(
        self,
        **kwargs: object,
    ) -> Molmo3VideoInputs | None:
        pixel_values_videos = kwargs.pop("pixel_values_videos", None)
        if pixel_values_videos is None:
            return None

        token_pooling = kwargs.pop("video_token_pooling", None)
        num_pooled_patches = kwargs.pop("video_num_pooled_patches", None)
        num_patches = kwargs.pop("video_num_patches", None)
        video_tokens = kwargs.pop("video_tokens", None)
        num_video_tokens = kwargs.pop("num_video_tokens", None)

        accum_patches = [0] + num_patches.cumsum(dim=0)[:-1].tolist()
        patch_offset = 0
        new_token_pooling = token_pooling.clone()
        for i, n in enumerate(num_pooled_patches):
            cur_slice = token_pooling[patch_offset : patch_offset + n]
            index_offset = int(accum_patches[i])
            new_token_pooling[patch_offset : patch_offset + n] = torch.where(
                cur_slice >= 0,
                cur_slice + index_offset,
                cur_slice,
            )
            patch_offset += n

        return Molmo3VideoInputs(
            pixel_values_videos=pixel_values_videos,
            token_pooling=new_token_pooling,
            num_pooled_patches=num_pooled_patches,
            video_tokens=video_tokens,
            num_video_tokens=num_video_tokens,
            patch_pos_ids=kwargs.pop("video_patch_pos_ids", None),
            num_frames=kwargs.pop("video_num_crops"),
            timestamps=kwargs.pop("video_timestamps"),
            original_sizes=kwargs.pop("video_original_sizes"),
        )

    def _parse_and_validate_multimodal_inputs(self, **kwargs: object) -> dict:
        modalities = {}

        for input_key in kwargs:
            if input_key in ("pixel_values",) and "images" not in modalities:
                modalities["images"] = self._parse_and_validate_image_input(**kwargs)
            if input_key in ("pixel_values_videos",) and "videos" not in modalities:
                modalities["videos"] = self._parse_and_validate_video_input(**kwargs)
        return modalities

    def _process_image_input(
        self,
        image_input: Molmo3ImageInputs,
    ) -> tuple[torch.Tensor, ...]:
        pixel_values = image_input["pixel_values"]
        token_pooling = image_input["token_pooling"]
        num_pooled_patches = image_input["num_pooled_patches"]
        image_tokens = image_input["image_tokens"]
        num_image_tokens = image_input["num_image_tokens"]

        patch_pos_ids = image_input.get("patch_pos_ids")
        image_features_flat, vit_features, raster = self.vision_backbone(
            images=pixel_values.unsqueeze(0),
            token_pooling=token_pooling.unsqueeze(0),
            patch_pos_ids=None if patch_pos_ids is None else patch_pos_ids.unsqueeze(0),
            return_raster=True,
        )
        vit_features = self.grounding.compress_vit_features(vit_features)
        raster_outputs = self.grounding.raster_features(raster, token_pooling)
        del raster
        # Padded only now: the connector's per-window position embedding must see the image's own
        # pooling width, as native does
        pad = self.image_cache.layout.pool_size - token_pooling.shape[-1]
        if pad:
            token_pooling = F.pad(token_pooling, [0, pad], value=-1)
            vit_features = F.pad(vit_features, [0, 0, 0, pad])
            if "conv_features" in raster_outputs:
                raster_outputs["conv_features"] = F.pad(
                    raster_outputs["conv_features"], [0, 0, 0, pad])

        if os.environ.get("MOLMO3_OMNI_DEBUG") == "1":
            # Counting these against the number of requests is how to tell a cache hit from a miss:
            # on a hit this never runs and the head's columns come back from the encoder cache.
            print(
                f"[molmo3] encoder ran for {int(num_pooled_patches.sum())} pooled patches",
                flush=True,
            )

        assert len(image_features_flat) == num_pooled_patches.sum()
        image_features_list = image_features_flat.split(
            num_pooled_patches.tolist(), dim=0
        )
        image_tokens_list = image_tokens.split(num_image_tokens.tolist(), dim=0)
        # Grounding: the head's image-side inputs, split the same way, to ride along with the
        # embeddings (see `_grounding_hand_off_columns`).
        vit_features_list = vit_features[0].split(num_pooled_patches.tolist(), dim=0)
        valid_list = (token_pooling >= 0).split(num_pooled_patches.tolist(), dim=0)
        token_pooling_list = token_pooling.split(num_pooled_patches.tolist(), dim=0)
        image_grids = image_input["image_grids"]
        original_sizes = image_input["original_sizes"]
        extras_list = self._raster_hand_off(
            raster_outputs, token_pooling_list, num_pooled_patches, image_input["num_patches"])

        out = []
        for index, (image_features_i, image_tokens_i, vit_features_i, valid_i) in enumerate(zip(
            image_features_list, image_tokens_list, vit_features_list, valid_list
        )):
            out_features = self._embed_image_block(image_tokens_i)
            mask = self._is_feature_token(image_tokens_i)
            out_features[mask] = self._combine_image_features(
                out_features[mask], image_features_i)
            out.append(torch.cat([
                out_features,
                self._grounding_hand_off_columns(
                    mask, image_features_i, vit_features_i, valid_i,
                    token_pooling_list[index], image_grids[index], original_sizes[index],
                    out_features, raster_columns=extras_list[index]),
            ], dim=-1))
        return tuple(out)

    def _raster_hand_off(self, raster_outputs, token_pooling_list, num_pooled_patches,
                         num_patches) -> list:
        """Per image, the hand-off columns for what the head reads off the ViT raster.

        Each is a `[P_i, width]` tensor (width 0 when the model has neither module): the
        `subpatch_conv` features, then for mask diffusion the image's weights flattened across its
        rows, each sub-patch's raster position within the image, and the image's crop count.
        """
        n_images = len(token_pooling_list)
        parts = [[] for _ in range(n_images)]
        if "conv_features" in raster_outputs:
            conv = raster_outputs["conv_features"].split(num_pooled_patches.tolist(), dim=0)
            for i in range(n_images):
                parts[i].append(conv[i].reshape(conv[i].shape[0], -1))
        if "diffusion_weights" in raster_outputs:
            weights = raster_outputs["diffusion_weights"]
            per_crop = self.config.vit_config.image_num_patch
            per_crop = per_crop[0] * per_crop[1]
            starts = [0] + num_patches.cumsum(0)[:-1].tolist()
            width = self.grounding.diffusion_width
            for i in range(n_images):
                rows = token_pooling_list[i].shape[0]
                c0, n_crops = starts[i] // per_crop, int(num_patches[i]) // per_crop
                blob = weights[c0:c0 + n_crops].reshape(-1)
                if blob.numel() > rows * width:
                    raise ValueError(
                        f"grounding: image {i} has {n_crops} crops for {rows} pooled tokens, more "
                        f"raster than MAX_RASTER_PER_TOKEN leaves room for in its rows")
                blob = F.pad(blob, [0, rows * width - blob.numel()]).reshape(rows, width)
                tp = token_pooling_list[i]
                local = torch.where(tp >= 0, tp - starts[i], tp)
                crops = torch.full([rows, 1], n_crops, dtype=torch.long, device=tp.device)
                parts[i] += [blob, encode_ints(local, INDEX_DIGITS).to(blob.dtype),
                             encode_ints(crops).to(blob.dtype)]
        return [torch.cat(p, dim=-1) if p else None for p in parts]

    def _grounding_hand_off_columns(
        self,
        is_feature_token: torch.Tensor,
        image_features: torch.Tensor,
        vit_features: torch.Tensor,
        valid: torch.Tensor,
        token_pooling: torch.Tensor,
        image_grids: torch.Tensor,
        original_size: torch.Tensor,
        like: torch.Tensor,
        frame_times: torch.Tensor | None = None,
        raster_columns: torch.Tensor | None = None,
    ) -> torch.Tensor:
        """Extra columns carrying the head's image-side inputs alongside the embeddings.

        The head needs `vit_features`, which never enters the embeddings and so cannot be recovered
        from them. Rather than stash it on the module -- which has no request identity, no defence
        against the encoder batching several images into one call, and no answer for a prefill served
        from the encoder cache -- it rides *in* the returned embedding as extra columns and is split
        off again in `embed_input_ids`. That is the channel vLLM does define: the rows arrive already
        aligned to the tokens they describe, so there is nothing to pair up.

        It also means these columns land in `self.encoder_cache` keyed by mm_hash and come back on a
        hit, which is correct -- they are pure functions of the pixels.

        Zero at the structural positions (`<im_start>`, `<im_col>`, ...): those rows need an embedding
        so the bidirectional span stays contiguous, but they are not pooled patches.

        The trailing image-id columns are reserved here and written in `embed_input_ids`; see the
        comment at the `torch.zeros` below for why they cannot be filled at encode time.
        """
        num_patches = image_features.shape[0]
        columns = torch.zeros(
            [like.shape[0], self.grounding_hand_off_width],
            dtype=like.dtype, device=like.device)
        columns[is_feature_token] = torch.cat([
            image_features.reshape(num_patches, -1),
            vit_features.reshape(num_patches, -1),
            valid.to(like.dtype).reshape(num_patches, -1),
            # Integer-valued: encoded so they survive a bf16 embedding buffer exactly. The
            # per-image grids and size are replicated across the image's rows.
            encode_ints(token_pooling, INDEX_DIGITS).to(like.dtype),
            encode_ints(image_grids)[None].expand(num_patches, -1).to(like.dtype),
            encode_ints(original_size)[None].expand(num_patches, -1).to(like.dtype),
            # The row's frame time, for a video, as (seconds, milliseconds): one int would pass
            # `encode_ints`' 65535 ceiling after ~65 s. Zero for an image.
            encode_ints(_seconds_ms(frame_times, num_patches, like.device)).to(like.dtype),
            *([] if raster_columns is None else [raster_columns.to(like.dtype)]),
            # The image-id columns are left zero here and filled in `embed_input_ids`. They cannot
            # be stamped at encode time: this index is a position within *this encoder call*, and
            # the columns are cached by mm_hash, so two images each encoded alone (or served from
            # the cache) both come back stamped 0 and would merge into one group. The item list in
            # `embed_input_ids` is the only place a request's images are separably enumerated.
            torch.zeros([num_patches, 2], dtype=like.dtype, device=like.device),
        ], dim=-1)
        return columns

    def _is_feature_token(self, token_ids: torch.Tensor) -> torch.Tensor:
        return (token_ids == self.img_patch_id) | (token_ids == self.img_low_res_id)

    def _combine_image_features(
        self, text_features: torch.Tensor, image_features: torch.Tensor
    ) -> torch.Tensor:
        """Fold connector features into the image tokens' own embeddings, additively or not."""
        if self.add_image_features:
            return text_features + image_features
        return image_features.to(text_features.dtype)

    def _embed_image_block(self, token_ids: torch.Tensor) -> torch.Tensor:
        """Text embeddings for a whole image block, with <im_low> sharing the <im_patch> row.

        The structural tokens (<im_start>, <im_col>, <im_end>, ...) are marked as embeds so the
        bidirectional span stays contiguous, so an embedding has to be supplied for every position;
        for those, their own text embedding is the right value. <im_low> is remapped first because
        Molmo3 ties it to the <im_patch> row (shared_low_high_embedding) -- it is
        then overwritten with connector features anyway, but keeping the remap means this matches
        the native embedding table lookup if that ever stops being true.
        """
        if self.shared_low_high_embedding:
            token_ids = torch.where(
                token_ids == self.img_low_res_id,
                torch.full_like(token_ids, self.img_patch_id),
                token_ids,
            )
        return self.get_language_model().embed_input_ids(token_ids)

    def _process_video_input(
        self,
        video_input: Molmo3VideoInputs,
    ) -> tuple[torch.Tensor, ...]:
        pixel_values_videos = video_input["pixel_values_videos"]
        token_pooling = video_input["token_pooling"]
        num_pooled_patches = video_input["num_pooled_patches"]
        video_tokens = video_input["video_tokens"]
        num_video_tokens = video_input["num_video_tokens"]

        patch_pos_ids = video_input.get("patch_pos_ids")
        image_features_flat, vit_features, raster = self.vision_backbone(
            images=pixel_values_videos.unsqueeze(0),
            token_pooling=token_pooling.unsqueeze(0),
            patch_pos_ids=None if patch_pos_ids is None else patch_pos_ids.unsqueeze(0),
            return_raster=True,
        )
        vit_features = self.grounding.compress_vit_features(vit_features)
        raster_outputs = self.grounding.raster_features(raster, token_pooling)
        del raster

        assert len(image_features_flat) == num_pooled_patches.sum()
        splits = num_pooled_patches.tolist()
        image_features_list = image_features_flat.split(splits, dim=0)
        vit_features_list = vit_features[0].split(splits, dim=0)
        token_pooling_list = token_pooling.split(splits, dim=0)
        video_tokens_list = video_tokens.split(num_video_tokens.tolist(), dim=0)
        frame_times_list = video_input["timestamps"].split(video_input["num_frames"].tolist())
        vit_h, vit_w = self.video_vit_grid
        extras_list = self._raster_hand_off(
            raster_outputs, token_pooling_list, num_pooled_patches,
            video_input["num_frames"] * vit_h * vit_w)
        out = []
        for index, (image_features_i, video_tokens_i) in enumerate(zip(
            image_features_list, video_tokens_list
        )):
            out_features = self._embed_image_block(video_tokens_i)
            mask = self._is_feature_token(video_tokens_i)
            out_features[mask] = self._combine_image_features(
                out_features[mask], image_features_i)
            frame_times = frame_times_list[index]
            n_frames = frame_times.shape[0]
            # (frames, vit_h, vit_w, 0): the trailing 0 marks a video for the head (see
            # `GroundingImageInputs.frame_times`). Each frame owns an equal run of pooled rows.
            grids = torch.tensor([n_frames, vit_h, vit_w, 0], device=out_features.device)
            out.append(torch.cat([
                out_features,
                self._grounding_hand_off_columns(
                    mask, image_features_i, vit_features_list[index],
                    token_pooling_list[index] >= 0, token_pooling_list[index], grids,
                    video_input["original_sizes"][index], out_features,
                    frame_times=frame_times.repeat_interleave(splits[index] // n_frames),
                    raster_columns=extras_list[index]),
            ], dim=-1))
        return tuple(out)

    def embed_multimodal(self, **kwargs: object) -> MultiModalEmbeddings | None:
        modalities = self._parse_and_validate_multimodal_inputs(**kwargs)
        if not modalities:
            return []

        multimodal_embeddings: tuple[torch.Tensor, ...] = ()

        for modality in modalities:
            if modality == "images":
                image_input = modalities["images"]
                image_embeddings = self._process_image_input(image_input)
                multimodal_embeddings += image_embeddings
            if modality == "videos":
                video_input = modalities["videos"]
                video_embeddings = self._process_video_input(video_input)
                multimodal_embeddings += video_embeddings

        return multimodal_embeddings

    def embed_input_ids(
        self,
        input_ids: torch.Tensor,
        multimodal_embeddings: MultiModalEmbeddings | None = None,
        *,
        is_multimodal: torch.Tensor | None = None,
    ) -> torch.Tensor:
        if os.environ.get("MOLMO3_STATE_PROBE") == "1":
            # A resumed request dies in the embedding gather below with a device-side assert, which
            # poisons the CUDA context and kills the engine core rather than the request. Report the
            # offending ids from the host first: the assert says only "out of bounds", and it fires
            # for a negative id as readily as a too-large one.
            size = self.get_language_model().embedding_size
            bad = torch.nonzero((input_ids < 0) | (input_ids >= size), as_tuple=True)[0]
            print(
                f"[molmo3-probe] embed: tokens={input_ids.shape[0]} "
                f"min={int(input_ids.min())} max={int(input_ids.max())} embedding_size={size} "
                f"mm_rows={0 if is_multimodal is None else int(is_multimodal.sum())} "
                f"out_of_range={bad.shape[0]}"
                + (f" at={bad[:8].tolist()} vals={input_ids[bad[:8]].tolist()}"
                   if bad.shape[0] else ""), flush=True)

        # Extended grounding tokens sit PAST the embedding matrix, so they have to become their
        # base ids before the gather below -- otherwise this is an out-of-bounds read, which the
        # probe above exists to explain. Rewritten in place so everything downstream (`note_chunk`,
        # `_feedback_targets`, the text model) sees ordinary grounding tokens and needs no change;
        # the runner refills this buffer from the request's own ids every step, so the edit does not
        # accumulate. The rows the ids encoded are stashed for `forward`, which is where the
        # per-request state they belong to is reachable -- the same split `_step_grounding_features`
        # uses.
        self._step_extended_rows = self._absorb_extended_input_ids(input_ids)

        inputs_embeds = self._embed_text_input_ids(
            input_ids,
            self.get_language_model().embed_input_ids,
            is_multimodal=is_multimodal,
        )

        self._step_grounding_features = None
        if multimodal_embeddings is None or len(multimodal_embeddings) == 0:
            return inputs_embeds

        if is_multimodal is None:
            raise ValueError(
                "`embed_input_ids` now requires `is_multimodal` arg, "
                "please update your model runner according to "
                "https://github.com/vllm-project/vllm/pull/16229."
            )

        # Grounding: split the head's columns back off before the merge, and scatter them into a
        # row-aligned buffer for this step using the same mask the embeddings are placed by. The
        # runner copies the returned tensor into a preallocated `[num_tokens, d_model]` buffer, so
        # only the embedding part may be returned.
        width = self.config.text_config.hidden_size
        self._step_grounding_features = torch.zeros(
            [inputs_embeds.shape[0], self.grounding_hand_off_width],
            dtype=inputs_embeds.dtype, device=inputs_embeds.device)
        self._step_grounding_features[is_multimodal] = torch.cat(
            [embeds[:, width:] for embeds in multimodal_embeddings], dim=0)

        # Stamp each item's rows with its ordinal in this step's item list -- the last two columns,
        # reserved and left zero by `_grounding_hand_off_columns`. This is the only enumeration that
        # is unique per image: encode-time indices are cached per mm_hash and collide (two images
        # each encoded alone are both 0), and the same image twice in one prompt shares its cached
        # columns entirely. Fragment k's rows are the k-th contiguous run of `is_multimodal`, sized
        # `embeds.shape[0]`, so this needs no request identity -- and `_unpack_grounding_hand_off`
        # only needs the ids to differ between adjacent images, which ordinals guarantee.
        rows = torch.nonzero(is_multimodal, as_tuple=True)[0]
        at = 0
        for ordinal, embeds in enumerate(multimodal_embeddings):
            count = embeds.shape[0]
            stamp = encode_ints(torch.tensor(
                [ordinal], dtype=torch.long, device=inputs_embeds.device))
            self._step_grounding_features[rows[at:at + count], -2:] = stamp.to(
                self._step_grounding_features.dtype)
            at += count

        inputs_embeds = _merge_multimodal_embeddings(
            inputs_embeds=inputs_embeds,
            multimodal_embeddings=[embeds[:, :width] for embeds in multimodal_embeddings],
            is_multimodal=is_multimodal,
        )
        return inputs_embeds

    def _raster_hand_off_width(self, pool_size: int) -> int:
        """Columns `_raster_hand_off` adds per row; see there for the layout."""
        width = 0
        if self.grounding.subpatch_conv is not None:
            width += pool_size * self.config.subpatch_dim
        if self.grounding.mask_affinity is not None:
            width += self.grounding.diffusion_width + INDEX_DIGITS * pool_size + 2
        return width

    def _unpack_grounding_hand_off(self, packed: torch.Tensor) -> GroundingImageInputs:
        """Recover the head's image-side inputs from one request's image-token rows.

        `image_grids` / `original_size` come back as one entry per image, in image order. The rows of
        a request's several images are separated by the stamped image index rather than by anything
        derived from the data: two images of equal size would have identical grids, and the token
        pattern is a fragile thing to parse.
        """
        num_patches = packed.shape[0]
        pool_size = self.image_cache.layout.pool_size
        d_model = self.config.text_config.hidden_size
        d_vit = self.config.subpatch_dim
        has_conv = self.grounding.subpatch_conv is not None
        has_diffusion = self.grounding.mask_affinity is not None
        widths = [d_model, pool_size * d_vit, pool_size, INDEX_DIGITS * pool_size, 8, 4, 4]
        widths += [pool_size * d_vit] if has_conv else []
        widths += [self.grounding.diffusion_width, INDEX_DIGITS * pool_size, 2] \
            if has_diffusion else []
        parts = list(torch.split(packed, widths + [2], dim=-1))
        image_features, vit_features, valid = parts[:3]
        extras = parts[7:-1]
        conv_features = extras.pop(0).reshape(num_patches, pool_size, d_vit) if has_conv else None
        diffusion = extras if has_diffusion else None

        # The integer metadata is only ever read on the host, so it comes over in one copy rather
        # than a sync per image and per field.
        meta_widths = widths[3:7] + [2]
        meta = torch.cat(parts[3:7] + parts[-1:], dim=-1).float().cpu()
        token_pooling, grids, size, times, image_id = torch.split(meta, meta_widths, dim=-1)

        # Renumber by order of appearance: rows are in sequence order, so the k-th distinct id is
        # image k of this request whatever absolute value the encoder call stamped.
        ids = decode_ints(image_id).reshape(-1)
        boundaries = torch.cat([torch.ones(1, dtype=torch.bool), ids[1:] != ids[:-1]])
        first_rows = torch.nonzero(boundaries, as_tuple=True)[0].tolist()
        image_index = torch.cumsum(boundaries.long(), 0) - 1

        return GroundingImageInputs(
            vit_features=vit_features.reshape(num_patches, pool_size, d_vit),
            image_features=image_features,
            valid=valid > 0.5,
            token_pooling=decode_ints(token_pooling, INDEX_DIGITS),
            # Replicated per row on the way in, so the image's first row carries its value.
            image_grids=[decode_ints(grids[r]) for r in first_rows],
            original_size=[decode_ints(size[r]) for r in first_rows],
            image_index=image_index,
            frame_times=(decode_ints(times).float() * torch.tensor([1.0, 1e-3])).sum(-1),
            conv_features=conv_features,
            diffusion_weights=None if diffusion is None else diffusion[0],
            raster_index=None if diffusion is None else decode_ints(diffusion[1], INDEX_DIGITS),
            diffusion_crops=None if diffusion is None else decode_ints(diffusion[2]).reshape(-1),
        )

    def forward(
        self,
        input_ids: torch.LongTensor,
        positions: torch.LongTensor,
        intermediate_tensors: IntermediateTensors | None = None,
        inputs_embeds: torch.Tensor | None = None,
        **kwargs: object,
    ) -> "OmniOutput | torch.Tensor":
        if intermediate_tensors is not None:
            inputs_embeds = None

        # Grounding: the omni runner injects per-request bookkeeping alongside the normal forward
        # arguments. Split it off rather than letting it reach the decoder layers, which forward
        # **kwargs down into attention.
        omni_kwargs = {
            key: kwargs.pop(key) for key in OMNI_FORWARD_KWARGS if key in kwargs
        }
        spans = omni_kwargs.get("request_token_spans")
        infos = omni_kwargs.get("model_intermediate_buffer") or []

        if os.environ.get("MOLMO3_STATE_PROBE") == "1":
            # Whether a request's state is still here, read before anything can gather through its
            # handle. This is the observation the preemption question turns on: vllm-omni pops
            # `model_intermediate_buffer` only for finished requests, so a preempted one should come
            # back with its state intact -- and intact means the handle still *looks* usable while
            # pointing at blocks vLLM has reassigned.
            for index, (start, end) in enumerate(spans or []):
                st = self._state_for_row(infos, index)
                kind = "prefill" if end - start > 1 else "decode"
                if st is None:
                    print(f"[molmo3-probe] row {index} {kind} rows={end - start}: no state",
                          flush=True)
                else:
                    print(
                        f"[molmo3-probe] row {index} {kind} rows={end - start}: state present "
                        f"is_primed={st.is_primed} images_absorbed={st.images_absorbed} "
                        f"last_image_position={st.last_image_position} "
                        f"prev_token={st.prev_token} "
                        f"register={None if st.point_labels is None else st.point_labels.tolist()}",
                        flush=True)

        if _FORWARD_TIMING:
            import time
            torch.cuda.synchronize(); t_forward = time.perf_counter()

        # Before anything reads a request's image tensors: a preempted request comes back holding a
        # handle that still looks usable while naming blocks vLLM has reassigned, so the replay has
        # to be noticed here rather than at prime time, which runs after the language model.
        # The per-request scalars below are all read from this one host copy of the step's rows
        step = (StepTokens(input_ids, positions, spans, self._is_image_token)
                if input_ids is not None and spans is not None else None)
        self._begin_grounding_step(step, spans, infos)

        # After `note_chunk` (which decides what is a replay) and before the injection that reads
        # what this writes.
        self._seed_extended_grounding(spans, infos, positions, step)

        # Here we inject the grounding embedding of previously generate patch/subpatch/loc tokens
        # into the embeddings. `infos` tells us which tokens was generated previously
        inputs_embeds = self._apply_grounding_feedback(
            inputs_embeds, spans, infos, input_ids, step)

        # `self.model(...)` writes through `inputs_embeds`: the text model aliases it as its first
        # hidden state and the fused add-RMSNorm updates it in place, so afterwards it holds layer
        # activations, not embeddings. Keep a copy for the hand-off check, which is debug-only
        # because the copy is not free.
        embeds_before_lm = (
            inputs_embeds.clone()
            if inputs_embeds is not None and os.environ.get("MOLMO3_OMNI_DEBUG") == "1"
            else None)

        if _FORWARD_TIMING:
            import time
            torch.cuda.synchronize(); t_feedback = time.perf_counter()

        hidden_states = self.model(
            input_ids,
            positions,
            intermediate_tensors,
            inputs_embeds=inputs_embeds,
            **kwargs,
        )

        if isinstance(hidden_states, IntermediateTensors):
            return hidden_states

        if _FORWARD_TIMING:
            torch.cuda.synchronize(); t_lm = time.perf_counter()

        multimodal_outputs = self._run_grounding_step(
            input_ids, spans, infos, omni_kwargs.get("request_sample_eligible"),
            embeds_before_lm, positions, step)

        if _FORWARD_TIMING:
            torch.cuda.synchronize(); t_head = time.perf_counter()
            # A step is a prefill if any request contributed more than its single sampled token.
            kind = "decode" if spans and all(e - b == 1 for b, e in spans) else "prefill"
            grounding_rows = len(self._step_sampled)
            print(
                f"[molmo3-fwd] kind={kind} tokens={0 if input_ids is None else input_ids.shape[0]} "
                f"reqs={0 if spans is None else len(spans)} grounding_rows={grounding_rows} "
                f"feedback={1000 * (t_feedback - t_forward):.3f}ms "
                f"lm={1000 * (t_lm - t_feedback):.3f}ms "
                f"head={1000 * (t_head - t_lm):.3f}ms",
                flush=True)

        return OmniOutput(
            text_hidden_states=hidden_states,
            multimodal_outputs=multimodal_outputs,
        )

    def _state_for_row(self, infos: list[dict], index: int) -> GroundingState | None:
        if index >= len(infos):
            return None
        return infos[index].get(_GROUNDING_KEY)

    def _absorb_extended_input_ids(self, input_ids: torch.Tensor | None) -> list | None:
        """Rewrite extended ids in `input_ids` to their base ids, returning the rows they encoded.

        `None` when there is nothing to do, which is every step of every request on a checkpoint
        converted without the tokens. The range test is one comparison over the chunk, so the cost
        on that path is a single fused kernel and a host sync only when it fires.
        """
        config = self.config
        if input_ids is None or not getattr(config, "uses_extended_grounding_tokens", False):
            return None
        first = config.first_extended_token_id
        if not bool((input_ids >= first).any()):
            return None
        try:
            base_ids, rows = parse_extended_input_ids(input_ids.tolist(), config)
        except ValueError as e:
            # A raise from here is fatal: this runs in the model runner's forward, so it takes
            # down EngineCore and every request sharing it rather than failing this one.
            # `validate_extended_text` turns these away at the request hook; anything that reaches
            # here is a gap in that screen, and a degraded answer beats an outage. Non-strict still
            # rewrites every extended id -- it must, or the embedding lookup runs off the end.
            print(f"[molmo3] grounding: malformed extended prompt reached the engine, seeding "
                  f"nothing for it rather than failing the worker: {e}", flush=True)
            base_ids, rows = parse_extended_input_ids(
                input_ids.tolist(), config, strict=False)
        input_ids.copy_(torch.tensor(base_ids, dtype=input_ids.dtype,
                                     device=input_ids.device))
        return rows

    def _seed_extended_grounding(
        self,
        spans: list[tuple[int, int]] | None,
        infos: list[dict],
        positions: torch.Tensor | None,
        step: StepTokens | None = None,
    ) -> None:
        """Put a prompt's own points into each request's history and register.

        This is what makes an extended prompt work at all. `_apply_feedback` reproduces a grounding
        token's effect by looking up `history[position]`, and raises when there is none -- its error
        names this very case, "a multi-turn prompt carrying earlier points ... the chosen patch is
        not in the token ids". With the extended format the patch IS in the token ids, so the entry
        can be written here instead of having been recorded by a step that resolved it.

        """
        if self._step_extended_rows is None or spans is None or positions is None \
                or step is None:
            return
        for index, (start, end) in enumerate(spans):
            mine = [row for row in self._step_extended_rows if start <= row[0] < end]
            if not mine:
                continue
            state = self._state_for_row(infos, index)
            if state is None:
                # A request's first prefill reaches here with no state: `GroundingState` is created
                # during `prime`, which cannot run before the language model because `patch_k`
                # projects its hidden states. An UNPRIMED state is enough, though -- `FeedbackSource`
                # reads a row below `rows_absorbed` (still 0) from this step's hand-off columns
                # rather than the store, which is exactly the path a replay takes. Without creating
                # it here `_apply_feedback` skips the request and a prompt's own points are silently
                # ignored.
                if index >= len(infos) or not isinstance(infos[index], dict):
                    continue
                state = GroundingState()
                infos[index][_GROUNDING_KEY] = state
            for offset, base_id, register_row in mine:
                # Absolute positions, matching how `_apply_feedback` looks entries up: it reads
                # `history[position - 1]` for the row it is about to inject into. On the device the
                # register lives on, because `feedback_delta` indexes an `nn.Embedding` with column
                # 2 and that has to sit where the weights are.
                state.history[step.position(offset)] = (
                    base_id,
                    torch.tensor(register_row, dtype=torch.long, device=positions.device))
            # The register is not seeded from these: as native with `corresponding_points: none`,
            # an answer list starts its rotation chain at 0

    def _begin_grounding_step(
        self,
        step: StepTokens | None,
        spans: list[tuple[int, int]] | None,
        infos: list[dict],
    ) -> None:
        """Open the step for each request that has state: drop stale memos, detect a replay."""
        if step is None or not infos:
            return
        for index, (start, end) in enumerate(spans):
            state = self._state_for_row(infos, index)
            if state is not None:
                self.grounding.note_chunk(state, step.min_image_position(start, end))

    def _feedback_targets(
        self,
        state: GroundingState,
        row_ids: torch.Tensor,
        first: int,
    ) -> list[int]:
        """Row offsets whose embedding follows a grounding token, so needs that token's feedback.

        A grounding token's feedback lands on the *next* token, so the offsets are one past each
        grounding token in this chunk -- plus offset 0 when the previous forward's last row was a
        grounding token, which this chunk's own ids cannot reveal. During normal decoding only the
        second case can fire; during a replayed prefill the first is what reinjects a whole
        generation's worth of selections in one forward.
        """
        targets = []
        if state.prev_chunk_last is not None and state.prev_chunk_last[0] == first - 1 \
                and state.prev_chunk_last[1] in self.grounding.grounding_token_id_set:
            targets.append(0)
        # Skipped for a single-row span, which is every decode step: the only candidate there is
        # offset 0 above, so the scan would buy nothing and cost a device sync per request per step.
        if row_ids.shape[0] > 1:
            if self._grounding_ids_tensor is None or \
                    self._grounding_ids_tensor.device != row_ids.device:
                self._grounding_ids_tensor = torch.tensor(
                    self.grounding.grounding_token_ids, device=row_ids.device)
            found = torch.nonzero(
                torch.isin(row_ids, self._grounding_ids_tensor), as_tuple=True)[0]
            targets.extend(
                offset for offset in (found + 1).tolist() if offset < row_ids.shape[0])
        return targets

    def _apply_grounding_feedback(
        self,
        inputs_embeds: torch.Tensor | None,
        spans: list[tuple[int, int]] | None,
        infos: list[dict],
        input_ids: torch.Tensor | None = None,
        step: StepTokens | None = None,
    ) -> torch.Tensor | None:
        """Add each request's resolved patch/sub-patch into the embedding of the following token.

        Driven by `state.history` rather than by the live register, which makes one path serve both
        cases: during decoding the only entry in play is the token fed last step, and during a
        replayed prefill it is every grounding token vLLM is recomputing. The alternative -- a
        separate replay implementation beside the decode one -- is two versions of the same
        projection that have to stay numerically identical, and only one of them gets exercised by
        the single-request tests.
        """
        if inputs_embeds is None or spans is None or not infos \
                or input_ids is None or step is None or step.positions is None:
            return inputs_embeds
        deltas = []
        replayed = 0
        for index, (start, end) in enumerate(spans):
            state = self._state_for_row(infos, index)
            if state is None:
                continue
            row_ids = input_ids[start:end]
            targets = self._feedback_targets(state, row_ids, step.position(start))
            # Recorded for every row-span, not just the ones that needed feedback: it is what the
            # *next* chunk consults, and a chunk that happened to need nothing still moves the
            # boundary.
            state.prev_chunk_last = (step.position(end - 1), step.token(end - 1))
            if not targets:
                continue
            # Unpacked once per request, and only when a target exists: during a replay the images
            # are being re-absorbed by this same forward, so the rows the recorded selections name
            # are not in the store yet.
            image = None
            if self._step_grounding_features is not None and step.has_image(start, end):
                image_rows = step.device_image_offsets(start, end)
                image = self._unpack_grounding_hand_off(
                    self._step_grounding_features[start:end][image_rows])
            source = FeedbackSource(state, image)
            for offset in targets:
                prior = step.position(start + offset) - 1
                entry = state.history.get(prior)
                if entry is None:
                    # The token was never fed by us, so what it selected was never recorded and the
                    # hidden states after it cannot be reproduced. Two ways in: a multi-turn prompt
                    # carrying an earlier turn's points, which this port does not handle, or a
                    # request whose state was lost while its tokens survived.
                    raise RuntimeError(
                        f"grounding: a grounding token at position {prior} has no recorded "
                        "selection, so its feedback cannot be reproduced. This is either a "
                        "multi-turn prompt carrying earlier points -- unsupported, because the "
                        "chosen patch is not in the token ids -- or grounding state that was "
                        "dropped while the request survived.")
                delta = self.grounding.feedback_delta(entry[0], entry[1], source)
                if delta is not None:
                    deltas.append((start + offset, delta))
                    # Only a multi-row span is a replay; a single-row one is ordinary decoding.
                    replayed += int(end - start > 1)
        if replayed and os.environ.get("MOLMO3_STATE_PROBE") == "1":
            # Counted and printed because a suite can pass with the replay never firing: a
            # preemption landing before the first grounding token leaves an empty history, and every
            # case then exercises the ordinary path while looking like a preemption test.
            print(f"[molmo3-probe] replayed {replayed} feedback injection(s) into a prefill",
                  flush=True)
        if not deltas:
            return inputs_embeds
        # In place, deliberately: `inputs_embeds` is a view of the runner's persistent buffer, and
        # that buffer is what a captured cudagraph reads as its static input. Returning a fresh
        # clone means replay never sees the feedback -- measured under PIECEWISE as a correct patch
        # index (chosen before any feedback exists) followed by a wrong sub-patch and location
        # (each depends on the feedback injected after the preceding grounding token). Safe because
        # the runner rewrites this buffer from scratch every step in `_preprocess`.
        for row, delta in deltas:
            inputs_embeds[row] += delta.to(inputs_embeds.dtype)
        return inputs_embeds

    def _run_grounding_step(
        self,
        input_ids: torch.Tensor | None,
        spans: list[tuple[int, int]] | None,
        infos: list[dict],
        sample_eligible: list[bool] | None,
        embeds_before_lm: torch.Tensor | None = None,
        positions: torch.Tensor | None = None,
        step: StepTokens | None = None,
    ) -> dict[str, list] | None:
        """Prime, run the head at sampled rows, and return this step's multimodal payload.

        The payload is assembled from the same loop that produces it -- the rows, and their order,
        are the same either way, so a second pass would only be a way to carry values through
        `self`. Per-row buffers are pre-sized and assigned by index because the loop `continue`s,
        which would misalign an append.

        `embeds_before_lm` is a copy of the input embeddings taken before the language model ran,
        or None when the hand-off check is disabled; the live tensor is unusable here because the
        model overwrites it.
        """
        pre_norm = self.model.pre_norm_hidden_states
        self._step_sampled = []
        self._step_num_rows = 0 if spans is None else len(spans)
        if pre_norm is None or spans is None:
            return None
        if input_ids is None:
            # `requires_raw_input_tokens = True` is what keeps these alive through the runner. If
            # that ever stops being honoured the head would simply never run -- no points, no masks,
            # no error -- so fail instead of degrading silently.
            raise RuntimeError(
                "grounding: forward received input_ids=None. The head needs the raw token ids; the "
                "model sets requires_raw_input_tokens=True so the runner passes them alongside "
                "inputs_embeds (v1/worker/gpu_model_runner.py:_prepare_mm_inputs).")

        # One slot per request, in batch order; None where this step produced nothing.
        triples: list = [None] * len(spans)
        masks: list = [None] * len(spans)
        preprocessor_metadata: list = [None] * len(spans)
        mask_anchors: list = [None] * len(spans)
        no_points: list = [None] * len(spans)

        # The head's columns were split off in `embed_input_ids`, which runs in `_preprocess` -- a
        # different method, before the forward context exists. Nothing in the framework ties that
        # buffer to *this* forward, so check the one thing that would show a mismatch: it is
        # row-aligned with the step's tokens, so its length must match. Compare against the tokens
        # the step scheduled, where the spans end, not `input_ids`: under a cudagraph the runner pads
        # `input_ids` up to a capture size after `embed_input_ids` saw only the scheduled ones.
        features = self._step_grounding_features
        scheduled = max((end for _, end in spans), default=0)
        if features is not None and features.shape[0] != scheduled:
            raise RuntimeError(
                f"grounding: hand-off buffer has {features.shape[0]} rows but this step scheduled "
                f"{scheduled} tokens. The columns split off in embed_input_ids belong to a "
                "different step, so the head would read another step's image features.")

        for index, (start, end) in enumerate(spans):
            info = infos[index] if index < len(infos) else None
            row_ids = input_ids[start:end]
            state = info.get(_GROUNDING_KEY) if info else None
            if state is not None:
                # `begin_step` is not called here: it moved into `_begin_grounding_step`, which runs
                # before the feedback pass, so a replayed request's stale memo cannot be read.
                if os.environ.get("MOLMO3_OMNI_DEBUG") == "1":
                    # The sequential state at entry, before the head runs this step -- the line that
                    # caught the register-aliasing bug; kept through the revert to plain fields.
                    print(
                        f"[molmo3] state at entry: point_labels="
                        f"{None if state.point_labels is None else state.point_labels.tolist()} "
                        f"prev_token={state.prev_token}",
                        flush=True,
                    )

            # The head's inputs came in with this request's own embedding rows, so there is no pairing
            # to get wrong: slice the image-token rows of this span and unpack them.
            # Absorbed once per forward that carries image rows -- for a multi-image request that
            # may be several, since the scheduler's rollback keeps one item whole but may end a
            # chunk between images. The store appends, so earlier images stay readable while this
            # chunk's `patch_k` is built from the hidden states only it has.
            if self._step_grounding_features is not None and step.has_image(start, end):
                if state is None:
                    state = GroundingState()
                # The p-th image token in sequence order is the p-th pooled patch, which is the same
                # order `patch_k` and `image_pos_ids` are built in. Its cache slot comes from this
                # group's own slot mapping, and stays valid for the request's lifetime -- so keeping
                # the slots is all that is needed to read the features back on later steps.
                image_rows = step.device_image_offsets(start, end)
                slots = None
                if self.image_cache.needs_slots:
                    slot_mapping = self.image_cache.slot_mapping()
                    if slot_mapping is None:
                        raise RuntimeError(
                            "grounding: no slot mapping for the image cache group; its attention "
                            "metadata must be present in the forward context to write the "
                            "features.")
                    slots = slot_mapping[start + image_rows]
                image = self._unpack_grounding_hand_off(
                    self._step_grounding_features[start:end][image_rows])
                if embeds_before_lm is not None:
                    self._assert_hand_off_matches_embeddings(
                        image, embeds_before_lm[start:end][image_rows], row_ids[image_rows])
                preprocessor_metadata[index] = self.grounding.prime(
                    state, row_ids, pre_norm[start:end], image,
                    image_cache=self.image_cache,
                    slots=slots,
                    host_ids=step.ids[start:end],
                    image_rows=image_rows,
                    last_image_position=step.max_image_position(start, end),
                )
                # Falsy only on the runner's warm-up/profile forwards, which carry no buffer rows
                # at all. A real request always arrives with a non-empty entry, so this keeps the
                # state exactly when there is somewhere durable to put it.
                if info:
                    info[_GROUNDING_KEY] = state

            # With chunked prefill a row may not reach the request's final token, in which case
            # nothing is sampled from it and the head must not run.
            if sample_eligible is not None and index < len(sample_eligible) \
                    and not sample_eligible[index]:
                continue

            cur_token = step.token(end - 1)
            if state is None or not state.is_primed:
                # A grounding token with no primed state means the image-side tensors never reached
                # this forward: `_process_image_input` stashes them on the module, and vLLM may serve
                # a prefill from its encoder cache without re-running the encoder. Raise, because the
                # alternative is a response that looks fine and silently carries no points at all.
                if cur_token in self.grounding.grounding_token_ids:
                    raise RuntimeError(
                        f"grounding: token {cur_token} needs the head, but no image state was primed "
                        "for this request. The image-side tensors are handed from the encoder pass "
                        "to the forward that consumes them via the model, so a prefill served "
                        "without re-running the encoder loses them.")
                continue
            # Only a grounding token can produce anything. `compute` gates every branch on
            # `cur_token` and `resolve_and_record` is an if/elif over the same five ids, so on a
            # text token they cost an `x_norm`, a device sync reading `point_labels[0]`, and an
            # empty dict -- paid on every decode step of every primed request, including captions
            # that can never point. Measured at ~0.45 ms of a ~27.8 ms step.
            #
            # The row is still recorded below whatever the token: `constrain`'s else-branch is what
            # stops the model emitting a sub-patch, location or mask token that does not follow a
            # patch token, so skipping the append would be a correctness bug, not an optimisation.
            if end - start > 1 and positions is not None:
                # A replayed prefill re-absorbs the image, and `prime` resets the register when it
                # starts accumulating -- but this row's own resolution reads the patch and sub-patch
                # chosen by the two tokens before it. Put the register back to what it held just
                # before this token was first fed. A no-op on a genuine first prefill, where there
                # is no history, and idempotent on a replay chunk that carried no image.
                self.grounding.restore_register(state, step.position(end - 1))
            if cur_token in self.grounding.grounding_token_id_set:
                head_out = self.grounding.compute(state, pre_norm[end - 1:end], cur_token)
                # Resolved here rather than in compute_logits: every argmax reads `head_out` and the
                # token being fed, both of which this forward has. Only the vocabulary masking needs
                # the LM logits, and that is what `constrain` does later.
                record = self.grounding.resolve_and_record(state, head_out, cur_token)
                triples[index] = record["triple"]
                masks[index] = record["mask"]
                mask_anchors[index] = record["mask_anchor"]
                no_points[index] = record["no_point"]
                if positions is not None:
                    # Kept so a later replay of this position can reproduce the feedback it caused.
                    # Only the token being *fed* is recorded, which is why a preemption landing
                    # mid-triple leaves no entry for the token it never got to feed -- and that
                    # token is exactly the one a resumed prefill resolves for the first time here.
                    self.grounding.record(state, step.position(end - 1), cur_token)
            else:
                record = {"end_of_points": False, "triple": None, "mask": None,
                          "mask_anchor": None, "forbid_center": False, "no_point": None}
            # Recorded after the dispatch so the next step's feedback sees this step's selection.
            state.prev_token = cur_token
            self._step_sampled.append((index, cur_token, record))

        payload = _grounding_payload(
            spans, triples, masks, preprocessor_metadata, mask_anchors, no_points)
        if os.environ.get("MOLMO3_OMNI_DEBUG") == "1":
            registers = [
                None if (s := self._state_for_row(infos, i)) is None or s.point_labels is None
                else s.point_labels.tolist()
                for i in range(len(spans))
            ]
            print(
                f"[molmo3] step: spans={spans} rows={len(infos)} "
                f"sampled={[t for _, t, _ in self._step_sampled]} registers={registers} "
                f"emit={ {k: len(v) for k, v in (payload or {}).items()} }",
                flush=True,
            )
        return payload

    def _assert_hand_off_matches_embeddings(
        self,
        image: GroundingImageInputs,
        image_row_embeds: torch.Tensor,
        image_row_ids: torch.Tensor,
    ) -> None:
        """Check the carried columns belong to the embeddings this forward is running on.

        The connector output is added to each image token's own embedding, so subtracting the text
        embedding recovers it exactly (under `add_image_features=False` it *is* the embedding). This
        is what the row-count check cannot do: it ties the hand-off to *these* rows rather than to a
        matching shape.

        `image_row_embeds` must be taken before the language model runs -- it aliases and overwrites
        `inputs_embeds` in place, and reading it afterwards compares against layer activations (which
        is what made an earlier version of this check disagree by ~7e+02).
        """
        recovered = image_row_embeds
        if self.add_image_features:
            recovered = recovered - self._embed_image_block(image_row_ids)
        carried = image.image_features.to(recovered.dtype)
        worst = float((recovered - carried).abs().max())
        # An additive embedding carries one rounding of the sum; a replacing one is exact.
        tolerance = 1e-5 if recovered.dtype == torch.float32 else 1e-2
        if worst > tolerance:
            raise AssertionError(
                f"grounding: hand-off image_features disagree with this forward's embeddings by "
                f"{worst:.3e} (tolerance {tolerance:.0e}) -- the columns came from different rows")

    def _is_image_token(self, token_ids: torch.Tensor) -> torch.Tensor:
        return (token_ids == self.img_patch_id) | (token_ids == self.img_low_res_id)

    def compute_logits(
        self, hidden_states: torch.Tensor, sampling_metadata: object = None,
    ) -> torch.Tensor:
        # `sampling_metadata` is unused, but vllm-omni's AR runner calls this *with* it and falls
        # back to the one-argument form on TypeError (worker/gpu_ar_model_runner.py:1396). Taking
        # it keeps that first call from raising every step -- the fallback made it merely noisy
        # rather than broken, but every in-tree omni model accepts it for this reason.
        logits = self.logits_processor(self.lm_head, hidden_states)
        # Consumed, not just read: this step's resolutions apply to exactly one call. vLLM calls
        # compute_logits again inside the same execute_model for any request that asked for
        # `prompt_logprobs` (`_bookkeeping_sync` -> `_get_prompt_logprobs_dict`), with
        # prompt-shaped hidden states -- and once more for the startup profiling run. Clearing here
        # makes those pass straight through instead of tripping the row check below, or worse,
        # hard-masking prompt logprobs when the row counts happen to line up.
        sampled, self._step_sampled = self._step_sampled, []
        num_rows, self._step_num_rows = self._step_num_rows, 0
        if not sampled or logits is None:
            return logits
        # One row per *scheduled* request, not per head run: `logits_indices` is the last token of
        # every request in the batch, while the head skips rows that are mid-prefill and so not
        # sample-eligible. Indexing `sampled` positionally would therefore apply one request's
        # constraint to another's logits -- it only looks right when the skipped rows happen to be
        # last. Each entry carries its own row instead, and this checks the mapping still holds.
        if logits.shape[0] != num_rows:
            raise RuntimeError(
                f"grounding: {logits.shape[0]} logits rows but the step had {num_rows} requests; "
                "the row-to-request mapping the constraints rely on does not hold")
        for row, cur_token, record in sampled:
            self.grounding.constrain(cur_token, logits[row], record["end_of_points"],
                                     record.get("forbid_center", False))
        return logits

    def load_weights(self, weights: Iterable[tuple[str, torch.Tensor]]):
        # The grounding weights load here too;
        # hf_to_vllm_mapper rewrites their flat `model.<name>.` keys onto `grounding.<name>.`.
        loader = AutoWeightsLoader(self)
        weights = ((checkpoint_name(name), weight) for name, weight in weights)
        weights = _get_weights_with_merged_embedding(weights)
        return loader.load_weights(weights, mapper=self.hf_to_vllm_mapper)

    def get_mm_mapping(self) -> MultiModelKeys:
        """
        Get the module prefix in multimodal models
        """
        return MultiModelKeys.from_string_field(
            language_model="model",
            connector="vision_backbone.image_projector",
            tower_model="vision_backbone",
        )


def _get_weights_with_merged_embedding(
    weights: Iterable[tuple[str, torch.Tensor]],
) -> Iterable[tuple[str, torch.Tensor]]:
    embedding_weights = {}
    for name, weight in weights:
        if "wte.embedding" in name:
            embedding_weights["embedding"] = weight
        elif "wte.new_embedding" in name:
            embedding_weights["new_embedding"] = weight
        else:
            yield (name, weight)
    # this is compatible with most of quantization,
    # because they won't quantize embed_tokens
    if "embedding" not in embedding_weights or "new_embedding" not in embedding_weights:
        raise ValueError(
            "Checkpoint is missing 'wte.embedding' or "
            "'wte.new_embedding' weights required for Molmo3."
        )

    embedding_weights = torch.cat(
        [embedding_weights["embedding"], embedding_weights["new_embedding"]],
        dim=0,
    )
    yield ("model.embed_tokens.weight", embedding_weights)


ARCHITECTURE = "Molmo3ForConditionalGeneration"
CLASS_PATH = "molmo3_vllm.model:Molmo3ForConditionalGeneration"


def register() -> None:
    """Register this implementation with vLLM and vllm-omni. Call before constructing `Omni(...)`."""
    from vllm.model_executor.models import ModelRegistry
    from vllm_omni.config import register_pipeline
    from vllm_omni.model_executor.models import OmniModelRegistry

    from molmo3_vllm.pipeline import MOLMO3_PIPELINE
    from molmo3_vllm.scheduler import align_model_runner_version

    # First, because it has to land before anything reads the config: vllm-omni's worker forces the
    # v1 model runner while leaving the scheduler thinking v2 is in use, and a preempted request's
    # generated tokens are then sent in a field only a v2 runner reads.
    align_model_runner_version()

    # OmniModelRegistry is the one that matters: vllm-omni's ModelConfig subclass returns it from
    # its `registry` property (vllm_omni/config/model.py:145) instead of vLLM's ModelRegistry, so a
    # model registered only with vLLM is invisible to every stage. The symptom is
    # "Model architectures ['Molmo3ForConditionalGeneration'] are not supported for now" from a
    # process that has just registered it successfully. vLLM's registry is also populated so the
    # class stays reachable on plain-vLLM code paths.
    OmniModelRegistry.register_model(ARCHITECTURE, CLASS_PATH)
    ModelRegistry.register_model(ARCHITECTURE, CLASS_PATH)
    register_pipeline(MOLMO3_PIPELINE)
    # Runs here rather than through `scheduler_cls` because vllm-omni already sets that
    # (config/stage_config.py:966), so naming our own class would silently drop whichever
    # scheduler the stage picked. Patching the base method leaves that choice alone; nothing in
    # vllm-omni overrides `_try_schedule_encoder_inputs`.
    install_scheduler_patch()
    _patch_process_memory_probe()
    _patch_stage_engine_args()
    _patch_chat_request()
    _register_video_loader()
    _patch_default_max_tokens()
    _patch_serving_chat_grounding()
    _patch_serving_chat_stream_grounding()
    _patch_final_stage_payload_routing()


def _patch_final_stage_payload_routing() -> None:
    """Let a final-stage request keep its multimodal payload.

    The AR runner only builds per-request payloads for requests that still have a downstream stage:
    every request is tagged `omni_final_stage_id` (engine/async_engine_utils.py:
    apply_omni_final_stage_metadata), and a single-stage pipeline tags 0, which
    `_request_needs_downstream_stage_payload` reads as "nothing downstream needs this". The existing
    carve-out for single-stage models that are themselves the consumer is hardcoded to
    `engine_output_type == "audio"` (VoxCPM2), so points and masks on a text stage are dropped
    silently -- generation succeeds and `multimodal_output` is simply absent. Widen the carve-out to
    any model that declares `have_multimodal_outputs`.
    """
    from vllm_omni.worker.gpu_ar_model_runner import GPUARModelRunner

    original = GPUARModelRunner._resolve_pooler_payload_req_ids
    if getattr(original, "_molmo3_patched", False):
        return

    def _resolve_pooler_payload_req_ids(self, req_ids_output_copy):
        engine_output_type, downstream_req_ids = original(self, req_ids_output_copy)
        if not downstream_req_ids and getattr(self.model, "have_multimodal_outputs", False):
            downstream_req_ids = list(req_ids_output_copy)
        return engine_output_type, downstream_req_ids

    _resolve_pooler_payload_req_ids._molmo3_patched = True
    GPUARModelRunner._resolve_pooler_payload_req_ids = _resolve_pooler_payload_req_ids



GROUNDING_XARG = "grounding"



def _grounding_mode(request, config=None) -> str | None:
    """The per-request `vllm_xargs: {"grounding": ...}` opt-in, canonicalised, or None.

    `vllm_xargs` is vLLM's own passthrough for extra per-request fields, so gating on it needs no
    change to the OpenAI request schema and no custom client. A value that names no mode raises,
    rather than being ignored as it once was -- that handed back the raw text, which reads as the
    feature being broken instead of as a bad request.
    """
    xargs = getattr(request, "vllm_xargs", None) or {}
    value = xargs.get(GROUNDING_XARG)
    mode = resolve_grounding_mode(value if isinstance(value, str) else None)
    if mode in TOKEN_MODES and not getattr(config, "uses_extended_grounding_tokens", False):
        raise ValueError(
            f"grounding={mode!r} needs a checkpoint converted with --extended_grounding_tokens; "
            "this one has none, so there are no tokens to name the selection with")
    return mode


def _extended_text_or_none(output, tokenizer, config):
    """The completion rendered with extended tokens, or None if it cannot be.

    Swallows its own failure: the response is already built and its standard text is correct, so a
    rendering problem must not turn a good answer into an error.
    """
    try:
        return extended_completion_text(output, tokenizer, config)
    except Exception as e:
        print(f"[molmo3] grounding: could not render extended tokens: {e!r}", flush=True)
        return None


def _input_point_renderer(messages, model_path, max_crops: int | None = None):
    """`render_document(document, images_before)` for `place_input_points`, against every image in
    `messages`, sized from its URL the first time a point needs it. `max_crops` is the one the
    request's images are preprocessed with (`request_max_crops`)."""
    from molmo3_vllm.document import image_layout, load_processor, render_document

    if max_crops is None:
        max_crops = processor_settings(model_path)["max_crops"]
    processor = load_processor(model_path)
    layout = None

    def render(document, images_before):
        nonlocal layout
        if layout is None:
            sizes = []
            for index, url in enumerate(image_urls(messages)):
                if not isinstance(url, str) or not url:
                    raise ValueError(f"image {index} has no URL, so a point cannot be placed on it")
                sizes.append(image_size_from_url(url))
            layout = image_layout(processor, sizes, max_crops) if sizes else None
        return render_document(processor, document, layout, seen_images=images_before)

    return render


VIDEO_LOADER_KEY = "molmo3_video"
"""The `media_io_kwargs["video"]` key carrying `max_frames` and `max_fps` to the loader."""


def _register_video_loader() -> None:
    """Register a vLLM video loader that samples frames as `processing.load_video` does.

    vLLM's generic loaders decode a fixed number of frames. Molmo3 samples by time instead (up to
    `max_frames`, capped at `max_fps`), and the prompt prints those times, so anything else gives a
    different prompt. The chat hook selects this backend through `media_io_kwargs`, the only
    channel a loader has; anything given with `--media-io-kwargs` takes precedence.
    """
    from vllm.multimodal.video import VIDEO_LOADER_REGISTRY, VideoLoader

    if "molmo3" in getattr(VIDEO_LOADER_REGISTRY, "name2class", {}):
        return

    @VIDEO_LOADER_REGISTRY.register("molmo3")
    class Molmo3VideoBackend(VideoLoader):
        @classmethod
        def load_bytes(cls, data: bytes, num_frames: int = -1, **kwargs):
            import tempfile

            from molmo3_vllm.processing import load_video

            settings = kwargs.pop(VIDEO_LOADER_KEY, None) or {}
            with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
                f.write(data)
                f.flush()
                video = load_video(f.name, **settings)
            times = [float(t) for t in video["timestamps"]]
            # Times as fractional indices at fps 1, so `frames_indices / fps` is exactly the time
            # the prompt prints before each frame
            metadata = dict(
                fps=1.0, total_num_frames=len(times), duration=times[-1] if times else 0.0,
                frames_indices=times, video_backend="molmo3", do_sample_frames=False)
            return video["frames"], metadata


_VIDEO_LOADER_CONFIGURED: set = set()


def _video_loader_defaults(model_config) -> dict:
    """The `media_io_kwargs["video"]` entries that select the `molmo3` loader for this checkpoint."""
    settings = model_settings(model_config)
    return {"video_backend": "molmo3",
            VIDEO_LOADER_KEY: {"max_frames": settings["max_frames"], "max_fps": settings["max_fps"]}}


def _request_video_loader_kwargs(request, model_config) -> dict | None:
    """The request's `media_io_kwargs` with its own `max_frames` / `max_fps` handed to the `molmo3`
    loader, or None when it sets neither.

    The loader samples the frames, so `mm_processor_kwargs` reach it only through here: the
    processor never re-samples what this loader returns (`do_sample_frames=False`). A
    `media_io_kwargs` the request gives for the loader itself still wins.
    """
    overrides = getattr(request, "mm_processor_kwargs", None)
    if not isinstance(overrides, Mapping) or all(
            overrides.get(k) is None for k in ("max_frames", "max_fps")):
        return None
    settings = model_settings(model_config, overrides)
    media = dict(getattr(request, "media_io_kwargs", None) or {})
    video = dict(media.get("video") or {})
    video[VIDEO_LOADER_KEY] = {"max_frames": settings["max_frames"],
                               "max_fps": settings["max_fps"],
                               **(video.get(VIDEO_LOADER_KEY) or {})}
    media["video"] = video
    return media


def _patch_chat_request() -> None:
    """Fix up a chat request before vllm-omni turns it into sampling params. Two jobs.

    **`max_completion_tokens`** is honoured as `max_tokens`; see `resolve_max_tokens` for why.
    Unconditional, not gated on the grounding xarg: a client cut off at 16 tokens is broken whether
    or not it asked for points, and every current checkpoint's answers are longer than that.

    **`response_format` is dropped** for the modes that build their own document; see
    `strip_response_format` for why a grammar-masked sampler breaks pointing outright.

    Both live in one wrapper deliberately. The guard below tests `_molmo3_patched` on the *current*
    method, so a second patch function wrapping the same method would find the first one's flag and
    silently do nothing.

    Wraps `create_chat_completion` rather than the protocol class: the values have to be in place
    before vllm-omni builds sampling params from them, and this is the one entry point every chat
    request passes through. `request` is the first argument on both vLLM's and vllm-omni's
    signature, so this needs no introspection -- and it is a pydantic model, so assigning to it here
    is what the rest of the request sees.
    """
    try:
        from vllm_omni.entrypoints.openai.serving_chat import OmniOpenAIServingChat
    except ImportError:
        return  # no OpenAI server in this process; nothing to patch

    original = OmniOpenAIServingChat.create_chat_completion
    if getattr(original, "_molmo3_patched", False):
        return

    async def create_chat_completion(self, request, *args, **kwargs):
        # Once per process: the chat parser reads its video loader settings from here
        mm_config = getattr(getattr(self, "model_config", None), "multimodal_config", None)
        if mm_config is not None and id(mm_config) not in _VIDEO_LOADER_CONFIGURED:
            media = dict(mm_config.media_io_kwargs or {})
            media["video"] = {**_video_loader_defaults(self.model_config), **media.get("video", {})}
            mm_config.media_io_kwargs = media
            _VIDEO_LOADER_CONFIGURED.add(id(mm_config))
        try:
            media = _request_video_loader_kwargs(request, getattr(self, "model_config", None))
            if media is not None:
                request.media_io_kwargs = media
        except Exception as e:
            print(f"[molmo3] could not apply the request's video settings: {e!r}", flush=True)
        resolved = resolve_max_tokens(request)
        if resolved is not None:
            try:
                request.max_tokens = resolved
            except Exception as e:
                # A frozen or validating model would rather raise than be corrected. Serving the
                # request with the wrong cap beats failing it outright. print, not logger: this
                # module sits outside vLLM's `vllm.*` namespace, whose handlers are the only ones
                # configured.
                print(f"[molmo3] could not apply max_completion_tokens: {e!r}", flush=True)
        # Reject an unusable grounding mode HERE, where it is still a status code. The response
        # hooks also validate, but the streaming one runs inside an async generator whose headers
        # have already gone out -- a raise there ends the stream with a 200 and an empty body, which
        # is how a typo in `grounding` used to look to a client.
        hf_config = getattr(getattr(self, "model_config", None), "hf_config", None)
        try:
            if mixes_images_and_video(getattr(request, "messages", None)):
                raise ValueError("Molmo3: a request may carry images or a video, not both")
            _grounding_mode(request, hf_config)
        except ValueError as problem:
            make_error = getattr(self, "create_error_response", None)
            if make_error is not None:
                from http import HTTPStatus
                return make_error(message=str(problem), err_type="BadRequestError",
                                  status_code=HTTPStatus.BAD_REQUEST)

        # In some grounding modes the server outputs JSON following the multi-modal JSON
        # format by construction, so we strip the response_format request since it will activate
        # vLLM's JSON grammar constraint, which is not needed here and would trip the extended
        # token constraint.
        raw = (getattr(request, "vllm_xargs", None) or {}).get(GROUNDING_XARG)
        if strip_response_format(request, raw if isinstance(raw, str) else None):
            print(f"[molmo3] grounding={raw} builds its own JSON, so response_format was "
                  "dropped: decoding is NOT constrained by the schema.", flush=True)

        # A point the client sent as JSON becomes its extended-token tag here, while the messages
        # are still text and the images still URLs. Ahead of the checks below, so the placed tags
        # are validated like any other. In a thread: it may fetch an image.
        messages = getattr(request, "messages", None)
        model_path = getattr(getattr(self, "model_config", None), "model", None)
        try:
            placed = await asyncio.to_thread(
                place_input_points, messages,
                _input_point_renderer(messages, model_path, request_max_crops(
                    getattr(self, "model_config", None) or model_path, request)))
            if placed:
                print(f"[molmo3] grounding: placed {placed} given point object(s)", flush=True)
        except ValueError as problem:
            make_error = getattr(self, "create_error_response", None)
            if make_error is not None:
                from http import HTTPStatus
                return make_error(message=f"grounding: {problem}", err_type="BadRequestError",
                                  status_code=HTTPStatus.BAD_REQUEST)
            raise
        except Exception as e:
            # The request is still answerable with the JSON left in it.
            print(f"[molmo3] grounding: could not place a given point, leaving its JSON in the "
                  f"prompt: {e!r}", flush=True)

        # We need the input text in canonical form, meaning grounding elements are represented
        # with the extended token format that uses <|PATCH_34|> <|SUBPATCH_4|>... etc. for points.
        #
        # To let a client send back one of the formats we produce as output, rather than this
        # more obtuse canonical one, we do a pass that converts those into canonical form.
        # Only a `json_objects` document can be converted: each of its elements keeps the tag the
        # model emitted as `text`, instead of collapsing it to a placeholder.
        try:
            rewrite_echoed_groundings(getattr(request, "messages", None))
        except ValueError as problem:
            make_error = getattr(self, "create_error_response", None)
            if make_error is not None:
                from http import HTTPStatus
                return make_error(message=f"grounding: {problem}", err_type="BadRequestError",
                                  status_code=HTTPStatus.BAD_REQUEST)
            raise

        # Refuse a malformed extended prompt early. The same text reaching the engine raises inside
        # `embed_input_ids`, in the model runner's forward, which is fatal to EngineCore -- one bad
        # request restarts the container and kills every request sharing it.
        #
        # Returned as an ErrorResponse, raising an error here surfaces as a 500 response
        center_patch = "CENTER_PATCH" in (getattr(hf_config, "extended_token_layout", None) or {})
        n_patch = extended_patch_count(hf_config)
        for message in getattr(request, "messages", None) or ():
            content = (message.get("content") if isinstance(message, dict)
                       else getattr(message, "content", None))
            problem = next((found for found in
                            (validate_extended_text(text, n_patch=n_patch,
                                                    center_patch=center_patch)
                             for text in message_texts(content))
                            if found), None)
            if not problem:
                continue
            make_error = getattr(self, "create_error_response", None)
            if make_error is None:
                raise ValueError(f"grounding: {problem}")   # older serving class; 500 beats a crash
            from http import HTTPStatus
            return make_error(message=f"grounding: {problem}",
                              err_type="BadRequestError",
                              status_code=HTTPStatus.BAD_REQUEST)
        return await original(self, request, *args, **kwargs)

    create_chat_completion._molmo3_patched = True
    OmniOpenAIServingChat.create_chat_completion = create_chat_completion


def _patch_default_max_tokens() -> None:
    """Give a request that set no output limit the context window instead of 16 tokens.

    `_apply_request_overrides` is where vllm-omni turns the deploy defaults plus whatever the request
    set into `SamplingParams`, so it is the one place that knows the request asked for nothing -- and
    it runs *after* the renderer's context-length validation, which is what makes raising the number
    safe here and unsafe on the request itself (`fallback_max_tokens` explains the difference).

    The engine still stops at the context window, so this is a ceiling rather than a promise of that
    many tokens.
    """
    try:
        from vllm_omni.entrypoints.openai.serving_chat import OmniOpenAIServingChat
    except ImportError:
        return  # no OpenAI server in this process; nothing to patch

    original = OmniOpenAIServingChat._apply_request_overrides
    if getattr(original, "_molmo3_patched", False):
        return

    def _apply_request_overrides(self, default_params, request, *args, **kwargs):
        params = original(self, default_params, request, *args, **kwargs)
        try:
            wanted = fallback_max_tokens(
                request, getattr(getattr(self, "model_config", None), "max_model_len", None))
            if wanted is not None:
                params.max_tokens = wanted
        except Exception as e:
            # print, not logger: this module sits outside vLLM's `vllm.*` namespace, whose handlers
            # are the only ones configured. A request served with the old 16-token cap beats one
            # that fails.
            print(f"[molmo3] could not apply the default max_tokens: {e!r}", flush=True)
        return params

    _apply_request_overrides._molmo3_patched = True
    OmniOpenAIServingChat._apply_request_overrides = _apply_request_overrides


def _patch_serving_chat_grounding() -> None:
    """Let the OpenAI chat endpoint return decoded points and masks, opt-in per request.

    `vllm_xargs={"grounding": <mode>}` selects one of `GROUNDING_MODES`; see `render_grounding` for
    what each returns. Points carry absolute pixel coordinates and masks arrive RLE-encoded, and
    `MessageObject.from_json_dict` inverts either shape, so a Python client gets `Points` and
    `Segmentation` objects back. Without the flag nothing changes.

    Deliberately wraps rather than reimplements `_create_text_choice`: the original builds the
    choices (tool calls, reasoning parsing, logprobs, usage) and this only rewrites `content`, so
    upstream changes to any of that keep working.

    This is why the pipeline declares `final_output_type="text"` -- the response still goes down the
    text path, and the grounding rides in the text field rather than needing a new modality branch
    (`serving_chat.py` dispatches on a hardcoded if/elif over text/audio/image, with no hook).

    The element-carrying modes attach them as `message.grounding`, an *extra* field: vLLM's response
    models set `extra="allow"` (engine/protocol.py:OpenAIBaseModel), so no schema change is needed
    and the official openai client exposes it as a plain attribute.
    """
    try:
        from vllm_omni.entrypoints.openai.serving_chat import OmniOpenAIServingChat
    except ImportError:
        return  # no OpenAI server in this process; nothing to patch

    original = OmniOpenAIServingChat._create_text_choice
    if getattr(original, "_molmo3_patched", False):
        return

    def _create_text_choice(self, request, omni_outputs, tokenizer, *args, **kwargs):
        result = original(self, request, omni_outputs, tokenizer, *args, **kwargs)
        hf_config = getattr(self.model_config, "hf_config", None)
        mode = _grounding_mode(request, hf_config)
        extended = getattr(hf_config, "uses_extended_grounding_tokens", False)

        if mode is None:
            # No mode asked for: the raw text, which on an extended checkpoint means the tokens
            # name their own selection. No `grounding` field -- a client opts in to that.
            if not extended:
                return result   # the overwhelmingly common path: touch nothing
            for choice, output in zip(result[0], omni_outputs.request_output.outputs):
                text = _extended_text_or_none(output, tokenizer, hf_config)
                if text is not None:
                    choice.message.content = text
            return result

        choices, *rest = result
        # Index-aligned: the original builds one choice per entry of `final_res.outputs`, in order.
        outputs = omni_outputs.request_output.outputs
        for choice, output in zip(choices, outputs):
            document = decode_request(
                output, tokenizer,
                truncated=getattr(output, "finish_reason", None) == "length",
                config=None if mode in TOKEN_MODES else hf_config)
            if mode in TOKEN_MODES:
                text = _extended_text_or_none(output, tokenizer, hf_config)
                if text is not None:
                    choice.message.content = text
                choice.message.grounding = document["multi_modal"]
            else:
                choice.message.content = json.dumps(document)
        return (choices, *rest)

    _create_text_choice._molmo3_patched = True
    OmniOpenAIServingChat._create_text_choice = _create_text_choice


def _patch_serving_chat_stream_grounding() -> None:
    """Collapse grounding tags to `<|PLACEHOLDER|>` as a response streams, opt-in per request.

    `_create_text_choice` is the non-streaming path only, so `stream=true` used to ignore the
    grounding arg and stream the tags. What reached the client was not the model's own markup: the
    detokenizer had already dropped the specials, turning
    `<points coords="<|POINT_PATCH|><|POINT_SUBPATCH|><|POINT_LOC|>1<|POINT_PATCH|>">cat</points>`
    into `<points coords="1">cat</points>`, whose coord string is the point *numbers* run together
    (`include_point_number` is an id-last placement) -- `"12"` for two points, `"1234567891011"` for
    eleven. It looked like a reference and was not one.

    So the text is now collapsed the same way `_create_text_choice` collapses it, and the two paths
    agree on `content` for the same request. A span from `<` to the tag's close is held back while it
    arrives; text outside a tag streams immediately. Elements ride out with the placeholder that
    replaces their tag, so `delta.grounding` arrives per tag rather than once at the end -- the
    client contract is unchanged (accumulate them into a list), and placeholders and elements now
    match one for one.

    `placeholder` and `text` both collapse; they differ only in whether the elements are
    attached.
    `json` cannot be produced incrementally -- it is the whole message, which is not a message until
    the last token -- so its chunks carry no content and the serialized message arrives as one final
    delta instead.

    Nothing about the decode is streaming-specific: `decode_request` already reads
    `cumulative_token_ids`, and `_payload_rows` already accepts the mid-stream list-of-tensors form
    as well as the consolidated one the final chunk carries.
    """
    try:
        from vllm_omni.entrypoints.openai.serving_chat import OmniOpenAIServingChat
    except ImportError:
        return  # no OpenAI server in this process; nothing to patch

    original = OmniOpenAIServingChat.chat_completion_stream_generator
    if getattr(original, "_molmo3_patched", False):
        return

    # Bound by name rather than by position: this override lives in vllm-omni, not vLLM, and its
    # parameter list is not something this port controls.
    signature = inspect.signature(original)

    async def chat_completion_stream_generator(self, *args, **kwargs):
        try:
            bound = signature.bind(self, *args, **kwargs)
            bound.apply_defaults()
        except TypeError:
            bound = None  # not the parameter list we expected; stream normally

        request = None if bound is None else bound.arguments.get("request")
        results = None if bound is None else bound.arguments.get("result_generator")
        tokenizer = None if bound is None else bound.arguments.get("tokenizer")
        hf_config = getattr(self.model_config, "hf_config", None)
        mode = None if request is None else _grounding_mode(request, hf_config)
        uses_extended = getattr(hf_config, "uses_extended_grounding_tokens", False)
        # Extended text goes out for the token modes, and for no mode at all on a checkpoint that
        # has the tokens -- the same rule the non-streaming path follows.
        extended = mode in TOKEN_MODES or (mode is None and uses_extended)
        if results is None or tokenizer is None or (mode is None and not extended):
            # Deliberately the *original* args rather than the rebound ones: if the introspection
            # above was wrong, this path still has to work.
            async for chunk in original(self, *args, **kwargs):
                yield chunk
            return

        # The generator hands out serialized SSE strings, so the RequestOutput they were decoded
        # from is not reachable from the outside. Tee the input instead and keep the last one: its
        # token ids are cumulative and its payload holds every row resolved so far.
        last = {}

        async def tee():
            async for output in results:
                last["output"] = output
                yield output

        bound.arguments["result_generator"] = tee()
        rewriters = (_ExtendedStreamRewriters(tokenizer, hf_config, mode) if extended
                     else _StreamRewriters(tokenizer, hf_config, mode))

        async for chunk in collapse_grounding_stream(
            original(*bound.args, **bound.kwargs),
            lambda index: rewriters.update(last.get("output"), index),
            lambda: rewriters.flush(last.get("output")),
        ):
            yield chunk

    chat_completion_stream_generator._molmo3_patched = True
    OmniOpenAIServingChat.chat_completion_stream_generator = chat_completion_stream_generator


class _ExtendedStreamRewriters:
    """Streams the extended format, one `_ExtendedChoice` per choice.

    The same `(text, elements)` contract `_StreamRewriters` has, so `collapse_grounding_stream`
    drives both. The elements of `grounding_tokens` go out whole with the final chunk: they carry
    pixels, which need a full decode.
    """

    def __init__(self, tokenizer, config, mode=None):
        self.tokenizer = tokenizer
        self.config = config
        self.mode = mode
        self.eos = getattr(tokenizer, "eos_token_id", None)
        self.by_index: dict = {}

    def _state(self, index):
        if index not in self.by_index:
            self.by_index[index] = _ExtendedChoice(self.tokenizer, self.eos, self.config)
        return self.by_index[index]

    def _elements(self, output):
        if self.mode not in TOKEN_MODES or output is None:
            return None
        try:
            return decode_request(
                output, self.tokenizer,
                truncated=getattr(output, "finish_reason", None) == "length")["multi_modal"]
        except Exception as e:
            print(f"[molmo3] grounding: could not decode a streamed completion: {e!r}", flush=True)
            return None

    def _output(self, final_output, index):
        for position, output in enumerate(getattr(final_output, "outputs", None) or ()):
            if getattr(output, "index", position) == index:
                return output
        return None

    def update(self, final_output, index: int) -> tuple:
        try:
            output = self._output(final_output, index)
            return ("", []) if output is None else (self._state(index).push(output), [])
        except Exception as e:
            # The response is already being delivered, so a failure here must not truncate it
            print(f"[molmo3] grounding: could not stream extended tokens: {e!r}", flush=True)
            return "", []

    def flush(self, final_output) -> dict:
        """Whatever was still held back, plus the elements `grounding_tokens` attaches."""
        leftovers = {}
        for index, state in list(self.by_index.items()):
            output = self._output(final_output, index)
            try:
                tail = state.push(output, complete=True) if output is not None else ""
            except Exception:
                tail = ""
            leftovers[index] = (tail, self._elements(output) or [])
        return leftovers


class _ExtendedChoice:
    """One choice's cumulative ids, rendered as extended tokens up to what is settled."""

    def __init__(self, tokenizer, eos, config):
        self.tokenizer = tokenizer
        self.eos = eos
        self.config = config
        self.text = ""

    def push(self, output, complete: bool = False) -> str:
        ids = list(getattr(output, "cumulative_token_ids", None) or output.token_ids or ())
        while self.eos is not None and ids and ids[-1] == self.eos:
            ids.pop()
        payload = getattr(output, "multimodal_output", None)
        triples = [np.asarray(t) for t in _payload_rows(payload, "point_triples")]
        anchors = [int(a) for a in _payload_rows(payload, "mask_anchors")]
        shown = (substitute_extended_token_ids(ids, triples, anchors, self.config) if complete
                 else substitute_extended_stream(ids, triples, anchors, self.config))
        # Specials skipped so the machinery around the extended tokens does not reach the client,
        # matching what the non-streaming path returns. Re-decoded whole rather than per token: a
        # multi-byte character can straddle two of them.
        text = self.tokenizer.decode(shown, skip_special_tokens=True)
        delta = (text[len(self.text):] if text.startswith(self.text)
                 else text[_common(text, self.text):])
        self.text = text
        return delta


class _StreamRewriters:
    """Streams `json_objects` documents: the text as it arrives, the elements at the end.

    One `_ChoiceStream` per choice, fed from the teed `RequestOutput`s. Swallows its own failures:
    this runs alongside a response that is already being delivered, so raising would truncate it.
    """

    def __init__(self, tokenizer, config, mode: str):
        self.tokenizer = tokenizer
        self.config = config
        self.mode = mode
        self.eos = getattr(tokenizer, "eos_token_id", None)
        self.by_index: dict = {}
        # One document assembler and one grounding counter per choice
        self.documents: dict = {}
        self.next_ids: dict = {}

    def update(self, final_output, index: int) -> tuple:
        """`(text, elements)` for everything choice `index` has produced since the last call."""
        return self._stream_document(final_output, index), []

    def _stream_document(self, final_output, index: int) -> str:
        """The next slice of choice `index`'s document: its text, as the text arrives.

        `text` is the document's first key, so the object can be opened and the prose appended
        while it is still being generated. The groundings come after it in key order and so land
        at the end.
        """
        try:
            output = self._output(final_output, index)
            if output is None:
                return ""
            state = self.by_index.get(index)
            if state is None:
                state = self.by_index[index] = _ChoiceStream(
                    self.tokenizer, self.eos)
            text, elements = state.push(output)
            named, self.next_ids[index] = name_groundings_in_stream(
                text, elements, self.next_ids.get(index, 1))
            document = self.documents.get(index)
            if document is None:
                document = self.documents[index] = JsonObjectsStream()
            return document.feed(named)
        except Exception as e:
            # The document is still closed correctly by `flush`
            print(f"[molmo3] grounding: could not stream a document chunk: {e!r}", flush=True)
            return ""

    def flush(self, final_output) -> dict:
        """`{choice_index: (text, elements)}`: each choice's finished document, minus what is
        already on the wire, so the deltas concatenate to exactly the non-streaming document.

        A choice that will not decode falls back to its own text rather than ending the response
        with nothing.
        """
        request_output = getattr(final_output, "request_output", None)
        outputs = getattr(request_output, "outputs", None) or ()
        messages = {}
        for position, output in enumerate(outputs):
            index = getattr(output, "index", position)
            try:
                content = json.dumps(decode_request(
                    output, self.tokenizer,
                    truncated=getattr(output, "finish_reason", None) == "length",
                    config=self.config))
                document = self.documents.get(index)
                if document is not None:
                    content = document.finish(content)
            except Exception as e:
                print(f"[molmo3] grounding: could not decode a streamed completion: {e!r}",
                      flush=True)
                content = getattr(output, "text", "") or ""
            messages[index] = (content, [])
        return messages

    @staticmethod
    def _output(final_output, index: int):
        request_output = getattr(final_output, "request_output", None)
        outputs = getattr(request_output, "outputs", None) or ()
        for output in outputs:
            if getattr(output, "index", 0) == index:
                return output
        return outputs[index] if index < len(outputs) else None


class _ChoiceStream:
    """The token ids and payload rows one choice has produced, turned into collapser input."""

    def __init__(self, tokenizer, eos):
        self.tokenizer = tokenizer
        self.eos = eos
        self.text = ""
        self.taken: dict = {}
        self.media = None
        self.collapser = GroundingStreamCollapser(self._parse_span)

    def push(self, output) -> tuple:
        # Decoded from the ids, not from `output.text`, which honours the request's own
        # `skip_special_tokens` -- and the specials are exactly what the tag parser counts points by.
        ids = list(getattr(output, "cumulative_token_ids", None) or output.token_ids or ())
        while self.eos is not None and ids and ids[-1] == self.eos:
            ids.pop()
        text = self.tokenizer.decode(ids, skip_special_tokens=False)
        # The whole prefix is re-decoded rather than each new id on its own, because a multi-byte
        # character can straddle two tokens and decoding them apart mangles it.
        delta = text[len(self.text):] if text.startswith(self.text) else text[_common(text, self.text):]
        self.text = text

        payload = getattr(output, "multimodal_output", None)
        if self.media is None:
            crops = crop_metadata_from_payload(payload)
            if crops is not None:
                from molmo3_vllm.document import layout_from_crops, load_processor
                self.processor = load_processor(self.tokenizer.name_or_path)
                self.media = layout_from_crops(crops)
        rows = {}
        for key in ("point_triples", "mask_scores", "mask_anchors"):
            available = _payload_rows(payload, key)
            rows[key] = list(available[self.taken.get(key, 0):])
            self.taken[key] = len(available)
        return self.collapser.feed(delta, rows)

    def _parse_span(self, span: str, rows: dict) -> tuple:
        """One candidate tag, decoded: a lone placeholder and its element iff it decoded cleanly, and
        otherwise the span as the document's text has it, without standard grounding tokens."""
        from molmo3_vllm.document import decode_text

        if self.media is None:
            return span, []   # no image, or one the model never grounded against
        document = decode_text(
            self.processor, span, self.media,
            point_ids=[tuple(int(v) for v in np.asarray(t)[:3]) for t in rows.get("point_triples", ())],
            mask_anchors=[int(a) for a in rows.get("mask_anchors", ())],
            mask_scores=list(rows.get("mask_scores", ())))
        elements = document["multi_modal"]
        if len(elements) == 1 and GROUNDING_MARKER_RE.fullmatch(document["text"]):
            return PLACEHOLDER, elements
        return (span if elements else document["text"]), []


def _common(a: str, b: str) -> int:
    """Length of the common prefix of two strings."""
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def _require_partial_cudagraphs(engine_args: dict) -> None:
    """Refuse a cudagraph mode that captures the whole forward.

    The grounding head is Python that has to run on every decode step: it primes from the image
    rows, resolves each grounding token, and feeds `constrain`. A *full* cudagraph replaces the
    model call with a graph replay -- `gpu_model_runner.py` wraps the model in `CUDAGraphWrapper`
    whenever `cudagraph_mode.has_full_cudagraphs()` -- and replay never enters our forward at all.
    The result is a server that captions perfectly and silently never points, which is how this
    was found.

    PIECEWISE is fine, and is what this downgrades to: it captures only inside the compiled text
    model, so the outer Python still runs. Verified 5/5 on the parity suite, point triple identical
    -- but only once the grounding feedback stopped being written into a *clone* of `inputs_embeds`
    (see `_apply_grounding_feedback`); a fresh tensor is invisible to replay, which showed up as a
    correct patch index with a wrong sub-patch and location.
    """
    config = engine_args.get("compilation_config")
    mode = None
    if isinstance(config, dict):
        mode = config.get("cudagraph_mode")
    elif config is not None:
        mode = getattr(config, "cudagraph_mode", None)
    name = getattr(mode, "name", mode)
    if name is not None and "FULL" not in str(name):
        return  # NONE or PIECEWISE: the head runs
    # print, not logger: this module's logger sits outside vLLM's `vllm.*` namespace and gets no
    # handler, so a warning here is silently dropped -- verified, zero lines reached the log. The
    # stage subprocess's stdout *is* forwarded.
    print(
        f"[molmo3] cudagraph_mode={name or 'unset (vLLM defaults to a full mode)'} captures the "
        f"whole forward, which skips the grounding head entirely; using PIECEWISE instead.",
        flush=True)
    engine_args["compilation_config"] = {
        **(config if isinstance(config, dict) else {}), "cudagraph_mode": "PIECEWISE"}


def _patch_process_memory_probe() -> None:
    """Stop a missed NVML PID lookup from sizing the KV cache as if the weights were free.

    `get_process_gpu_memory` (vllm_omni/worker/gpu_memory_utils.py) returns 0 when no running
    compute process matches `os.getpid()`, and `determine_available_memory` (worker/base.py:133)
    cannot tell that apart from "this process uses no GPU memory": it hands the *entire*
    `gpu_memory_utilization` budget to the KV cache with nothing subtracted for the weights, then
    dies in `_dummy_sampler_run` long after the number that doomed it was logged. NVML reports host
    PIDs, so this hits any container whose PID namespace `detect_pid_host()` does not notice.

    Reporting None instead falls through to that profiling path, `requested - (weights + peak
    activation + non-torch)`, which is what core vLLM does everywhere (v1/worker/gpu_worker.py:448).
    A real reading is still preferred; only a miss becomes "unknown".
    """
    if os.environ.get("MOLMO3_MEMORY_PATCH") == "0":
        return

    from vllm_omni.worker import gpu_memory_utils

    original = gpu_memory_utils.get_process_gpu_memory
    if getattr(original, "_molmo3_patched", False):
        return

    def get_process_gpu_memory(*args, **kwargs):
        used = original(*args, **kwargs)
        # 0 is not a reachable true value: the weights are resident before this is consulted.
        return None if not used else used

    get_process_gpu_memory._molmo3_patched = True
    gpu_memory_utils.get_process_gpu_memory = get_process_gpu_memory
    # Same from-import rebinding trap as `_patch_stage_engine_args`; worker.base is usually imported
    # after this runs, but patch it too if it got there first.
    worker_base = sys.modules.get("vllm_omni.worker.base")
    if worker_base is not None and hasattr(worker_base, "get_process_gpu_memory"):
        worker_base.get_process_gpu_memory = get_process_gpu_memory


def _patch_stage_engine_args() -> None:
    """Pin the two stage engine args the grounding head depends on, and partial cudagraphs.

    `model_impl="vllm"`: without it, a registration that failed to reach a stage subprocess does not
    fail -- vLLM silently substitutes its generic Transformers backend, which loads a *different*
    model that still produces plausible text. That is much worse than a startup error, and it is not
    hypothetical: it is how this port behaved for its whole first day.

    `enable_prefix_caching=False`: the head is primed from the LLM hidden states at the image
    positions, so the forward that consumes the image block has to actually compute it. A prefix-cache
    hit covering that block would leave those rows out of the batch entirely -- `Molmo3GroundingHead.
    prime` would raise on the token/position count rather than corrupt anything, but the request would
    fail. Little is lost: the image block dominates these prompts, and reuse needs the same image
    *and* the same prefix. If prefix caching is ever wanted here, vllm-omni's own hidden-state prefix
    cache (`_model_needs_full_prefix_hidden_states`, `get_merged_hidden_states`) is the way in.

    The multimodal processor cache is left **on**. An earlier version of this port had to disable
    it: a repeated image was served from the cache, `_process_image_input` was never called
    again, and the head had nothing to prime from -- measured, the encoder ran *once* across five
    sequential requests on the same image. Now the head's inputs ride in extra columns of the returned
    embedding, so they are what `self.encoder_cache` stores and what `_gather_mm_embeddings` hands
    back on a hit. Reuse is not just safe but correct: those columns are pure functions of the pixels.

    Engine kwargs passed to `Omni(...)` do not reach the per-stage engine args, so both have to be
    injected where the stage args are assembled. Launching process only; the values travel with the
    config.
    """
    from vllm_omni.engine import stage_init_utils, stage_runtime

    original = stage_init_utils.build_engine_args_dict
    if getattr(original, "_molmo3_patched", False):
        return

    def build_engine_args_dict(*args, **kwargs):
        engine_args = original(*args, **kwargs)
        engine_args["model_impl"] = "vllm"
        engine_args["enable_prefix_caching"] = False
        _require_partial_cudagraphs(engine_args)
        return engine_args

    build_engine_args_dict._molmo3_patched = True

    # Rebind in every module that holds a reference, not just the defining one: the importers use
    # `from ... import build_engine_args_dict`, which copies the original function object into their
    # own namespace at import time, so patching only `stage_init_utils` leaves the live call path
    # (stage_runtime) on the unpatched original -- silently, which is how both of these injections
    # sat inert until the child's config dump was actually checked.
    stage_init_utils.build_engine_args_dict = build_engine_args_dict
    stage_runtime.build_engine_args_dict = build_engine_args_dict
    serve_cli = sys.modules.get("vllm_omni.entrypoints.cli.serve")
    if serve_cli is not None and hasattr(serve_cli, "build_engine_args_dict"):
        serve_cli.build_engine_args_dict = build_engine_args_dict
