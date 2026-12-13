# SPDX-License-Identifier: Apache-2.0
"""Molmo3's pointing/segmentation head, for the vllm-omni port.

Mirrors transformers' grounding head (`transformers/models/molmo3/modeling_molmo3.py`), which
follows the native training code. The parameters live here as one module so the weight mapper can rewrite
the checkpoint's flat `model.<name>.*` keys to `grounding.<name>.*`.

The state is **per request**, so every `[batch, ...]` tensor in the HF version loses its leading
dimension and the batch-index gathers become plain indexing.

`GroundingState` holds no image-side tensors of its own:
they live in a per-token `HiddenStateCacheSpec` KV cache group, and the properties gather each back
on demand. The state carries the cache handles plus the lightweight sequential scalars (see the
field comments). The head's math is unchanged by where any of it lives.
"""

import math
import os
from dataclasses import dataclass, field

import torch

import torch.nn.functional as F
from torch import nn

from molmo3_vllm.mask_modules import (
    MASK_EDGES, MaskAffinity, SubpatchConv, diffuse_mask)
from molmo3_vllm.crop_layout import build_crop_metadata
from molmo3_vllm.state import INDEX_DIGITS, decode_ints, encode_ints

# Matches the native model's masking constant
SMALL_VALUE = -1e9


def rotate_half(x: torch.Tensor) -> torch.Tensor:
    x1, x2 = x.chunk(2, dim=-1)
    return torch.cat((-x2, x1), dim=-1)


class Molmo3FlatRotaryEmbedding(nn.Module):
    """Rotary for flat `[N, dim]` grounding queries/keys with one position id per row.

    The sin/cos table is rebuilt per call rather than cached in a buffer: it is tiny (max_len x dim,
    where max_len is the number of image tokens), and a non-persistent buffer is exactly the thing
    that a meta-device load leaves uninitialised -- the bug that made the converted Molmo2 model
    position-blind.
    """

    def __init__(self, rope_theta: float, dim: int):
        super().__init__()
        self.rope_theta = rope_theta
        self.dim = dim

    def forward(self, x: torch.Tensor, pos_ids: torch.Tensor, max_len: int) -> torch.Tensor:
        x_ = x.float()
        with torch.autocast(x.device.type, enabled=False):
            inv_freq = 1.0 / (
                self.rope_theta
                ** (torch.arange(0, self.dim, 2, device=x.device, dtype=torch.float) / self.dim)
            )
            seq = torch.arange(max_len, device=x.device, dtype=torch.float)
            freqs = torch.einsum("i , j -> i j", seq, inv_freq)
            positions = torch.cat((freqs, freqs), dim=-1)
            if pos_ids.dim() == 2:
                pos_ids = pos_ids.squeeze(-1)
            pos_sin = positions.sin().type_as(x_)[pos_ids]
            pos_cos = positions.cos().type_as(x_)[pos_ids]
            x_ = (x_ * pos_cos) + (rotate_half(x_) * pos_sin)
        return x_.type_as(x)



def build_video_crop_metadata(
    token_pooling: torch.Tensor,
    vit_grid: tuple[int, int, int],
    original_size: torch.Tensor,
    timestamps: torch.Tensor,
    patch_size: int,
) -> dict:
    """The layout `token_ids_to_coordinates`' video branch needs, which native builds per video.

    A video has no crops: every frame is one resized grid, so the ViT mapping is a plain
    `arange` over `(frames, h, w)`, as the native video preprocessor builds it. It is offset by
    the smallest index in `token_pooling` because vLLM shifts a video's indices by the patches of
    any videos encoded before it in the same call -- the client matches pooling values against this
    mapping, so the two must share that shift. `timestamps` (seconds, one per frame) are what a
    decoded point reports as its `time`.
    """
    frames, h, w = (int(v) for v in vit_grid)
    if timestamps.shape[0] != frames:
        raise RuntimeError(f"grounding: {timestamps.shape[0]} timestamps for {frames} frames")
    base = int(token_pooling[token_pooling >= 0].min())
    mapping = base + torch.arange(frames * h * w, dtype=torch.int32).reshape(frames, h, w)
    width, height = (int(v) for v in original_size)
    as_int = lambda values: torch.tensor(values, dtype=torch.int32)
    return dict(
        image_size=as_int([width, height]),
        resized_size=as_int([w * patch_size, h * patch_size]),
        vit_patch_mapping=mapping,
        token_pooling=token_pooling.to(torch.int32).cpu(),
        timestamps=timestamps.to(torch.float32).cpu(),
    )


# The payload keys the metadata is emitted under, and the names `extract_grounding` expects back.
# `timestamps` is empty for an image; its presence is what makes `extract_grounding` decode a video.
CROP_METADATA_KEYS = ("image_size", "resized_size", "vit_patch_mapping", "token_pooling",
                      "timestamps")

# Companions that say how to split the above back into per-image pieces. Separate from
# CROP_METADATA_KEYS because they are wire bookkeeping, not part of what `extract_grounding` reads.
CROP_LAYOUT_KEYS = ("image_ids", "splits")
CROP_PAYLOAD_KEYS = CROP_METADATA_KEYS + CROP_LAYOUT_KEYS


def pack_crop_metadata(metas: list, image_ids: list | None = None) -> dict:
    """Flatten per-image crop metadata into tensors the payload channel can carry.

    The channel gives one tensor per key per request, so several images have to be packed into one.
    `vit_patch_mapping` is **ragged** -- its width is that image's cropped grid, which differs
    between images of different aspect ratios -- so it is flattened rather than stacked, and
    `splits` records the shapes that inverts it.

    Each entry is tagged with its `image_ids` rather than the set being tagged with a count. The
    payload CONCAT_DIM0-accumulates across steps, so tagging per image is what lets a caller emit
    whichever images a given forward saw and leave the joining to the output processor -- and it
    also subsumes the duplicate case, since a request that re-primes re-emits ids already seen and
    the decoder keeps the last of each. A count could express neither: "N images" and "one image
    emitted N times" have identical shapes.
    """
    ids = range(len(metas)) if image_ids is None else image_ids
    # (pooling rows, frames, mapping rows, mapping cols); frames is 0 for an image, whose mapping is
    # 2-D, and the frame count for a video, whose mapping is (frames, rows, cols).
    splits = torch.tensor(
        [[m["token_pooling"].shape[0], *((0,) + tuple(m["vit_patch_mapping"].shape))[-3:]]
         for m in metas], dtype=torch.int32)
    return {
        "image_size": torch.cat([m["image_size"] for m in metas]),
        "resized_size": torch.cat([m["resized_size"] for m in metas]),
        "token_pooling": torch.cat([m["token_pooling"] for m in metas], dim=0),
        "vit_patch_mapping": torch.cat([m["vit_patch_mapping"].reshape(-1) for m in metas]),
        "timestamps": torch.cat([m.get("timestamps", torch.zeros(0)) for m in metas]),
        "image_ids": torch.tensor([int(i) for i in ids], dtype=torch.int32),
        "splits": splits,
    }


