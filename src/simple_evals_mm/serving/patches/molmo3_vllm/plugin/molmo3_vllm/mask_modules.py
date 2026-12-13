"""The parts of the Molmo3 mask head that let a location see beyond its own patch.

`SubpatchConv` mixes each ViT patch with its neighbours before the subpatch keys are read off it;
`MaskAffinity` and `diffuse_mask` couple neighbouring location decisions after the logits exist.
Both are zero-initialised, so a checkpoint trained without them keeps its behaviour.
"""
import math

import torch
import torch.nn.functional as F
from torch import nn
from torch.nn import init


class SubpatchConv(nn.Module):
    """Mixes each ViT patch with its neighbours before the subpatch keys are read off it.

    The key head is otherwise 1x1: every `patch_location**2` location inside a patch comes from
    that one patch's feature, so where a boundary falls inside a patch has to be linearly
    decodable from a single vector. Runs on the ViT raster, before pooling gathers it out of
    raster order, and its output is added to the per-patch features as a residual.
    """

    def __init__(self, in_dim, out_dim, kernel, device=None):
        super().__init__()
        self.proj = nn.Conv2d(in_dim, out_dim, 1, device=device)
        self.conv = nn.Conv2d(out_dim, out_dim, kernel, padding=kernel // 2, device=device)

    def reset_parameters(self):
        init.normal_(self.proj.weight, 0, 0.02)
        init.zeros_(self.proj.bias)
        # Zero so the branch starts as an exact no-op and a checkpoint keeps its behaviour
        init.zeros_(self.conv.weight)
        init.zeros_(self.conv.bias)

    def forward(self, features, grid_h, grid_w):
        """`[batch, n_crops*grid_h*grid_w, in_dim]` -> `[batch, same, out_dim]`, crop by crop."""
        batch, n_patches, dim = features.shape
        per_crop = grid_h * grid_w
        assert n_patches % per_crop == 0, (
            f"{n_patches} ViT patches is not a whole number of {grid_h}x{grid_w} crops")
        x = features.reshape(batch * (n_patches // per_crop), grid_h, grid_w, dim)
        x = self.conv(F.gelu(self.proj(x.permute(0, 3, 1, 2))))
        return x.permute(0, 2, 3, 1).reshape(batch, n_patches, -1)


MASK_EDGES = ((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1))
"""The eight neighbours a mask location is coupled to."""


def diffuse_mask(mask, weights, steps, owned=None):
    """Couple neighbouring mask decisions: `m <- m + sum_j w_j (m_j - m)`, `steps` times.

    `mask` is `[n, n_masks, h, w]` logits and `weights` `[n, 8, h, w]` edge strengths. Written as
    a Laplacian rather than a transition matrix so zero weights are an exact no-op while still
    receiving gradient -- `d/dw_j` is `m_j - m`, which is not zero. Parameter-free on purpose:
    the weights come from `MaskAffinity`, and keeping this out of a module means there is no
    sharded state to unshard.

    `owned` is an optional `[n, 1, h, w]`, 1 where a pooled token owns the location. Edges into
    unowned locations are cut and unowned locations are left unchanged.
    """
    h, w = mask.shape[-2:]
    # Bound the edges so |w| sums to at most 1. tanh(0)=0 keeps the zero-init no-op, and allowing
    # w<0 leaves room to sharpen as well as smooth -- which does mean this is not a convex
    # combination and not formally non-expansive (worst case is ~3x per step). Use sigmoid
    # instead of tanh for a hard guarantee, at the cost of smoothing only.
    bounded = torch.tanh(weights) / len(MASK_EDGES)
    if owned is not None:
        # Out-of-bounds counts as unowned
        owned_padded = F.pad(owned, (1, 1, 1, 1))
    for _ in range(steps):
        # Replicate padding makes every out-of-bounds neighbour equal to the centre, so a border
        # location simply has fewer live edges instead of wrapping to the far side
        padded = F.pad(mask, (1, 1, 1, 1), mode="replicate")
        delta = torch.zeros_like(mask)
        for i, (dy, dx) in enumerate(MASK_EDGES):
            shifted = padded[..., 1 + dy:1 + dy + h, 1 + dx:1 + dx + w]
            edge = bounded[:, i:i + 1]
            if owned is not None:
                edge = edge * owned_padded[..., 1 + dy:1 + dy + h, 1 + dx:1 + dx + w]
            delta = delta + edge * (shifted - mask)
        mask = mask + (delta if owned is None else delta * owned)
    return mask


class MaskAffinity(nn.Module):
    """Per-location edge weights for `diffuse_mask`, predicted from the image alone.

    The mask head scores every location independently, so no feature can express "take this one
    only if that one is taken" -- that is a claim about the joint, and independent sigmoids have
    none. These weights supply the coupling. They do not depend on the query, so one set serves
    every mask on the image and they are computed once.

    Everything parameterised lives here and is reached only through `forward`: FSDP unshards a
    module's parameters in its forward pre-hook, so entering a sharded module by any other method
    hands you sharded DTensors against plain activations.
    """

    def __init__(self, in_dim, n_locations, device=None):
        super().__init__()
        self.upscale = int(round(math.sqrt(n_locations)))
        assert self.upscale ** 2 == n_locations, "diffusion assumes a square location grid"
        self.conv = nn.Conv2d(
            in_dim, len(MASK_EDGES) * n_locations, 3, padding=1, device=device)

    def reset_parameters(self):
        # Zero so the mask is untouched until trained, and a checkpoint keeps its behaviour
        init.zeros_(self.conv.weight)
        init.zeros_(self.conv.bias)

    def forward(self, features, grid_h, grid_w):
        """`[batch, n_crops*grid, dim]` -> `[batch*n_crops, 8, grid_h*r, grid_w*r]`."""
        batch, n_patches, dim = features.shape
        per_crop = grid_h * grid_w
        assert n_patches % per_crop == 0
        x = features.reshape(batch * (n_patches // per_crop), grid_h, grid_w, dim)
        return F.pixel_shuffle(self.conv(x.permute(0, 3, 1, 2)), self.upscale)
