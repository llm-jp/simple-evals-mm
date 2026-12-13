# SPDX-License-Identifier: Apache-2.0
"""The per-image-token grounding cache, held in a vLLM KV cache group.

Molmo3's grounding head reads large per-image-token tensors on every grounding step, and those are
worth putting in vLLM-owned storage for two concrete reasons: the ~27 MB per request is inside the
scheduler's memory accounting instead of growing invisibly with concurrency, and shared blocks are
the only mechanism by which a future prefix-cache hit could inherit an earlier request's primed
rows. The tensors are per-token (one row per image token), which is what the attention-family specs
are built for, so they live in a `HiddenStateCacheSpec` group -- see `Molmo3ImageCache`.

The *sequential* grounding state -- the six-column native register, prev_token, and a few prime-time
scalars -- deliberately lives as plain Python fields on `GroundingState` instead. It is tiny, the
dict entry has to exist anyway for the output couriers, and an earlier revision that held it in a
`MambaSpec` state slot bought no concrete failure-mode improvement while dragging in the whole mamba
metadata dependency chain (MODELS_CONFIG_MAP, SHORT_CONV metadata, state_indices_tensor semantics).
"""

from dataclasses import dataclass

import torch
from torch import nn
from vllm.config import VllmConfig

# Integer data stored in the per-token cache or ridden in the embedding columns must survive the
# model dtype: bf16 is exact only to 256 and fp16 to 2048, while `image_pos_ids` reaches ~3k and
# `token_pooling` (carried in the embedding columns) ~8k. Splitting each value
# into (value // 256, value % 256) keeps every stored number in [-1, 256), exact in any float dtype
# vLLM allows for either channel; floor semantics make -1 round-trip as (-1, 255).
INT_ENCODE_BASE = 256


#: Digits for pooled-patch indices, which index a video's ViT patches: 128 frames at 3x3 pooling
#: reach 93k, past what two digits hold.
INDEX_DIGITS = 3