def crop_metadata_from_payload(payload) -> list | None:
    """Per-image crop layouts from a completion's payload, as `extract_grounding` wants them.

    The inverse of `pack_crop_metadata`. Returns None when the request produced no grounding, and
    one dict per image otherwise -- a list even for a single image, which is the shape
    `extract_grounding` takes.

    Entries are keyed by their image id, so this does not care how they were spread across steps:
    the payload CONCAT_DIM0-accumulates, and a forward may emit only the images it saw. A repeated
    id means the request re-primed after preemption and re-emitted, so the last entry for an id
    wins -- the copies are equivalent, and this needs no count to tell them apart.
    """
    import numpy as np

    raw = {}
    for key in CROP_PAYLOAD_KEYS:
        value = payload.get(f"crop_{key}") if payload is not None else None
        if value is None:
            return None
        raw[key] = np.asarray(value)

    ids = raw["image_ids"].reshape(-1)
    splits = raw["splits"].reshape(-1, 4)
    if len(ids) != len(splits):
        raise ValueError(
            f"crop metadata is inconsistent: {len(ids)} image id(s) but {len(splits)} split row(s)")

    metas, pool_at, map_at, size_at, time_at = {}, 0, 0, 0, 0
    for image_id, (pooling_rows, frames, rows, cols) in zip(ids.tolist(), splits.tolist()):
        pooling_rows, frames, rows, cols = int(pooling_rows), int(frames), int(rows), int(cols)
        n_map = max(frames, 1) * rows * cols
        mapping = raw["vit_patch_mapping"][map_at: map_at + n_map]
        # Assigned by id, so a re-emitted id overwrites rather than appends. Offsets still advance
        # over every entry, because the data arrays carry each emission in order.
        meta = dict(
            image_size=tuple(int(v) for v in raw["image_size"][size_at: size_at + 2]),
            resized_size=tuple(int(v) for v in raw["resized_size"][size_at: size_at + 2]),
            token_pooling=raw["token_pooling"][pool_at: pool_at + pooling_rows],
            vit_patch_mapping=mapping.reshape(frames, rows, cols) if frames else
            mapping.reshape(rows, cols),
        )
        if frames:
            # Python floats, rounded to the millisecond the hand-off carries: a decoded point
            # reports one as its `time`, json.dumps refuses numpy float32, and unrounded the float32
            # path turns 0.3 into 0.30000001192092896.
            meta["timestamps"] = [round(float(t), 3)
                                  for t in raw["timestamps"][time_at: time_at + frames]]
        metas[int(image_id)] = meta
        pool_at += pooling_rows
        map_at += n_map
        size_at += 2
        time_at += frames

    # Contiguous from zero: a gap means an image's metadata never arrived, and decoding the rest
    # against the wrong grids is exactly the silent error this whole channel exists to avoid.
    if sorted(metas) != list(range(len(metas))):
        raise ValueError(
            f"crop metadata covers images {sorted(metas)}, expected 0..{len(metas) - 1}")
    return [metas[i] for i in range(len(metas))]


def image_sizes_from_crops(crops) -> list:
    """`(width, height)` per image, indexed the way an element's leading image index is.

    Which is to say: positionally, because `crop_metadata_from_payload` already returns its entries
    contiguous from image 0 and refuses a payload with a gap.
    """
    return [tuple(crop["image_size"]) for crop in crops or ()]


def _payload_rows(payload, key) -> list:
    """The rows of one payload tensor, tolerating the mid-stream list-of-chunks form.

    Consolidation runs only when a request finishes (output_processor.py:make_request_output), so a
    streamed chunk carries a Python list of per-step tensors under this key while the final chunk
    carries one concatenated tensor. `.get()` finds both -- it searches tensors then metadata, and
    the unconsolidated list lands in the latter -- so only the shape differs.
    """
    value = None if payload is None else payload.get(key)
    if value is None:
        return []
    if isinstance(value, list):
        return [row for chunk in value for row in chunk]
    return list(value)


def completion_token_ids(completion, tokenizer) -> list:
    """The completion's generated ids, stop token trimmed.

    Taken from the ids rather than `completion.text`, which honours the request's own
    `skip_special_tokens`: the tag parser matches the literal `<|POINT_PATCH|>` / `<|SEG_MASK|>`
    strings to work out how many points each tag owns, so a request that stripped them would decode
    to zero points and zero masks with no error at all. Keeping the specials also keeps the stop
    token, which would otherwise show up as a trailing `<|im_end|>` in the text a client displays.
    """
    token_ids = list(getattr(completion, "cumulative_token_ids", None) or completion.token_ids)
    eos = getattr(tokenizer, "eos_token_id", None)
    while eos is not None and token_ids and token_ids[-1] == eos:
        token_ids.pop()
    return token_ids


def extended_completion_text(completion, tokenizer, config) -> str | None:
    """The completion's text in the extended format, or None when there is nothing to rewrite.

    Separate from `decode_request` rather than folded into it: `extract_grounding` finds its points
    by matching the literal `<|POINT_PATCH|>` strings, so it has to keep reading the standard text.
    The two are alternative renderings of one generation, not stages of a pipeline.
    """
    import numpy as np

    from molmo3_vllm.serving import substitute_extended_token_ids

    if not getattr(config, "uses_extended_grounding_tokens", False):
        return None
    payload = getattr(completion, "multimodal_output", None)
    token_ids = completion_token_ids(completion, tokenizer)
    triples = [np.asarray(t) for t in _payload_rows(payload, "point_triples")]
    anchors = [int(a) for a in _payload_rows(payload, "mask_anchors")]
    rewritten = substitute_extended_token_ids(token_ids, triples, anchors, config)
    if rewritten == token_ids:
        return None
    # `skip_special_tokens=True` now that the extended tokens are minted non-special: they survive
    # while the machinery around them -- an unsubstituted `<|CENTER_PATCH|>`, `<|im_end|>`, the
    # image tokens -- is dropped, which is what a client wants to read.
    return tokenizer.decode(rewritten, skip_special_tokens=True)


def document_tokens(completion, tokenizer, config, truncated: bool = False) -> str | None:
    """The whole completion in the extended format, for a `json_objects` document's `tokens`.

    Plain text when it has no grounding. None on a checkpoint without extended tokens, or when the
    grounding cannot be placed: the document then has no `tokens` and replays from its elements.
    """
    from molmo3_vllm.serving import strip_unclosed_tag

    if not getattr(config, "uses_extended_grounding_tokens", False):
        return None
    try:
        text = extended_completion_text(completion, tokenizer, config)
    except ValueError as e:
        print(f"[molmo3] grounding: no `tokens` for this document: {e!r}", flush=True)
        return None
    if text is None:
        text = tokenizer.decode(completion_token_ids(completion, tokenizer), skip_special_tokens=True)
    return strip_unclosed_tag(text) if truncated else text


def decode_request(completion, tokenizer, *, truncated: bool = False,
                   mask_threshold: float = 0.5, config=None) -> dict:
    """One completion's grounding as a document, from the payload alone.

    `{"text", "multi_modal", "type"}`: `text` names each grounding `<points id="N">label</points>`,
    and each element has pixel and normalized coordinates (masks as COCO RLE) and its `text`, the
    tag in extended tokens.

    A generation cut off by `max_tokens` (`truncated`) has its unclosed tag dropped first: the tag
    parser needs the close to know which points the tag owns, so it could not be decoded anyway.

    With `config`, the document also gets `tokens`, last: the whole turn in extended tokens, which a
    replayed turn uses verbatim (`document_tokens`).
    """
    document = _decode_document(completion, tokenizer, truncated, mask_threshold)
    tokens = None if config is None else document_tokens(completion, tokenizer, config, truncated)
    if tokens is not None:
        document["tokens"] = tokens
    return document


def _decode_document(completion, tokenizer, truncated, mask_threshold) -> dict:
    import numpy as np

    from molmo3_vllm.document import decode_text, layout_from_crops, load_processor
    from molmo3_vllm.serving import strip_unclosed_tag

    token_ids = completion_token_ids(completion, tokenizer)
    text = tokenizer.decode(token_ids, skip_special_tokens=False)
    if truncated:
        text = strip_unclosed_tag(text)

    payload = getattr(completion, "multimodal_output", None)
    triples = [tuple(int(v) for v in np.asarray(t)[:3]) for t in _payload_rows(payload, "point_triples")]
    masks = _payload_rows(payload, "mask_scores")
    anchors = [int(a) for a in _payload_rows(payload, "mask_anchors")]
    no_points = _payload_rows(payload, "no_point")

    crops = crop_metadata_from_payload(payload)
    if crops is None:
        if triples or masks:
            raise ValueError(
                "grounding: this completion carries points/masks but no crop metadata, so they "
                "cannot be turned into pixels. The metadata is emitted once, on the step that primed "
                "the request -- losing it means the payload was truncated in transit.")
        # No image, or an image the model never grounded against: the text stands on its own.
        return dict(text=text, multi_modal=[], type="text")

    processor = load_processor(tokenizer.name_or_path)
    layout = layout_from_crops(crops)
    return decode_text(processor, text, layout, point_ids=triples, mask_anchors=anchors, mask_scores=masks,
                       no_point=float(no_points[0]) if no_points else None, mask_threshold=mask_threshold)


@dataclass
class GroundingImageInputs:
    """The head's image-side inputs for one request, recovered from the embedding's extra columns."""

    vit_features: torch.Tensor  # [P, S, subpatch_dim], pre-connector, pre-positional-embedding
    image_features: torch.Tensor  # [P, d_model], the connector output
    valid: torch.Tensor  # [P, S] bool, false where the pooling window is padding
    # The integer metadata below is on the host: it is only read there, and keeping it off the
    # device spares a sync per field per image.
    token_pooling: torch.Tensor  # [P, S] int, the pooled-patch indices (batch offset included; it
    # cancels in the client's decode, which compares these values against a mapping derived from them)
    # One entry per image, in image order: a request may carry several.
    image_grids: list  # each [4] int, (resized_h, resized_w, h, w) in pooled-token units
    original_size: list  # each [2] int, (width, height) of the source image
    image_index: torch.Tensor  # [P] int, which image (0, 1, ...) each pooled row belongs to
    # [P] float seconds: the frame each row came from, for a video; 0 for an image. A video's grid
    # entry is (frames, vit_h, vit_w, 0) -- the trailing 0 is what marks it, since an image's
    # pooled width is never 0.
    frame_times: torch.Tensor | None = None
    # Present only when the model has the matching module (`subpatch_conv`, `mask_affinity`).
    conv_features: torch.Tensor | None = None  # [P, S, subpatch_dim], added to the key features
    diffusion_weights: torch.Tensor | None = None  # [P, W], an image's edge weights spread over rows
    raster_index: torch.Tensor | None = None  # [P, S] int, position in the image's own ViT raster
    diffusion_crops: torch.Tensor | None = None  # [P] int, the row's image's crop count


#: ViT raster positions an image may have per pooled token, which sizes the per-row share of its
#: diffusion weights. The checkpoint image processors top out at 5.65 (9 crops, 1162 tokens); a
#: video has exactly its pooling size (9 at 3x3), which the model raises this to.
MAX_RASTER_PER_TOKEN = 6


class Molmo3MlpMerge(nn.Module):
    """Gated MLP over two broadcastable inputs (native `MlpMerge`, molmo_point/modules.py)."""

    def __init__(self, in_fe1, in_fe2, hidden_size, out_dim, bias=True):
        super().__init__()
        self.w_in1 = nn.Linear(in_fe1, hidden_size * 2, bias=False)
        self.w_in2 = nn.Linear(in_fe2, hidden_size * 2, bias=False)
        self.w_out = nn.Linear(hidden_size, out_dim, bias=bias)

    def forward(self, x1: torch.Tensor, x2: torch.Tensor) -> torch.Tensor:
        x, gate = (self.w_in1(x1) + self.w_in2(x2)).chunk(2, dim=-1)
        return self.w_out(x * F.silu(gate))


def diffuse_scores(scores, raster_index, weights, grid, steps):
    """Diffuse one image's `[P, S, n_locs]` mask logits over its ViT raster.

    Native `Molmo3._diffuse_scores` for a single mask: scatter onto each crop's raster, diffuse,
    read back. `raster_index` is image-local; locations no pooled token owns start at zero.
    """
    n_locs = scores.shape[-1]
    n_crops = weights.shape[0]
    r = int(round(math.sqrt(n_locs)))
    keep = raster_index >= 0
    raster = scores.new_zeros(n_crops * grid * grid, n_locs)
    raster[raster_index[keep]] = scores[keep]
    m = raster.reshape(1, n_crops, grid, grid, r, r)
    m = m.permute(1, 0, 2, 4, 3, 5).reshape(n_crops, 1, grid * r, grid * r)
    m = diffuse_mask(m, weights.to(m.dtype), steps)
    m = m.reshape(n_crops, 1, grid, r, grid, r)
    m = m.permute(1, 0, 2, 4, 3, 5).reshape(n_crops * grid * grid, n_locs)
    out = scores.clone()
    out[keep] = m[raster_index[keep]]
    return out


@dataclass
class GroundingState:
    """One request's grounding state.

    `point_labels` mirrors the native register with the batch and sequence
    dimensions dropped: `[patch, subpatch, loc, weight, rotate_by, label]`, all -1 initially.
    """

    # Image-side. The five big per-image-token tensors live in a KV cache group; this holds only the
    # handle and the slots they were written to, and the properties below gather them back on demand.
    image_cache: object | None = None
    # Backend handle: cache slots for the KV-backed store, a dict of host tensors for the CPU one.
    handle: object | None = None
    # Sequential state, as plain Python fields: 8 values, all fixed-size. An earlier revision held
    # them in a MambaSpec register and it was reverted -- that cost the whole mamba metadata
    # dependency chain (MODELS_CONFIG_MAP, SHORT_CONV metadata, state_indices_tensor semantics) and
    # bought no failure mode back, since a prefix-cache hit gets a *fresh* register and so inherits
    # nothing from it either. The bulky, prefix-shareable per-image-token tensors stay in the KV
    # cache, where their memory is inside admission control -- the split is by size and shareability.
    #
    # These values plus `slots` are the only per-request Python state left, and they no longer live
    # in a model-held dict: this object is stored in the request's own `model_intermediate_buffer`
    # entry, which vllm-omni's runner frees when the request finishes. Moving them into a register
    # as well would eliminate this object entirely, but only together with deriving `slots` from the
    # image cache's block table each step.
    point_labels: torch.Tensor | None = None
    prev_token: int | None = None
    list_started: bool = False
    """Whether the last <|POINT_PATCH|> chose a real patch, so a point list is under way."""
    last_patch_token: int | None = None
    """The last <|POINT_PATCH|> or <|CENTER_PATCH|> fed, for the repeated-center rule."""
    first_no_point: float | None = None
    """End-of-points probability at the answer's first <|POINT_PATCH|>; 1 minus it is the
    first element's `confidence`, as in native and transformers."""
    max_image_pos_id: int = 1

    # Accumulation across prefill chunks. A request's images need not all arrive in one forward:
    # the scheduler's rollback keeps a single item whole but may end a chunk *between* images.
    images_absorbed: int = 0
    """How many images have been written so far, so the next chunk's metadata gets global ids."""
    pos_offset: int = 0
    """Where the next image's `image_pos_ids` continue from, matching native's per-image offset."""
    last_image_position: int = -1
    """Highest absolute position absorbed. A chunk that does not exceed it is a re-prefill."""
    rows_absorbed: int = 0
    """Pooled image rows written so far. Where the store ends and this chunk's hand-off begins."""

    # Replay across preemption. vLLM frees a preempted request's blocks and recomputes its prompt
    # *and* its generated tokens as a fresh prefill; this object survives that (vllm-omni pops the
    # buffer entry only on finish), so what it remembers is what makes the recomputation faithful.
    #
    # One entry per grounding token that has been *fed*, keyed by that token's absolute position:
    # `(token id, register snapshot)`. Per token rather than per completed triple, because a
    # preemption can land mid-triple -- an observed register of [452, 3, 0, -1, 452, 1] had the patch
    # and sub-patch resolved and the location not -- so the k-th grounding token in a replayed
    # sequence cannot be paired with the k-th recorded triple positionally. Position keying needs no
    # pairing at all. The snapshot is the whole register because that is exactly what the *next*
    # step's feedback reads: `resolve_and_record` writes the register and nothing else touches it
    # before `feedback_delta`, so replaying a snapshot and replaying a live step are the same
    # computation, which is why decode feedback is driven from here too rather than from a parallel
    # path.
    history: dict = field(default_factory=dict)
    prev_chunk_last: tuple | None = None
    """`(position, token id)` of the last row this request had in the previous forward.

    So the first row of a chunk can ask what preceded it, which its own `input_ids` cannot answer.
    Without it a grounding token sitting exactly on a chunk boundary would have its feedback
    silently skipped -- the one gap a within-chunk lookup cannot close.
    """
    # No output couriers here: a triple or mask is recorded and emitted by the same forward
    # (`resolve_and_record` -> `_build_grounding_payload`), so nothing waits for a later step.
    # Per-step memo, so several uses of the same tensor within one step gather once.
    _gathered: dict = field(default_factory=dict)

    @property
    def is_primed(self) -> bool:
        return self.handle is not None

    def _cached(self, name: str) -> torch.Tensor:
        if name not in self._gathered:
            self._gathered[name] = self.image_cache.read(self.handle, name)
        return self._gathered[name]

    def row(self, name: str, *index: int) -> torch.Tensor:
        """One element of a cached tensor, without materialising the rest.

        Deliberately not `self.patch_k[i]`: under the CPU store that would pull the whole tensor
        across PCIe to use one row of it, which is the cost this split exists to avoid.
        """
        return self.image_cache.read_row(self.handle, name, index)

    def begin_step(self) -> None:
        """Drop the per-step gather memo. The cache contents outlive it; these copies do not."""
        self._gathered.clear()

    # Named properties rather than fields so the head's math is unchanged by where they live.
    @property
    def patch_k(self) -> torch.Tensor:
        return self._cached("patch_k")

    @property
    def subpatch_k(self) -> torch.Tensor:
        return self._cached("subpatch_k")

    @property
    def loc_k(self) -> torch.Tensor:
        return self._cached("loc_k")

    @property
    def vit_features(self) -> torch.Tensor:
        return self._cached("vit_features")

    @property
    def image_features(self) -> torch.Tensor:
        return self._cached("image_features")

    @property
    def patch_k_mask(self) -> torch.Tensor:
        return self._cached("patch_k_mask") > 0.5

    @property
    def image_pos_ids(self) -> torch.Tensor:
        return decode_ints(self._cached("image_pos_ids")).squeeze(-1)

    def reset_register(self, device: torch.device) -> None:
        self.point_labels = torch.full([6], -1, dtype=torch.long, device=device)

    def restart_accumulation(self) -> None:
        """Drop everything absorbed so far, for a prefill that is being recomputed from the start.

        Only the accumulation is discarded, not the state object: it is reachable from the runner's
        per-request info and the caller keeps using it. The handle goes rather than being overwritten
        in place because the two backends hold different things (cache slots, host tensors) and
        neither needs its old contents -- the replay writes every row again.

        `history` deliberately survives: it is the record of what the replayed grounding tokens
        resolved to, so dropping it here would destroy the only thing that makes the replay faithful.
        The per-step gather memo must go, though -- its tensors were read through the old handle.
        """
        self.handle = None
        self.images_absorbed = 0
        self.rows_absorbed = 0
        self.pos_offset = 0
        self.max_image_pos_id = 1
        self.last_image_position = -1
        self._gathered.clear()