def encode_ints(values: torch.Tensor, digits: int = 2) -> torch.Tensor:
    """`[..., n]` integer tensor -> `[..., digits * n]` float-safe encoding, most significant first."""
    values = values.long()
    parts = [values // INT_ENCODE_BASE ** (digits - 1)]
    for k in range(digits - 2, -1, -1):
        parts.append((values // INT_ENCODE_BASE ** k) % INT_ENCODE_BASE)
    return torch.stack(parts, dim=-1).reshape(*values.shape[:-1], -1)


def decode_ints(encoded: torch.Tensor, digits: int = 2) -> torch.Tensor:
    """Invert `encode_ints`; accepts the float tensor read back from either channel."""
    groups = encoded.reshape(*encoded.shape[:-1], -1, digits).round().long()
    out = groups[..., 0]
    for k in range(1, digits):
        out = out * INT_ENCODE_BASE + groups[..., k]
    return out


@dataclass(frozen=True)
class ImageCacheLayout:
    """Column ranges of the packed per-image-token grounding vector.

    The head's image-side tensors are all indexed by pooled patch, i.e. one row per image token, so
    they pack into a single per-token vector and live in a per-token cache. Order is fixed and the
    ranges are contiguous, which is what lets a read gather only the columns it needs
    (`pool[:, lo:hi]` is a view; indexing rows on that view copies just those columns).
    """

    pool_size: int          # S, the pooling window (image processor `pooling_size` product)
    d_vit: int              # ViT feature width the head consumes, i.e. `config.subpatch_dim`
    d_model: int
    q: int                  # point_query_dims
    s: int
    l: int
    n_locations: int
    diffusion_width: int = 0
    """Per-row share of an image's mask-diffusion weights; 0 when the model has no diffusion."""

    @property
    def spans(self) -> dict[str, tuple[int, int]]:
        widths = {
            "vit_features": self.pool_size * self.d_vit,
            "image_features": self.d_model,
            "subpatch_k": self.pool_size * self.s,
            "loc_k": self.pool_size * self.n_locations * self.l,
            "patch_k": self.q,
            # Cached so nothing the head reads back lives outside vLLM-owned storage. The mask is
            # 0/1 (exact in any dtype); `image_pos_ids` is stored `encode_ints`-encoded. Note
            # `token_pooling` is deliberately NOT here: the head needs it only at prime time, where
            # the hand-off columns already carry it, so caching it would write rows nothing reads.
            "patch_k_mask": self.pool_size,
            "image_pos_ids": 2,
        }
        if self.diffusion_width:
            # An image's `[n_crops, 8, h, w]` edge weights, flattened and spread over its rows; each
            # sub-patch's raster position within its image; and per row (image ordinal, n_crops).
            # Integers `encode_ints`-encoded, like `image_pos_ids`.
            widths["diffusion_weights"] = self.diffusion_width
            widths["raster_index"] = INDEX_DIGITS * self.pool_size
            widths["diffusion_meta"] = 4
        spans, offset = {}, 0
        for name, width in widths.items():
            spans[name] = (offset, offset + width)
            offset += width
        return spans

    @property
    def width(self) -> int:
        return max(hi for _, hi in self.spans.values())

    def shape_of(self, name: str, num_patches: int) -> tuple[int, ...]:
        return {
            "vit_features": (num_patches, self.pool_size, self.d_vit),
            "image_features": (num_patches, self.d_model),
            "subpatch_k": (num_patches, self.pool_size, self.s),
            "loc_k": (num_patches, self.pool_size, self.n_locations, self.l),
            "patch_k": (num_patches, self.q),
            "patch_k_mask": (num_patches, self.pool_size),
            "image_pos_ids": (num_patches, 2),
            "diffusion_weights": (num_patches, self.diffusion_width),
            "raster_index": (num_patches, INDEX_DIGITS * self.pool_size),
            "diffusion_meta": (num_patches, 4),
        }[name]


class Molmo3ImageCache(nn.Module):
    """Per-image-token grounding features held in their own KV cache group.

    Wraps vLLM's `CacheOnlyAttentionLayer`, which exists for exactly this purpose (it backs
    `extract_hidden_states`): it declares a `HiddenStateCacheSpec`, which `get_kv_cache_groups`
    special-cases into its own group with a block size recomputed so the page matches the common page.
    Arbitrary width is encoded as `num_kv_heads x head_size`, and the pool has no K/V dimension --
    `(num_blocks, block_size, heads, head_size)`.

    Reads and writes are plain scatter/gather against the flat pool at slots captured when the request
    was primed, which is all `basic_cache` in that module does. The `unified_kv_cache_update` /
    `dummy_attention` pair it also offers exists to keep torch.compile from reordering the write
    against the attention op; this model runs eager, and a compiled variant would need that dance.
    """

    # The prime path must capture this step's slot mapping to know where the rows landed.
    needs_slots = True

    def __init__(self, vllm_config: VllmConfig, prefix: str, layout: ImageCacheLayout):
        super().__init__()
        from vllm.model_executor.models.extract_hidden_states import CacheOnlyAttentionLayer

        self.layout = layout
        self.layer = CacheOnlyAttentionLayer(
            num_heads=1, head_size=layout.width, prefix=prefix)

    @property
    def dtype(self) -> torch.dtype:
        return self.layer.kv_cache_torch_dtype

    def pool(self) -> torch.Tensor | None:
        """The pool as `[num_blocks, block_size, width]`, or None before the cache is allocated.

        Deliberately not flattened to `[num_slots, width]`: when this group's page is smaller than
        the common page it is padded up to it, so consecutive blocks are strided apart and that view
        does not exist. Blocks stay a separate dimension and `_index` splits a slot into
        (block, offset) -- see the guard below, because a `flatten` that silently copied would leave
        every write landing in a temporary.
        """
        kv_cache = self.layer.kv_cache
        if kv_cache is None or kv_cache.numel() == 0:
            return None
        pool = kv_cache.flatten(-2, -1)
        assert pool.data_ptr() == kv_cache.data_ptr(), "image cache pool was copied, not viewed"
        return pool

    def _index(self, slots: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Split flat slot indices into (block, offset within block)."""
        block_size = self.layer.kv_cache.shape[1]
        return torch.div(slots, block_size, rounding_mode="floor"), slots % block_size

    def slot_mapping(self) -> torch.Tensor | None:
        """This step's token -> slot mapping for this group, from its own metadata."""
        from vllm.forward_context import get_forward_context

        metadata = get_forward_context().attn_metadata
        if isinstance(metadata, dict):
            metadata = metadata.get(self.layer.layer_name)
        return None if metadata is None else metadata.slot_mapping

    def write(self, slots: torch.Tensor, sources: dict) -> torch.Tensor:
        """Pack the per-field tensors into one row per token and scatter them into `slots`.

        The packing lives here rather than in the caller because it is this backend's requirement:
        a per-token cache stores one contiguous row per position. Each field is cast to the pool
        dtype *before* the concat, so the widest field's dtype cannot promote the rest into an
        fp32 temporary that is immediately narrowed again.
        """
        pool = self.pool()
        assert pool is not None, "image cache written before allocation"
        num_patches = slots.shape[0]
        packed = torch.cat(
            [t.reshape(num_patches, -1).to(pool.dtype) for t in sources.values()], dim=-1)
        block, offset = self._index(slots)
        pool[block, offset] = packed
        return slots  # the handle: where to read these rows back from

    def append(self, handle: torch.Tensor | None, slots: torch.Tensor, sources: dict):
        """Add rows to an existing handle, for a request whose images arrive over several chunks.

        The rows already live at their own KV positions, so this is just the write plus a longer
        handle -- there is nothing to move and nothing to reserve. `read` gathers by slot and needs
        no change.
        """
        written = self.write(slots, sources)
        return written if handle is None else torch.cat([handle, written])

    def read(self, slots: torch.Tensor, name: str) -> torch.Tensor:
        """Gather one packed tensor back, in the shape the head expects.

        Slicing the columns first keeps the gather to just this tensor's width rather than the whole
        packed row.
        """
        pool = self.pool()
        assert pool is not None, "image cache read before allocation"
        lo, hi = self.layout.spans[name]
        block, offset = self._index(slots)
        rows = pool[:, :, lo:hi][block, offset]
        return rows.view(self.layout.shape_of(name, slots.shape[0]))

    def read_row(self, slots: torch.Tensor, name: str, index: tuple) -> torch.Tensor:
        """One element of a cached tensor. Gathers the whole thing first, which is what this
        backend has always done -- the pool is already on the GPU, so there is nothing to save."""
        return self.read(slots, name)[index]


class Molmo3CpuImageStore(nn.Module):
    """The same per-image-token features, held in host memory instead of a KV cache group.

    The head's access pattern is sparse: `patch_k` is searched in full at PATCH and MASK, but
    `subpatch_k` / `loc_k` are single rows except at MASK, and the two feature tensors are only ever
    single rows. So most steps move a few KB, and nothing is resident on the GPU.

    Stored per field rather than as one packed row per token -- structure-of-arrays. The KV cache
    forced the packed layout, and under it every bulk read would be strided by the full row width;
    here each field is contiguous, which is what lets a bulk fetch run at pinned-transfer speed.

    Holding this in host memory is also what keeps it out of `gpu_memory_utilization`'s budget: the
    startup profile never sees grounding state (a profile run carries no requests), so GPU memory
    held here would be invisible to the sizing of the KV pool and would OOM under load rather than
    in testing.
    """

    def __init__(self, layout: ImageCacheLayout):
        super().__init__()
        self.layout = layout

    # The prime path asks whether it must capture this step's slot mapping; nothing to capture here.
    needs_slots = False

    def write(self, slots, sources: dict) -> dict:
        """Copy each field to host memory as its own contiguous tensor. Returns the handle.

        Deliberately *not* the packed row the KV backend uses. Packing first and splitting on the
        host was measured at 17.6 ms of transfer plus 61.6 ms of host work per request: slicing
        columns out of a `[P, width]` tensor is a strided gather that touches a short run and then
        jumps a full row, so it runs at a fraction of memcpy speed. Copying each field separately
        is contiguous on both sides and skips that step entirely.

        It also keeps each field's own dtype. `torch.cat` promotes to the widest input, and two
        small index-valued fields are float32, so packing doubled the bytes of every large field
        for the sake of six columns.
        """
        device = next(iter(sources.values())).device
        handle = {"__device__": device}
        for name, tensor in sources.items():
            # Non-blocking, so the copy queues behind the step's work instead of stalling it. A
            # non-blocking device-to-host copy lands in pinned memory from torch's caching host
            # allocator, so there is no `cudaHostAlloc` per call. The host tensor is not valid
            # until the copy runs: `read` is stream-ordered after it, and host-side reads wait on
            # the event below.
            handle[name] = tensor.contiguous().to("cpu", non_blocking=True)
        if device.type == "cuda":
            handle["__ready__"] = torch.cuda.Event()
            handle["__ready__"].record()
        return handle

    @staticmethod
    def _wait(handle: dict) -> None:
        ready = handle.get("__ready__")
        if ready is not None:
            ready.synchronize()

    def append(self, handle: dict | None, slots, sources: dict) -> dict:
        """Add rows to an existing handle, concatenating whole per-chunk tensors per field.

        Concatenating chunks rather than filling a preallocated host buffer row by row keeps the
        one-contiguous-copy-per-field shape `write` exists for: a strided host-side gather measured
        slower than the transfer itself.
        """
        fresh = self.write(slots, sources)
        if handle is None:
            return fresh
        # The concatenation reads host memory, so the copies just queued must land first. Only a
        # request whose images span several prefill chunks gets here.
        self._wait(fresh)
        merged = {"__device__": fresh["__device__"]}
        for name, tensor in fresh.items():
            if name.startswith("__"):
                continue
            merged[name] = torch.cat([handle[name], tensor], dim=0)
        return merged

    def read(self, handle: dict, name: str) -> torch.Tensor:
        # Stream-ordered after the write's copy, so no host wait is needed
        return handle[name].to(handle["__device__"], non_blocking=True)

    def read_row(self, handle: dict, name: str, index: tuple) -> torch.Tensor:
        """Just the requested element -- the point of this backend."""
        self._wait(handle)  # indexing reads host memory
        return handle[name][index].to(handle["__device__"], non_blocking=True)