class FeedbackSource:
    """`row(name, *index)` over a request's image tensors, spanning the store and this step's rows.

    Feedback is added to the input embeddings before the language model runs, but a chunk's image
    rows only reach the store after it -- `patch_k` projects the LM's hidden states, so priming
    cannot happen any earlier. During a replay the two therefore coincide: the same forward both
    re-absorbs the image and has to reinject the feedback for grounding tokens further down the same
    chunk.

    `rows_absorbed` is the boundary. Below it a patch index is readable from the store; at or above
    it, only from this step's hand-off columns. For a multi-image request whose images were split
    across chunks that boundary is exactly the line between images already absorbed and images
    arriving now, so the same rule covers the split case without knowing it happened.
    """

    def __init__(self, state: GroundingState, image: GroundingImageInputs | None = None):
        self.state = state
        self.image = image

    def row(self, name: str, *index: int) -> torch.Tensor:
        first = index[0]
        if first < self.state.rows_absorbed:
            return self.state.row(name, *index)
        if self.image is None:
            raise RuntimeError(
                f"grounding: feedback needs image row {first}, but only "
                f"{self.state.rows_absorbed} rows are in the store and this forward carries no "
                "image rows for the request -- the recorded selection names a row that no longer "
                "exists anywhere")
        return getattr(self.image, name)[(first - self.state.rows_absorbed,) + tuple(index[1:])]


class Molmo3GroundingHead(nn.Module):
    """The pointing/segmentation parameters, plus the per-step head computation."""

    def __init__(self, config, layer_norm_eps: float, pooling_size=(2, 2)):
        super().__init__()
        from vllm.model_executor.layers.layernorm import RMSNorm

        self.config = config
        # An image-processor setting, not a model-config one; needed as an (h, w) pair to un-pool
        # `token_pooling` back into a patch grid, which the flat layout pool_size cannot recover.
        self.pooling_size = (int(pooling_size[0]), int(pooling_size[1]))
        d_model = config.text_config.hidden_size
        d_vit = config.vit_feature_dim
        # `subpatch_hidden` compresses the ViT features before anything consumes them, so only the
        # narrow version is ever cached; `subpatch_dim` is that width, or d_vit when it is off.
        subpatch_dim = config.subpatch_dim
        q, s, l = config.point_query_dims
        n_locations = config.n_locations

        self.x_norm = RMSNorm(d_model, eps=layer_norm_eps)
        self.subpatch_hidden = nn.Linear(d_vit, subpatch_dim) if config.subpatch_hidden else None
        self.patch_k = nn.Linear(d_model, q)
        n_keys = s + l * n_locations if config.support_segmentation else s
        predictor = getattr(config, "subpatch_k_predictor", "linear")
        if predictor in ("mlp", "mlp_conv"):
            # Also folds in the LLM state of the patch's pooled token, so it is built at prime time
            self.subpatch_loc_k = Molmo3MlpMerge(subpatch_dim, d_model, subpatch_dim * 2, n_keys)
        else:
            self.subpatch_loc_k = nn.Linear(subpatch_dim, n_keys)
        # Both read the ViT raster, so they run in the encoder and hand their output over
        self.subpatch_conv = SubpatchConv(d_vit, subpatch_dim, config.subpatch_conv_kernel) \
            if predictor == "mlp_conv" else None
        self.mask_diffusion_steps = getattr(config, "mask_diffusion_steps", 0)
        self.mask_affinity = MaskAffinity(d_vit, n_locations) if self.mask_diffusion_steps else None
        self.vit_grid = config.vit_config.image_num_patch
        self.raster_per_token = MAX_RASTER_PER_TOKEN
        # `from_q` steals one output dim of patch_q for the end-of-points logit.
        self.patch_q = nn.Linear(d_model, q + int(config.end_of_points_class == "from_q"))
        self.subpatch_q = nn.Linear(d_model, s)
        self.loc_q = nn.Linear(d_model, n_locations if config.patch_locations_as_classifier else l)
        self.mask_q = nn.Linear(d_model, sum(config.point_query_dims)) \
            if config.support_segmentation else None
        self.build_subpatch_embeddings = nn.Linear(subpatch_dim, d_model, bias=True)
        self.build_location_embeddings = nn.Embedding(n_locations, d_model) \
            if config.embed_location else None
        if config.token_prediction_rotary == "none":
            self.patch_rotary = None
        else:
            self.patch_rotary = Molmo3FlatRotaryEmbedding(
                config.token_prediction_rotary_theta or config.text_config.rope_theta, q)

    @property
    def diffusion_width(self) -> int:
        """Per-row columns for an image's diffusion weights, 0 when there is no diffusion."""
        if self.mask_affinity is None:
            return 0
        return self.raster_per_token * len(MASK_EDGES) * self.config.n_locations

    def raster_features(self, raster: torch.Tensor, token_pooling: torch.Tensor) -> dict:
        """What `subpatch_conv` and `mask_affinity` read off the `[1, n_vit, d_vit]` ViT raster.

        `conv_features` comes back gathered by pooled token like the ViT features; the diffusion
        weights stay per crop, `[n_crops, 8, grid_h*r, grid_w*r]`.
        """
        out = {}
        grid_h, grid_w = self.vit_grid
        if self.subpatch_conv is not None:
            conv = self.subpatch_conv(raster.to(self.subpatch_conv.proj.weight.dtype), grid_h, grid_w)
            conv = conv[0, torch.clip(token_pooling, 0)]
            out["conv_features"] = conv * (token_pooling >= 0).to(conv.dtype)[..., None]
        if self.mask_affinity is not None:
            out["diffusion_weights"] = self.mask_affinity(
                raster.to(self.mask_affinity.conv.weight.dtype), grid_h, grid_w)
        return out

    def compress_vit_features(self, vit_features: torch.Tensor) -> torch.Tensor:
        """Apply `subpatch_hidden` up front, so only the narrow features are carried and cached."""
        if self.subpatch_hidden is None:
            return vit_features
        return self.subpatch_hidden(vit_features.to(self.subpatch_hidden.weight.dtype))

    @property
    def grounding_token_ids(self) -> list[int]:
        cfg = self.config
        return [cfg.point_patch_id, cfg.point_subpatch_id, cfg.point_loc_id,
                cfg.seg_mask_id, cfg.center_point_id]

    @property
    def grounding_token_id_set(self) -> frozenset[int]:
        """The same ids for membership tests. Built once because the decode loop asks per row per
        step, while `grounding_token_ids` stays a list -- `constrain` indexes logits with it."""
        cached = getattr(self, "_grounding_token_id_set", None)
        if cached is None:
            cached = frozenset(self.grounding_token_ids)
            object.__setattr__(self, "_grounding_token_id_set", cached)
        return cached

    @property
    def patch_token_ids(self) -> tuple[int, int]:
        return self.config.point_patch_id, self.config.center_point_id

    def image_pos_ids(self, input_ids: torch.Tensor,
                      image_index: torch.Tensor | None = None,
                      start_offset: int = 0) -> tuple:
        """Rotary positions for the image tokens, in `one_d` mode.

        Per image: a running count of that image's high-res tokens minus one, floored at zero, so
        every `<im_low>` gets 0 and the `<im_patch>` tokens get 0, 1, 2, ... Then each image after
        the first is shifted by the previous image's maximum plus one, exactly as native does in
        `Molmo3Preprocessor._build_image_pos_ids` -- which is why `molmo3_preprocessor.py:291`
        concatenates the per-image arrays with no offset of its own.

        Positions therefore run continuously across images. A single global `cumsum` would agree
        everywhere except the low-res rows of images after the first (it would give the previous
        image's max, native gives max + 1); those rows are masked out of patch selection by
        `patch_k_mask`, so the difference is unobservable -- but matching native costs nothing once
        `image_index` is available.

        `image_index` is per *pooled* row (what the hand-off carries); `input_ids` covers the whole
        span. Passing None keeps the single-image behaviour, for callers that have no grouping.
        Returns `(positions, next_offset)`.
        """
        cfg = self.config
        is_high = input_ids == cfg.image_patch_id
        is_image = is_high | (input_ids == cfg.image_low_res_id)
        if image_index is None:
            return (torch.cumsum(is_high.long(), dim=0) - 1).clamp(min=0)[is_image], start_offset

        high_of_image = is_high[is_image]
        pos = torch.zeros_like(high_of_image, dtype=torch.long)
        offset = start_offset
        for i in range(int(image_index.max()) + 1):
            rows = image_index == i
            local = (torch.cumsum(high_of_image[rows].long(), dim=0) - 1).clamp(min=0)
            pos[rows] = local + offset
            offset = int(local.max()) + 1 + offset if local.numel() else offset
        # The offset is returned, not just applied: with images spread over several chunks the next
        # chunk has to continue the sequence, and it cannot recompute it from its own rows.
        return pos, offset

    @torch.no_grad()
    def prime(
        self,
        state: GroundingState,
        input_ids: torch.Tensor,
        pre_norm_hidden_states: torch.Tensor,
        image: GroundingImageInputs,
        image_cache,
        slots: torch.Tensor | None,
        host_ids: torch.Tensor,
        image_rows: torch.Tensor,
        last_image_position: int | None = None,
    ) -> tuple:
        """Absorb one forward's images: build their keys, store them, return their crop metadata.

        Called once per forward that carries image rows, which for a multi-image request may be
        several: the scheduler keeps a single item whole but may end a chunk between images. Rows
        accumulate in the store, so `patch_k`'s dependence on this chunk's LLM hidden states is
        satisfied while the earlier images stay readable. Returns `(metas, image_ids)`.

        `input_ids` and `pre_norm_hidden_states` are this request's rows only. `slots` are the cache
        slots of its image tokens in pooled-patch order for the KV-backed store, and None for the
        host-memory one, which needs no placement. `patch_k` is the one
        image-side tensor that is not a pure function of the pixels: it projects the *LLM* hidden
        states at the image positions, so it can only be built once the image block has been through
        the transformer -- but those positions precede every generated token, so it is still a pure
        function of the prefix.

        `host_ids` is `input_ids` on the host and `image_rows` the image-token offsets into it, on the
        device. With them, and the image metadata the hand-off unpacked on the host, nothing here
        waits on the GPU: this runs after the language model, so a sync would idle the GPU for the
        whole batch while the host catches up.
        """
        cfg = self.config
        valid = image.valid
        n_patches = valid.shape[0]

        # A prompt carrying grounding tokens used to be refused here. It is now replayed instead --
        # see `note_chunk`, which detects the re-prefill, and `feedback_for_row`, which reinjects
        # what each recorded token resolved to. The refusal for a prompt with *no* record behind its
        # grounding tokens lives there too, at the row that needs the record.
        # Recorded here rather than in `note_chunk` because a request's *first* forward has no state
        # for `note_chunk` to be called with -- the state is created further down this same call. Set
        # it there and a replay would compare against -1 and never be detected, which is exactly the
        # silent form of this failure: rows appended on top of the rows they were meant to replace.
        if last_image_position is not None:
            state.last_image_position = last_image_position

        # On the host: both inputs are host tensors, and the loop over images reads them per image
        image_pos_ids, next_offset = self.image_pos_ids(
            host_ids, image.image_index, start_offset=state.pos_offset)
        if state.images_absorbed == 0:
            state.reset_register(input_ids.device)
        # Monotonic across chunks: positions only grow, so the latest chunk's max is the request's.
        # It sizes the rotary table for `patch_q` at compute time, which runs after the last chunk.
        state.max_image_pos_id = max(state.max_image_pos_id, int(image_pos_ids.max()) + 1)
        state.pos_offset = next_offset
        image_pos_ids = image_pos_ids.to(input_ids.device, non_blocking=True)

        # One hand-off row per image token, so the rows line up with `image_rows` one to one
        if image_rows.shape[0] != n_patches:
            raise ValueError(
                f"grounding: {image_rows.shape[0]} image tokens in the prompt but {n_patches} "
                "pooled positions -- the head's patch indices would not line up with the image "
                "tokens")
        if os.environ.get("MOLMO3_OMNI_DEBUG") == "1" and not bool(valid.any(-1).all()):
            raise ValueError("grounding: an image token's pooling window is all padding")

        x_norm = self.x_norm(pre_norm_hidden_states.index_select(0, image_rows))

        # patch_k: project the image tokens' hidden states, then rotate to their own positions.
        patch_k = self.patch_k(x_norm)
        if self.patch_rotary is not None:
            patch_k = self.patch_rotary(
                patch_k, image_pos_ids.view(-1, 1), max_len=state.max_image_pos_id)

        # Only high-res tokens are pointable, so the low-res rows are masked out.
        is_high = input_ids.index_select(0, image_rows) == cfg.image_patch_id
        patch_k_mask = valid & is_high[:, None]

        # Only the keys see the neighbours; the features fed back into the sequence stay as they are
        key_features = image.vit_features
        if image.conv_features is not None:
            key_features = key_features + image.conv_features.to(key_features.dtype)
        if isinstance(self.subpatch_loc_k, Molmo3MlpMerge):
            dtype = self.subpatch_loc_k.w_out.weight.dtype
            keys = self.subpatch_loc_k(key_features.to(dtype), x_norm[:, None].to(dtype))
        else:
            keys = self.subpatch_loc_k(key_features.to(self.subpatch_loc_k.weight.dtype))
        if not cfg.support_segmentation:
            raise NotImplementedError(
                "the packed image cache layout assumes support_segmentation, which produces the "
                "sub-patch and location keys it reserves room for")
        s, l = cfg.point_query_dims[1], cfg.point_query_dims[2]
        subpatch_k, loc_k = torch.split(keys, [s, l * cfg.n_locations], dim=-1)

        # Per request there is no ragged packing, so the patch index indexes image_features directly
        # -- the HF version's `image_token_offset` exists only to skip other examples' rows.
        if image.image_features.shape[0] != n_patches:
            raise ValueError(
                f"grounding: image_features has {image.image_features.shape[0]} rows for "
                f"{n_patches} pooled positions; patch indices assume one row per position")

        # Pack one row per image token, in the layout's fixed order, and hand it to the KV cache. From
        # here on the head reads these back through `state`'s properties; nothing keeps a copy. The
        # index-valued tensors go in `encode_ints`-encoded, because the pool follows the model dtype
        # and raw indices are not exact in bf16.
        state.image_cache = image_cache
        sources = {
            "vit_features": image.vit_features,
            "image_features": image.image_features,
            "subpatch_k": subpatch_k,
            "loc_k": loc_k.reshape(n_patches, -1, cfg.n_locations, l),
            "patch_k": patch_k,
            "patch_k_mask": patch_k_mask.float(),
            "image_pos_ids": encode_ints(image_pos_ids[:, None]).float(),
        }
        if self.mask_affinity is not None:
            ordinal = (state.images_absorbed + image.image_index).to(
                image.raster_index.device, non_blocking=True)
            sources["diffusion_weights"] = image.diffusion_weights
            sources["raster_index"] = encode_ints(image.raster_index, INDEX_DIGITS).float()
            sources["diffusion_meta"] = encode_ints(
                torch.stack([ordinal, image.diffusion_crops], -1)).float()
        # Handed over per field, not pre-packed: only the KV backend needs one contiguous row per
        # token, and it does that packing itself. The host-memory backend copies each field
        # straight across, which avoids a strided host-side gather that cost more than the
        # transfer.
        # Append, not write: a request's images may arrive over several forwards, and the rows for
        # the earlier ones are unrecoverable by then -- `patch_k` needs the LLM hidden states at
        # those positions, and the hand-off columns are per step.
        state.handle = image_cache.append(state.handle, slots, sources)
        state.images_absorbed += len(image.image_grids)
        # Where the store now ends. Feedback runs before the LM and so before this chunk's rows are
        # written, which is what makes a row count -- not just an image count -- the thing to keep:
        # a patch index below it is readable from the store, at or above it only from this step's
        # hand-off columns.
        state.rows_absorbed += n_patches
        state.begin_step()

        if os.environ.get("MOLMO3_OMNI_DEBUG") == "1":
            # Round-trip every tensor through the cache. Without this, a run could pass while the
            # features came from somewhere other than the pool -- the trap the register change had.
            for name, source in sources.items():
                # The handle covers every image absorbed so far, so check the tail -- the rows this
                # call just appended. Comparing the whole thing would fail on the second chunk of a
                # multi-image prefill for the wrong reason.
                cached = state._cached(name)
                got = cached[-source.shape[0]:]
                if got.shape != source.shape or not torch.equal(got, source.to(got.dtype)):
                    raise AssertionError(
                        f"grounding: {name} did not round-trip through the image store "
                        f"(wrote {tuple(source.shape)}, read {tuple(got.shape)} of "
                        f"{tuple(cached.shape)} accumulated, max abs diff "
                        f"{float((got - source.to(got.dtype)).abs().max()) if got.shape == source.shape else float('nan')})")
            where = (f"slots {int(slots[0])}..{int(slots[-1])}" if slots is not None
                     else "host memory")
            print(
                f"[molmo3] image cache round-trip ok: {n_patches} patches x "
                f"{image_cache.layout.width} values in {where}",
                flush=True,
            )

        # Returned rather than parked on the state: the caller emits it in this very forward's
        # payload, so it never has to survive a step (see `_build_grounding_payload`).
        #
        # One entry per image, each built from that image's own rows: `build_crop_metadata` un-pools
        # against a single grid, so feeding it a request's whole `token_pooling` would mismatch as
        # soon as there are two images.
        token_pooling = image.token_pooling
        image_index = image.image_index
        patch_size = self.config.vit_config.image_patch_size
        metas = []
        for i, (grids, size) in enumerate(zip(image.image_grids, image.original_size)):
            rows = image_index == i
            if int(grids[3]) == 0:  # a video, see `GroundingImageInputs.frame_times`
                frames = int(grids[0])
                times = image.frame_times[rows].reshape(frames, -1)[:, 0]
                metas.append(build_video_crop_metadata(
                    token_pooling[rows], grids[:3].tolist(), size, times, patch_size))
            else:
                # Image rows are padded to the video pooling width; un-pool only the image's own
                image_pool = self.pooling_size[0] * self.pooling_size[1]
                metas.append(build_crop_metadata(
                    token_pooling[rows][:, :image_pool], grids, size, self.pooling_size, patch_size))
        # Global ids, not this chunk's 0-based ones: the client keys metadata by image id, so a
        # later chunk's images must not re-use numbers an earlier chunk already sent.
        base = state.images_absorbed - len(metas)
        return metas, [base + i for i in range(len(metas))]

    @torch.no_grad()
    def compute(
        self,
        state: GroundingState,
        h: torch.Tensor,
        cur_token: int,
    ) -> dict:
        """Grounding logits from one position's hidden state.

        `h` is the pre-`ln_f` row as `[1, d_model]`, not `[d_model]`: vLLM's fused rms_norm kernel
        fails with an `aoti_torch_get_stride` error on a 1-D input.
        """
        cfg = self.config
        point_labels = state.point_labels
        h = self.x_norm(h)[0]
        out = {}

        # Each block below is gated on the token being fed. `resolve_and_record` consumes exactly
        # one output per token, so an ungated `compute` built three of them to be discarded --
        # and the cost is not the flops: each block dense-reads a *different* cached tensor
        # (`patch_k`, `subpatch_k`, `loc_k`), so ungated it touches all of them on every grounding
        # token. That is what would make a CPU-resident cache untenable.
        chosen_patch = int(point_labels[0].clamp(min=0))

        # ── patch logits: query x cached image-token keys, plus the end-of-points class ──
        if cur_token in (cfg.point_patch_id, cfg.center_point_id):
            patch_q = self.patch_q(h)
            eop_logit = None
            if cfg.end_of_points_class == "from_q":
                patch_q, eop_logit = patch_q[..., :-1], patch_q[..., -1]
            if self.patch_rotary is not None:
                # Rotated to the position of the PREVIOUSLY selected patch, which is what makes
                # pointing autoregressive. <|CENTER_PATCH|> never updates column 4.
                rotate_by = state.image_pos_ids[int(point_labels[4].clamp(min=0))]
                patch_q = self.patch_rotary(
                    patch_q[None], rotate_by.view(1), max_len=state.max_image_pos_id)[0]
            patch_logits = (state.patch_k.float() @ patch_q.float()) / math.sqrt(
                state.patch_k.shape[-1])
            patch_logits = torch.where(
                torch.any(state.patch_k_mask, -1), patch_logits, SMALL_VALUE)
            if eop_logit is not None:
                patch_logits = torch.cat([patch_logits, eop_logit[None].float()], 0)
            elif cfg.end_of_points_class == "zero":
                patch_logits = F.pad(patch_logits, [0, 1])
            elif cfg.end_of_points_class is not None:
                raise NotImplementedError(f"end_of_points_class={cfg.end_of_points_class}")
            if not cfg.center_patch_can_be_eop and cur_token == cfg.center_point_id:
                patch_logits[-1] = SMALL_VALUE
            out["patch_logits"] = patch_logits

        # ── subpatch logits: query x the sub-patch keys of the patch chosen last step ──
        if cur_token == cfg.point_subpatch_id:
            subpatch_k = state.row("subpatch_k", chosen_patch)        # [S, s]
            logits = (subpatch_k.float() @ self.subpatch_q(h).float()) / math.sqrt(
                subpatch_k.shape[-1])
            # Image rows carry padding up to the video pooling width, which must never be chosen
            valid = state.row("patch_k_mask", chosen_patch) > 0.5
            out["point_subpatch_logits"] = torch.where(valid, logits, SMALL_VALUE)

        # ── location logits: a plain classifier when patch_locations_as_classifier ──
        if cur_token == cfg.point_loc_id:
            loc_q = self.loc_q(h)
            if cfg.patch_locations_as_classifier:
                out["point_loc_logits"] = loc_q.float()
            else:
                chosen_sub = int(point_labels[1].clamp(min=0))
                loc_k = state.row("loc_k", chosen_patch, chosen_sub)  # [n_locations, l]
                out["point_loc_logits"] = (
                    loc_k.float() @ loc_q.float()) / math.sqrt(loc_k.shape[-1])

        # ── segmentation: a coarse-to-fine sum of three dot products, then one sigmoid ──
        # Only at a mask token: `resolve_and_record` reads `segmentation_scores` under
        # `cur_token == seg_mask_id` and nowhere else, while the two einsums below read `subpatch_k`
        # and `loc_k` in full (~12 MB per request per step at float32). Computing it on every
        # grounding token spends that bandwidth on a result that is discarded.
        if self.mask_q is not None and cur_token == cfg.seg_mask_id:
            tok_q, vit_q, loc_q_seg = torch.split(self.mask_q(h), cfg.point_query_dims, dim=-1)
            if cfg.rotate_segment_q == "to_token":
                rotate_to = state.image_pos_ids[chosen_patch]
                tok_q = self.patch_rotary(
                    tok_q[None], rotate_to.view(1), max_len=state.max_image_pos_id)[0]
            elif cfg.rotate_segment_q:
                raise NotImplementedError(f"rotate_segment_q={cfg.rotate_segment_q}")
            tok_scores = (state.patch_k.float() @ tok_q.float()) / math.sqrt(
                state.patch_k.shape[-1])
            vit_scores = torch.einsum(
                "d,psd->ps", vit_q.float(), state.subpatch_k.float()
            ) / math.sqrt(state.subpatch_k.shape[-1])
            loc_scores = torch.einsum(
                "d,psld->psl", loc_q_seg.float(), state.loc_k.float()
            ) / math.sqrt(state.loc_k.shape[-1])
            scores = tok_scores[:, None, None] + vit_scores[:, :, None] + loc_scores
            if self.mask_affinity is not None:
                scores = self._diffuse(state, scores)
            out["segmentation_scores"] = torch.sigmoid(scores)
        return out

    def _diffuse(self, state: GroundingState, scores: torch.Tensor) -> torch.Tensor:
        """Run mask diffusion image by image, unpacking each image's weights from its rows."""
        meta = decode_ints(state._cached("diffusion_meta"))
        raster_index = decode_ints(state._cached("raster_index"), INDEX_DIGITS)
        blob = state._cached("diffusion_weights")
        grid_h, grid_w = self.vit_grid
        r = int(round(math.sqrt(scores.shape[-1])))
        out = scores.clone()
        for ordinal in torch.unique(meta[:, 0]).tolist():
            rows = meta[:, 0] == ordinal
            n_crops = int(meta[rows][0, 1])
            n = n_crops * len(MASK_EDGES) * grid_h * r * grid_w * r
            weights = blob[rows].reshape(-1)[:n].reshape(
                n_crops, len(MASK_EDGES), grid_h * r, grid_w * r)
            out[rows] = diffuse_scores(
                scores[rows], raster_index[rows], weights, grid_h, self.mask_diffusion_steps)
        return out

    @torch.no_grad()
    def feedback_delta(self, prev: int, point_labels: torch.Tensor, source) -> torch.Tensor | None:
        """The vector to add to the embedding of the token that FOLLOWS a grounding token.

        `prev` is the grounding token, `point_labels` the register as it stood right after that token
        resolved, and `source` anything exposing `row(name, *index)` -- the request's state during
        normal decoding, or a view spanning the store and this step's hand-off columns during a
        replay. Returned as a delta rather than applied, so a batched step can collect one per row
        and add them in one pass.

        Driving normal decoding from a register *snapshot* rather than the live register is exact
        because nothing writes the register between `resolve_and_record` and here: the snapshot and
        the live value are the same tensor's contents. That equivalence is what lets replay reuse
        this function instead of a parallel implementation that could drift from it.
        """
        cfg = self.config
        if prev is None or point_labels is None:
            return None

        # (a) after <|POINT_PATCH|> / <|CENTER_PATCH|>: the connector output of the chosen image
        #     token. Skipped when that patch resolved to end-of-points (label < 1).
        if prev in (cfg.point_patch_id, cfg.center_point_id) and int(point_labels[-1]) >= 1:
            return source.row("image_features", int(point_labels[0]))

        # (b) after <|POINT_SUBPATCH|>: the projected pre-pooling ViT feature of the chosen
        #     sub-patch within the chosen patch.
        if prev == cfg.point_subpatch_id:
            feats = source.row("vit_features", int(point_labels[0]), int(point_labels[1]))
            return self.build_subpatch_embeddings(
                feats.to(self.build_subpatch_embeddings.weight.dtype))

        # (c) after <|POINT_LOC|>, under `embed_location`: a learned embedding of the chosen
        #     within-sub-patch location.
        if prev == cfg.point_loc_id and self.build_location_embeddings is not None:
            return self.build_location_embeddings(point_labels[2].long())

        return None

    @torch.no_grad()
    def note_chunk(
        self,
        state: GroundingState,
        min_image_position: int | None,
    ) -> None:
        """Start a forward for one request: drop the per-step memo, and detect a replayed prefill.

        Detection used to live in `prime`, which runs after the language model. It has to happen
        before anything reads the store, because a preempted request comes back holding a handle
        that still *looks* usable while naming blocks vLLM has reassigned -- and the replay's
        feedback reads the store before the LM. So the order is: notice the replay, drop the handle,
        then let the feedback fall back to this step's hand-off columns.

        Positions are the only signal available. A replayed chunk's token ids are identical to those
        of the first pass, so nothing in the input distinguishes them; but rows accumulate, so a
        chunk whose image rows do not advance past what was already absorbed must be a recomputation
        rather than the next slice. `min_image_position` is the chunk's smallest image-row position,
        None when it has no image rows.
        """
        state.begin_step()
        # Only the comparison lives here. `prime` is what advances `last_image_position`, since it
        # also has to cover a request's first forward, which reaches this function with no state.
        if min_image_position is not None and min_image_position <= state.last_image_position:
            state.restart_accumulation()

    @torch.no_grad()
    def record(self, state: GroundingState, position: int, cur_token: int) -> None:
        """Remember what a fed grounding token resolved to, so a replay can reproduce its feedback.

        Every grounding token gets an entry, including the ones that resolve to nothing -- an
        end-of-points patch and `<|SEG_MASK|>` write no selection at all. Recording those too is what
        makes a missing entry mean "this token was never fed", which is the distinction the replay's
        refusal rests on.
        """
        if cur_token in self.grounding_token_id_set and state.point_labels is not None:
            state.history[int(position)] = (int(cur_token), state.point_labels.clone())

    @torch.no_grad()
    def restore_register(self, state: GroundingState, before: int) -> None:
        """Put the register back to its value just before the token at `before` was fed.

        Needed only on a replayed prefill: `prime` resets the register when it starts accumulating,
        and the pending grounding token's own resolution reads the patch and sub-patch chosen by the
        two tokens before it. Snapshots make this a copy rather than a replay of individual writes,
        so `<|CENTER_PATCH|>` leaving the rotary column alone needs no special case here.
        """
        if not state.history or state.point_labels is None:
            return
        earlier = [p for p in state.history if p < before]
        if not earlier:
            return
        state.point_labels.copy_(state.history[max(earlier)][1])
        patches = [p for p in earlier if state.history[p][0] in self.patch_token_ids]
        state.last_patch_token = state.history[max(patches)][0] if patches else None

    @torch.no_grad()
    def resolve_and_record(self, state: GroundingState, head_out: dict, cur_token: int) -> dict:
        """Resolve this step's selection into the register, and return what it produced.

        Runs during `forward`, not `compute_logits`: every argmax here reads `head_out`, which
        `compute()` just built, and dispatches on the token being *fed* (`input_ids[end - 1]`), which
        forward already has. Only the vocabulary constraints need the LM logits, and those stay in
        `constrain` -- so a triple or mask is emitted by the same step that produced it, with nothing
        buffered across steps.

        A completed triple needs no assembly: the register accumulated the patch two steps ago and
        the sub-patch one step ago (`compute` reads them to build these very logits), so at the
        `<|POINT_LOC|>` step `point_labels[:3]` is already the whole thing.
        """
        cfg = self.config
        point_labels = state.point_labels

        record = {"end_of_points": False, "triple": None, "mask": None, "mask_anchor": None,
                  "forbid_center": False, "no_point": None}
        if cur_token in (cfg.point_patch_id, cfg.center_point_id):
            state.last_patch_token = cur_token
            # Read inside the branch: `compute` only builds `patch_logits` for these two tokens,
            # so hoisting this would both KeyError elsewhere and defeat that gating.
            patch_logits = head_out["patch_logits"]
            n_patches = patch_logits.shape[-1] - 1
            if cur_token == cfg.point_patch_id and state.first_no_point is None:
                # Before the bias below, as transformers reads it
                state.first_no_point = float(torch.softmax(patch_logits.float(), -1)[-1])
                record["no_point"] = state.first_no_point

            # End-of-points bias, applied before the argmax. keep_pointing_bias == 0 means: point iff
            # the total probability of all real patches exceeds `presence_threshold` (default 0.5).
            if cfg.keep_pointing_bias is not None:
                if cfg.keep_pointing_bias == 0:
                    # Native's hybrid rule: once a list has started, later patches stop by argmax
                    later = (getattr(cfg, "continuation_stop_argmax", True)
                             and cur_token == cfg.point_patch_id and state.list_started)
                    if not later:
                        log_probs = F.log_softmax(patch_logits, dim=-1)
                        present = float(torch.exp(torch.logsumexp(log_probs[:-1], dim=-1)))
                        if present > getattr(cfg, "presence_threshold", 0.5):
                            patch_logits[-1] = SMALL_VALUE
                        elif cur_token != cfg.center_point_id:   # a box center never ends a list
                            patch_logits[:-1] = SMALL_VALUE
                else:
                    patch_logits[-1] -= cfg.keep_pointing_bias

            if cur_token == cfg.center_point_id and not cfg.center_patch_can_be_eop:
                ix = int(torch.argmax(patch_logits[:-1]))
            else:
                ix = int(torch.argmax(patch_logits))
            if cur_token == cfg.point_patch_id:
                state.list_started = ix != n_patches
            if ix == n_patches:                       # end of points
                point_labels[:] = 0
                point_labels[-1] = -1
                # As native with `corresponding_points: none`, the next list starts its chain at 0
                record["end_of_points"] = True
            else:
                point_labels[0] = ix
                point_labels[-1] = 1                  # PointLabel.patch
                if cur_token == cfg.point_patch_id:
                    # The rotary source; <|CENTER_PATCH|> deliberately leaves it alone.
                    point_labels[4] = ix
        elif cur_token == cfg.seg_mask_id:
            valid = state.patch_k_mask
            # Image rows are padded to the video pooling width; trim back to the request's own,
            # which is the widest any row actually uses (a request is images or a video, not both)
            width = int(torch.nonzero(valid.any(0)).max()) + 1 if bool(valid.any()) else valid.shape[1]
            record["mask"] = torch.where(
                valid[:, :width, None], head_out["segmentation_scores"][:, :width], -1.0).clone()
            # The patch the preceding <|POINT_PATCH|> chose, as native records it. It is the only
            # record of which image a mask belongs to: a seg anchor has no <|POINT_LOC|> after it, so
            # it never becomes a triple. Without it every mask decodes onto the first image.
            record["mask_anchor"] = int(point_labels[0])
        elif cur_token == cfg.point_subpatch_id:
            point_labels[1] = int(torch.argmax(head_out["point_subpatch_logits"]))
        elif cur_token == cfg.point_loc_id:
            point_labels[2] = int(torch.argmax(head_out["point_loc_logits"]))
            record["triple"] = point_labels[:3].detach().cpu().numpy().copy()
            # Native's forbid_repeated_center_patch: a box has one center, and without this rule
            # box tracks loop on <|CENTER_PATCH|>
            record["forbid_center"] = (getattr(cfg, "forbid_repeated_center_patch", True)
                                       and state.last_patch_token == cfg.center_point_id)
            if os.environ.get("MOLMO3_OMNI_DEBUG") == "1":
                # The top-two gap says whether a location differing from the native model's is a
                # near-tie (numerics in the vision path, which vLLM's kernels shift) or a real
                # disagreement. A location is 1/n_locations of a patch, so a flip is a sub-patch
                # coordinate shift either way -- but only one of the two is benign.
                flat = head_out["point_loc_logits"].reshape(-1).float()
                top2 = torch.topk(flat, min(2, flat.numel())).values
                gap = float(top2[0] - top2[1]) if top2.numel() > 1 else float("inf")
                print(f"[molmo3] loc patch={int(point_labels[0])} sub={int(point_labels[1])} "
                      f"argmax={int(point_labels[2])} top2_gap={gap:.4g} "
                      f"range={float(flat.max()) - float(flat.min()):.4g}", flush=True)
        return record

    @torch.no_grad()
    def constrain(self, cur_token: int, logits: torch.Tensor, end_of_points: bool,
                  forbid_center: bool = False) -> None:
        """Hard-mask the token logits so the next token is legal, in place.

        The half of the old `resolve` that genuinely needs `compute_logits`: it is the only part
        that touches the vocabulary. `end_of_points` comes from `resolve_and_record`, which already
        ran this step.
        """
        cfg = self.config
        grounding_ids = self.grounding_token_ids
        if cur_token in (cfg.point_patch_id, cfg.center_point_id):
            if end_of_points:
                logits[grounding_ids] = SMALL_VALUE
            else:
                keep = logits[grounding_ids].clone()
                logits[:] = SMALL_VALUE
                logits[grounding_ids] = keep
        elif cur_token == cfg.point_subpatch_id:
            logits[cfg.point_loc_id] = 100000
        elif cur_token == cfg.point_loc_id:
            if forbid_center:
                logits[cfg.center_point_id] = SMALL_VALUE
        elif cur_token == cfg.seg_mask_id:
            pass                                      # constrains nothing
        else:
            # These three may only follow a patch token.
            logits[cfg.seg_mask_id] = SMALL_VALUE
            logits[cfg.point_subpatch_id] = SMALL_VALUE
            logits[cfg.point_loc_id] = SMALL_VALUE
