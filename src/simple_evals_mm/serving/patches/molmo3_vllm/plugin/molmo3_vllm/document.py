# SPDX-License-Identifier: Apache-2.0
"""Molmo3 grounding as the JSON documents the server returns, decoded with transformers' processor.

transformers' `Molmo3Processor` locates the points, masks and 3D boxes of each grounding tag. A
document adds what clients read beyond that: the text with each tag replaced by a numbered marker
(`<points id="1">label</points>`), the tag in extended tokens, normalized coordinates, masks as COCO
RLE, 3D box centers lifted with the camera, and the answer's confidence.
"""
import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
import torch

N_PATCH_EXT = 32768  # `<|PATCH_32768|>` is the extended format's end-of-points marker

POINT_PATCH, POINT_SUBPATCH, POINT_LOC = "<|POINT_PATCH|>", "<|POINT_SUBPATCH|>", "<|POINT_LOC|>"
SEG_MASK, CENTER_PATCH = "<|SEG_MASK|>", "<|CENTER_PATCH|>"
STANDARD_TOKEN_RE = re.compile(r"(<\|(?:POINT_PATCH|POINT_SUBPATCH|POINT_LOC|SEG_MASK|CENTER_PATCH)\|>)")
# A predicted camera, `<camera hfov=.. vfov=../>` per image, or the older `<intr vals="1 h v">`
CAMERA_TAG_RE = re.compile(r"<camera\s+hfov=(-?[\d.]+)\s+vfov=(-?[\d.]+)\s*/?>")
INTR_TAG_RE = re.compile(r'<intr .*?vals="([^"]*)"/?>')
INTR_RECORD_SEP_RE = re.compile(r"[;\t:,]")
MARKER_RE = re.compile(r'<(points|points3d|pointsn|tracks|seg|box3d|dopoints) id="(\d+)">(.*?)</\1>', re.DOTALL)

# Fields and defaults of each element type, in order
ELEMENT_FIELDS = {
    "points": dict(coordinates=None, label=None, confidence=None, ordered=False),
    "video_points": dict(coordinates=None, label=None, confidence=None),
    "points_3d": dict(coordinates=None, label=None, confidence=None),
    "points_normal": dict(coordinates=None, label=None, confidence=None, flags=None),
    "video_tracks": dict(coordinates=None, label=None, confidence=None),
    "segmentation": dict(masks=None, label=None, mm_ids=None, confidence=None),
    "bounding_boxes_3d": dict(coordinates=None, label=None, K=None, confidence=None),
}
# One box of a `bounding_boxes_3d` element, before its `_norm` companions
BOX3D_FIELDS = dict(mm_ix=0, center=None, size=None, rotation=None, time=None, object_id=None, bbox_2d=None,
                    reference_point_2d=None, center_2d=None, depth=None, mask_2d=None)
COORDINATE_FIELDS = {
    "points": ("mm_ix", "x", "y"),
    "video_points": ("mm_ix", "time", "x", "y"),
    "points_3d": ("mm_ix", "x", "y", "depth"),
    "points_normal": ("mm_ix", "x", "y", "nx", "ny", "nz"),
    "video_tracks": ("mm_ix", "object_id", "time", "x", "y"),
}
TAG_NAMES = {"points": "points", "points_3d": "points3d", "points_normal": "pointsn",
             "video_points": "points", "video_tracks": "tracks", "segmentation": "seg",
             "bounding_boxes_3d": "box3d"}


@lru_cache(maxsize=4)
def load_processor(path: str, uint8_resize: bool = False):
    """transformers' `Molmo3Processor` for a checkpoint; with `uint8_resize`, its image and video
    processors resize uint8 images with torchvision's uint8 kernel (see `_patch_uint8_resize`)."""
    from transformers import AutoProcessor
    processor = AutoProcessor.from_pretrained(path)
    if uint8_resize:
        _patch_uint8_resize()
        processor.image_processor.uint8_resize = True
        processor.video_processor.uint8_resize = True
    return processor


@lru_cache(maxsize=1)
def _patch_uint8_resize() -> None:
    """Give transformers' Molmo2 image and Molmo3 video processors the `uint8_resize` setting of
    transformers' main branch, for releases without it.

    They resize a uint8 image as `image.float()`, as Molmo3 was trained, which is several times
    slower on a CPU than torchvision's uint8 kernel; with `uint8_resize` set on the processor, they
    use that kernel instead, and pixel values can differ by one level. Every other processor runs
    the original code.
    """
    from transformers.image_utils import SizeDict
    from transformers.models.molmo2 import image_processing_molmo2
    from transformers.models.molmo3 import video_processing_molmo3

    if "uint8_resize" in getattr(image_processing_molmo2.Molmo2ImageProcessorKwargs, "__annotations__", {}):
        return   # this release has it, and reads it off the processor

    def patched(original):
        def resize_and_normalize_image(backend, image, output_size, resample, do_rescale, rescale_factor,
                                       do_normalize, image_mean, image_std):
            if image.dtype.is_floating_point or not getattr(backend, "uint8_resize", False):
                return original(backend, image, output_size, resample, do_rescale=do_rescale,
                                rescale_factor=rescale_factor, do_normalize=do_normalize, image_mean=image_mean,
                                image_std=image_std)
            resized = backend.resize(image, size=SizeDict(height=output_size[0], width=output_size[1]),
                                     resample=resample, antialias=False)
            return backend.rescale_and_normalize(resized, do_rescale, rescale_factor, do_normalize, image_mean,
                                                 image_std)
        return resize_and_normalize_image

    for module in (image_processing_molmo2, video_processing_molmo3):
        module.resize_and_normalize_image = patched(module.resize_and_normalize_image)


@dataclass
class Layout:
    """Where a request's grounding indices point: transformers' `visuals` of its images or video,
    and each one's `{"size": (width, height)}` (plus `timestamps` for a video)."""
    visuals: list
    metadata: list

    @property
    def is_video(self) -> bool:
        return "timestamps" in self.metadata[0]


@lru_cache(maxsize=256)
def _image_inputs(processor, width: int, height: int, max_crops: int) -> dict:
    """One image's grid, crop count, token pooling and patch positions, as the processor lays out
    an image of that size; the pixels do not matter, so it reads a blank one."""
    blank = np.zeros((height, width, 3), dtype=np.uint8)
    out = processor(text=processor.image_token, images=[blank], max_crops=max_crops, return_tensors="pt")
    return {k: out[k] for k in ("image_grids", "image_num_crops", "image_token_pooling", "image_position_ids")}


@lru_cache(maxsize=4)
def _frame_inputs(processor) -> dict:
    """One video frame's token pooling and patch positions; every frame has the same."""
    from transformers.video_utils import VideoMetadata
    size = processor.video_processor.size
    blank = np.zeros((1, size.height, size.width, 3), dtype=np.uint8)
    out = processor(text=processor.video_token, videos=[blank], do_sample_frames=False, return_tensors="pt",
                    video_metadata=[VideoMetadata(total_num_frames=1, fps=1.0, frames_indices=[0])])
    return {k: out[k] for k in ("image_grids", "image_token_pooling", "image_position_ids")}


def image_num_tokens(processor, width: int, height: int, max_crops: int) -> int:
    """The pooled tokens of an image of that size."""
    (low_h, low_w, h, w), _ = processor.image_processor.get_image_grid_and_crops(
        height, width, {"max_crops": max_crops})
    return low_h * low_w + h * w


def image_layout(processor, sizes, max_crops: int) -> Layout:
    """The layout of images of these `(width, height)` sizes."""
    parts = [_image_inputs(processor, int(w), int(h), max_crops) for w, h in sizes]
    inputs = {k: torch.cat([p[k] for p in parts]) for k in parts[0]}
    return _layout(processor, inputs, [dict(size=(int(w), int(h))) for w, h in sizes])


def video_layout(processor, size, timestamps) -> Layout:
    """The layout of a video of this `(width, height)` with frames at these times (seconds)."""
    from transformers.video_utils import VideoMetadata
    frame = _frame_inputs(processor)
    n = len(timestamps)
    pooling, positions = frame["image_token_pooling"], frame["image_position_ids"]
    per_frame = positions.shape[1]
    tiled_pooling = torch.cat([torch.where(pooling >= 0, pooling + i * per_frame, pooling) for i in range(n)])
    tiled_positions = positions.repeat(n, 1, 1)
    tiled_positions[..., 0] = torch.arange(n)[:, None]
    rows, cols = frame["image_grids"][0, :2].tolist()
    inputs = dict(image_grids=torch.tensor([[n * rows, cols, 0, 0]]), image_num_crops=torch.tensor([n]),
                  image_token_pooling=tiled_pooling, image_position_ids=tiled_positions)
    # At fps 1, a frame's index is its time
    metadata = VideoMetadata(total_num_frames=n, fps=1.0, frames_indices=[float(t) for t in timestamps])
    times = np.asarray(timestamps, dtype=np.float64)
    return _layout(processor, inputs, [dict(size=tuple(int(v) for v in size), timestamps=times)], [metadata])


def _layout(processor, inputs, metadata, video_metadata=None) -> Layout:
    grids = inputs["image_grids"]
    n_tokens = int((grids[:, 0] * grids[:, 1] + grids[:, 2] * grids[:, 3]).sum())
    # `_get_visuals` splits the visuals between prompts by their image tokens
    inputs = dict(inputs, input_ids=[[processor.tokenizer.image_patch_token_id] * n_tokens])
    sizes = [(m["size"][1], m["size"][0]) for m in metadata]
    return Layout(processor._get_visuals(inputs, sizes, video_metadata)[0], metadata)


def layout_from_crops(crops) -> Layout:
    """The layout of a completion's images or video, from the crop metadata the engine reported.

    Each crop's `vit_patch_mapping` places its ViT patches on the patch grid and `token_pooling`
    says which patches each pooled token reads, which is all transformers' `visuals` hold; so this
    builds them directly rather than running the processor again.
    """
    visuals, metadata, offset = [], [], 0
    for index, crop in enumerate(crops):
        mapping = torch.as_tensor(np.asarray(crop["vit_patch_mapping"]), dtype=torch.long)
        pooling = torch.as_tensor(np.asarray(crop["token_pooling"]), dtype=torch.long)
        is_video = "timestamps" in crop
        grid = mapping.reshape(-1, *mapping.shape[-2:])  # (frames, rows, cols)

        # Invert the mapping: the (frame, row, col) of each patch index, -1 for patches off the grid
        # (an image's low-resolution crop) and for padding
        on_grid = grid >= 0
        base = int(grid[on_grid].min())
        where = torch.full((int(grid.max()) - base + 1, 3), -1, dtype=torch.long)
        where[grid[on_grid] - base] = torch.stack(torch.nonzero(on_grid, as_tuple=True), dim=-1)
        relative = pooling - base
        found = (pooling >= 0) & (relative >= 0) & (relative < len(where))
        positions = torch.full((*pooling.shape, 3), -1, dtype=torch.long)
        positions[found] = where[relative[found]]

        width, height = (int(v) for v in crop["image_size"])
        timestamps = [float(t) for t in crop["timestamps"]] if is_video else None
        visuals.append(dict(offset=offset, positions=positions, grid_size=list(grid.shape[1:]),
                            size=(height, width), timestamps=timestamps,
                            image_index=None if is_video else index))
        metadata.append(dict(size=(width, height), timestamps=np.asarray(timestamps, dtype=np.float64))
                        if is_video else dict(size=(width, height)))
        offset += len(pooling)
    return Layout(visuals, metadata)


def layout_from_inputs(processor, inputs, sizes, video_metadata=None) -> Layout:
    """The layout of one prompt's images or video from its processor outputs, for decoding a
    transformers generation. `sizes` is the `(width, height)` of each image or of the video, and
    `video_metadata` what the processor returns with `return_metadata=True`."""
    is_video = video_metadata is not None
    hw = [(int(h), int(w)) for w, h in sizes]
    visuals = processor._get_visuals(inputs, hw, video_metadata)[0]
    metadata = [dict(size=(int(w), int(h))) for w, h in sizes]
    if is_video:
        metadata[0]["timestamps"] = np.asarray(visuals[0]["timestamps"], dtype=np.float64)
    return Layout(visuals, metadata)


# ── decoding ──

def decode_text(processor, text: str, layout: Layout | None, point_ids=(), mask_anchors=(), mask_scores=(),
                no_point: float | None = None, mask_threshold: float = 0.5, intrinsics=None) -> dict:
    """A generated answer as a document: `{"text", "multi_modal", "type": "text"}`.

    `point_ids` are the `(patch, subpatch, location)` of the answer's points, `mask_anchors` and
    `mask_scores` its masks', and `no_point` the end-of-points probability at its first patch choice.
    A 3D box's center is lifted into camera coordinates with `intrinsics` (a 3x3 `K` or an
    `(hfov, vfov)` pair in degrees, for all images or one per image), or else with the `<camera>`
    the model predicted for its image.

    The document never holds a standard grounding token (`<|POINT_PATCH|>`, ...): a client sends it
    back in later turns, and those tokens cannot be replayed. So a tag that does not decode to an
    element whose `text` is all extended tokens -- a malformed or unsupported tag, or one with no
    image to ground in -- is replaced by its label.
    """
    fovs = camera_fovs(text)
    camera = [] if not any(fovs) else [dict(type="camera_intrinsics", label=None, coordinates=[
        dict(mm_ix=i, hfov=fov[0], vfov=fov[1]) for i, fov in enumerate(fovs) if fov is not None])]

    triples = [tuple(int(v) for v in t[:3]) for t in point_ids]
    anchors = [int(a) for a in mask_anchors]
    masks = list(mask_scores)
    camera_Ks = None
    if layout is not None:
        if intrinsics is None and any(fovs):
            intrinsics = [fovs[i] if i < len(fovs) else None for i in range(len(layout.metadata))]
        camera_Ks = camera_matrices(intrinsics, layout.metadata)

    # As transformers' `_decode_answer`, a tag at a time, so each element keeps its tag
    tags = sorted((m for p in processor.grounding_tag_patterns for m in p.finditer(text)), key=lambda m: m.start())
    parts, elements, on, current = [], [], 0, ""
    for tag in tags:
        if tag.start() < on:
            continue
        name, coords, label = tag.group(1), tag.group(2), tag.group(3) or None
        p0, m0 = text.count(POINT_LOC, 0, tag.start()), text.count(SEG_MASK, 0, tag.start())
        span_triples = triples[p0:p0 + coords.count(POINT_LOC)]
        span_anchors = anchors[m0:m0 + coords.count(SEG_MASK)]
        element = None
        if layout is not None and processor.grounding_tag_types[name] != (None, None):
            element = _decode_clean(processor, name, coords, label, tag.group(0), span_triples, span_anchors,
                                    masks[m0:m0 + len(span_anchors)], layout, camera_Ks, mask_threshold)
        current += text[on:tag.start()]
        on = tag.end()
        if element is None:
            current += label or ""
            continue
        parts.append(current)
        current = ""
        elements.append(element)
    parts.append(current + text[on:])
    # Any left outside a tag the parser matched, e.g. after a malformed one
    parts = [STANDARD_TOKEN_RE.sub("", part) for part in parts]

    out = [parts[0]]
    for number, (element, tail) in enumerate(zip(elements, parts[1:]), start=1):
        element_text = element.pop("text")
        element["grounding_id"] = number
        element["text"] = element_text
        tag_name = TAG_NAMES[element["type"]]
        out.append(f'<{tag_name} id="{number}">{element.get("label") or ""}</{tag_name}>')
        out.append(tail)
    # The first patch choice decides whether the answer grounds anything, so its complement is the
    # first element's confidence
    if elements and no_point is not None:
        elements[0]["confidence"] = 1.0 - float(no_point)
    return dict(text="".join(out), multi_modal=elements + camera, type="text")


def _decode_clean(processor, name, coords, label, tag_text, triples, anchors, masks, layout, camera_Ks,
                  mask_threshold) -> dict | None:
    """One tag's element with its `text`, or None unless it decodes and its `text` names every
    selection with extended tokens."""
    kind = "box3d" if name == "tracks" and CENTER_PATCH in coords else name
    try:
        if coords.strip() in (POINT_PATCH, CENTER_PATCH):
            element = _empty_element(kind, name, label, layout)
        else:
            element = _decode_tag(processor, kind, name, coords, label, triples, anchors, masks, layout,
                                  camera_Ks, mask_threshold)
        if element is not None:
            element["text"] = extended_tag(tag_text, triples, anchors)
    except (ValueError, IndexError, KeyError, RuntimeError):
        return None   # malformed: more location tokens than points, a stray token, ...
    if element is None or STANDARD_TOKEN_RE.search(element["text"]):
        return None
    return element


def _decode_tag(processor, kind, name, coords, label, triples, anchors, masks, layout, camera_Ks,
                mask_threshold) -> dict | None:
    """One tag's element, decoded by transformers and converted to the document's format."""
    visuals = layout.visuals
    if kind == "seg":
        decoded = processor._decode_masks(masks, anchors, visuals, mask_threshold)
    elif kind == "box3d":
        # Centers are lifted below, with the request's intrinsics
        decoded = processor._decode_boxes(coords, triples, visuals, [])
    else:
        decoded = processor._decode_points(kind, coords, triples, visuals)
    if len(decoded) != 1:
        return None
    native = decoded[0]
    native_type = processor.grounding_tag_types[kind]["timestamps" in native]
    if native_type is None:
        return None
    return _convert(native, native_type, label, layout.metadata, camera_Ks, is_track=name == "tracks")


def _convert(element, kind, label, metadata, camera_Ks, is_track: bool) -> dict:
    """A transformers element as a document element."""
    points = element["points"].tolist() if "points" in element else []
    if kind in ("points", "trace"):
        images = element["image_index"].tolist()
        return make_element("points", metadata, label=label, ordered=kind == "trace",
                            coordinates=[(i, x, y) for i, (x, y) in zip(images, points)])
    if kind == "video_points":
        times = element["timestamps"].tolist()
        return make_element("video_points", metadata, label=label,
                            coordinates=[(0, t, x, y) for t, (x, y) in zip(times, points)])
    if kind == "video_tracks":
        times, ids = element["timestamps"].tolist(), element["object_ids"].tolist()
        return make_element("video_tracks", metadata, label=label,
                            coordinates=[(0, o, t, x, y) for o, t, (x, y) in zip(ids, times, points)])
    if kind == "points_3d":
        images, depths = element["image_index"].tolist(), element["depth"].tolist()
        # An unmeasurable depth is NaN in transformers, -1 in the document
        return make_element("points_3d", metadata, label=label, coordinates=[
            (i, x, y, -1.0 if math.isnan(d) else d) for i, (x, y), d in zip(images, points, depths)])
    if kind == "points_normal":
        images = element["image_index"].tolist()
        normals = [[_float(v) for v in normal] for normal in element["normals"].tolist()]
        return make_element("points_normal", metadata, label=label, flags=element["flags"].tolist(),
                            coordinates=[(i, x, y, *n) for i, (x, y), n in zip(images, points, normals)])
    if kind == "segmentation":
        images = element["image_index"].tolist()
        return make_element("segmentation", metadata, label=label,
                            masks=[mask_to_rle(mask.cpu().numpy()) for mask in element["masks"]],
                            mm_ids=None if len(metadata) == 1 else images)
    if kind in ("boxes_3d", "video_boxes_3d"):
        return _convert_boxes(element, label, metadata, camera_Ks, is_track)
    raise ValueError(f"unknown grounding element type {kind!r}")


def _convert_boxes(element, label, metadata, camera_Ks, is_track: bool) -> dict:
    is_video = "timestamps" in element
    n = len(element["points"])
    images = [0] * n if is_video else element["image_index"].tolist()
    boxes, box_K = [], None
    for i in range(n):
        x, y = element["points"][i].tolist()
        depth = float(element["depth"][i])
        reference = [_float(v) for v in element["reference_points"][i].tolist()]
        K = camera_Ks[images[i]] if images[i] < len(camera_Ks) else None
        center = None
        if K is not None:
            center = [depth * (x - K[0][2]) / K[0][0], depth * (y - K[1][2]) / K[1][1], depth]
            box_K = K
        # Only a track of boxes has ids; transformers gives -1 for a box without one
        object_id = int(element["object_ids"][i]) if is_track and "object_ids" in element else -1
        box = dict(BOX3D_FIELDS, mm_ix=images[i], center=center, size=element["sizes"][i].tolist(),
                   rotation=element["rotations"][i].tolist(),
                   time=float(element["timestamps"][i]) if is_video else None,
                   object_id=None if object_id < 0 else object_id,
                   reference_point_2d=None if reference[0] is None else reference,
                   center_2d=[x, y], depth=depth)
        w, h = metadata[images[i]]["size"]
        for key in ("center_2d", "reference_point_2d", "bbox_2d"):
            box[f"{key}_norm"] = None if box[key] is None else [
                v / (w if j % 2 == 0 else h) for j, v in enumerate(box[key])]
        boxes.append(box)
    return make_element("bounding_boxes_3d", metadata, coordinates=boxes, label=label, K=box_K)


def _empty_element(kind, name, label, layout) -> dict | None:
    """A "found none" tag, whose coords are only the end-of-points token, as an element with no
    coordinates, so its text can be sent back in a later turn."""
    metadata = layout.metadata
    if kind == "box3d":
        return make_element("bounding_boxes_3d", metadata, label=label, coordinates=[])
    if kind == "tracks":
        return make_element("video_tracks", metadata, label=label, coordinates=[])
    if kind == "seg":
        return make_element("segmentation", metadata, label=label, masks=[])
    if kind == "points3d":
        return make_element("points_3d", metadata, label=label, coordinates=[])
    if kind == "pointsn":
        return make_element("points_normal", metadata, label=label, coordinates=[], flags=[])
    if kind in ("points", "trace"):
        if layout.is_video:
            return make_element("video_points", metadata, label=label, coordinates=[])
        return make_element("points", metadata, label=label, coordinates=[], ordered=name == "trace")
    return None


def make_element(kind, metadata, **values) -> dict:
    """An element of `kind`, its coordinates named and given normalized companions."""
    element = dict(ELEMENT_FIELDS[kind], **values)
    if kind in COORDINATE_FIELDS:
        keys = COORDINATE_FIELDS[kind]
        named = []
        for coord in element["coordinates"]:
            c = dict(zip(keys, coord))
            w, h = metadata[c["mm_ix"]]["size"] if c["mm_ix"] < len(metadata) else (None, None)
            for key in keys:
                size = {"x": w, "y": h}.get(key[0])
                if key[0] in "xy":
                    c[f"{key}_norm"] = None if size is None or c[key] is None else c[key] / size
            named.append(c)
        element["coordinates"] = named
    element["type"] = kind
    return element


def _float(value):
    """A value as a float, None for NaN."""
    value = float(value)
    return None if math.isnan(value) else value


def camera_fovs(text) -> list:
    """`(hfov, vfov)` per predicted camera in `text`, in order; None for an invalid one."""
    def pair(h, v):
        try:
            h, v = float(h), float(v)
        except ValueError:   # a malformed number, e.g. `1.2.3`
            return None
        return (h, v) if 0 < h < 180 and 0 < v < 180 else None

    found = [pair(h, v) for h, v in CAMERA_TAG_RE.findall(text)]
    if not found and (m := INTR_TAG_RE.search(text)):
        for record in INTR_RECORD_SEP_RE.split(m.group(1)):
            toks = record.split()
            if len(toks) == 3 and toks[0].isdigit():
                found.append(pair(toks[1], toks[2]))
    return found


def camera_matrices(intrinsics, metadata) -> list:
    """A 3x3 `K` (as lists) or None per image, from a K or (hfov, vfov) for all or per image."""
    def shape(value):
        try:
            return np.shape(value)
        except ValueError:   # a per-image list mixing None and values
            return None

    if intrinsics is None:
        return [None] * len(metadata)
    if shape(intrinsics) in ((3, 3), (2,)):
        intrinsics = [intrinsics] * len(metadata)
    if len(intrinsics) != len(metadata):
        raise ValueError(f"got intrinsics for {len(intrinsics)} images, but there are {len(metadata)}")
    out = []
    for value, meta in zip(intrinsics, metadata):
        if value is None or shape(value) == (3, 3):
            out.append(None if value is None else np.asarray(value, dtype=np.float64).tolist())
            continue
        if shape(value) != (2,):
            raise ValueError(f"intrinsics must be a 3x3 K or (hfov, vfov), got {value!r}")
        (w, h), (hfov, vfov) = meta["size"], value
        fx = w / 2 / math.tan(math.radians(hfov) / 2)
        fy = h / 2 / math.tan(math.radians(vfov) / 2)
        out.append([[fx, 0.0, w / 2], [0.0, fy, h / 2], [0.0, 0.0, 1.0]])
    return out


def extended_tag(span, triples, anchors) -> str:
    """A generated tag in the extended format: each point as `<|PATCH_n|><|SUBPATCH_s|><|LOC_l|>`,
    each mask as `<|PATCH_anchor|><|MASK|>`, and end-of-points as `<|PATCH_32768|>`."""
    pieces = [p for p in STANDARD_TOKEN_RE.split(span) if p]
    grounding = {POINT_PATCH, POINT_SUBPATCH, POINT_LOC, SEG_MASK, CENTER_PATCH}
    out = list(pieces)
    name = lambda patch, n: f"<|PATCH_{n}|>" if patch == POINT_PATCH else f"<|CENTER_PATCH_{n}|>"
    patch_at = sub_at = patch = None
    on_triple = on_mask = 0
    for pos, piece in enumerate(pieces):
        following = pieces[pos + 1] if pos + 1 < len(pieces) else None
        if piece in (POINT_PATCH, CENTER_PATCH):
            if following not in grounding:
                out[pos] = name(piece, N_PATCH_EXT)
                patch_at = sub_at = None
                continue
            patch_at, patch, sub_at = pos, piece, None
        elif piece == POINT_SUBPATCH:
            sub_at = pos
        elif piece == SEG_MASK:
            if on_mask < len(anchors):
                if patch_at is not None:
                    out[patch_at] = name(patch, anchors[on_mask])
                out[pos] = "<|MASK|>"
            on_mask += 1
            patch_at = sub_at = None
        elif piece == POINT_LOC:
            if on_triple >= len(triples):
                raise ValueError("more location tokens than recorded points")
            t, sp, loc = triples[on_triple]
            on_triple += 1
            if patch_at is not None and sub_at is not None:
                out[patch_at] = name(patch, t)
                out[sub_at] = f"<|SUBPATCH_{sp}|>"
                out[pos] = f"<|LOC_{loc}|>"
            patch_at = sub_at = None
    return "".join(out)


# ── input points ──

def render_document(processor, document, layout: Layout | None, seen_images: int | None = None) -> str:
    """A grounding document as prompt text, every grounding in extended tokens, the format the
    server takes in a prompt: each `<points id="N">` marker in its `text` replaced by element N, and
    elements no marker names appended. An element with its `text` is used as is; a points element
    can instead give `coordinates` in pixels (`x`, `y`) or normalized (`x_norm`, `y_norm`), on the
    image `mm_ix`, which must be one of the first `seen_images`."""
    if isinstance(document, str):
        document = json.loads(document)
    if isinstance(document, list) or "multi_modal" not in document:
        document = {"text": None, "multi_modal": document}

    def render(element):
        if isinstance(element.get("text"), str):
            return element["text"]
        return render_points(processor, element, layout, seen_images)

    elements = document.get("multi_modal") or []
    elements = [elements] if isinstance(elements, dict) else elements
    # A predicted camera's tag is already in the text
    elements = [e for e in elements if e.get("type") != "camera_intrinsics"]
    by_id = {e.get("grounding_id"): e for e in elements if e.get("grounding_id") is not None}
    used = set()

    def substitute(match):
        number = int(match.group(2))
        if number not in by_id:
            return match.group(0)
        used.add(number)
        return render(by_id[number])

    text = document.get("text")
    placed = MARKER_RE.sub(substitute, text) if text else ""
    trailing = "".join(render(e) for e in elements if e.get("grounding_id") not in used)
    if not trailing:
        return placed
    if text is None:
        return trailing
    return placed + ("" if not placed or placed[-1].isspace() else " ") + trailing


def render_points(processor, element, layout: Layout | None, seen_images: int | None = None) -> str:
    """A points element given by coordinates as the tag an answer uses, in extended tokens."""
    if element.get("type") not in (None, "points", "video_points"):
        raise ValueError(f"a {element.get('type')} element needs its `text`; only points can be "
                         "given by coordinates")
    if layout is None:
        raise ValueError("a point was given but the chat has no image or video")
    seen = len(layout.metadata) if seen_images is None else seen_images
    triples = []
    for c in element.get("coordinates") or []:
        c = dict(c)
        if "mm_ix" not in c and "mm_id" in c:
            c["mm_ix"] = c["mm_id"]
        if not layout.is_video and int(c.get("mm_ix", 0)) >= seen:
            raise ValueError("a point refers to an image that comes after it; put images first")
        triples.append(processor._get_point_index(c, layout.visuals))
    coords = "".join(f"<|PATCH_{t}|><|SUBPATCH_{s}|><|LOC_{loc}|>{i + 1}"
                     for i, (t, s, loc) in enumerate(sorted(triples)))
    coords += f"<|PATCH_{N_PATCH_EXT}|>"
    label = element.get("label")
    return f'<points coords="{coords}">{label}</points>' if label else f'<points coords="{coords}"/>'


# ── masks ──

def mask_to_rle(mask: np.ndarray) -> dict:
    """A boolean `[H, W]` mask as COCO compressed RLE, as `pycocotools.mask.encode` writes it."""
    h, w = mask.shape
    flat = np.asarray(mask, dtype=bool).reshape(-1, order="F")
    change = np.flatnonzero(flat[1:] != flat[:-1]) + 1
    runs = np.diff(np.concatenate([[0], change, [flat.size]])).tolist()
    if flat.size and flat[0]:
        runs = [0] + runs
    chars = []
    for i, x in enumerate(runs):
        x = int(x) - (int(runs[i - 2]) if i > 2 else 0)
        more = True
        while more:
            c = x & 0x1F
            x >>= 5
            more = x != -1 if c & 0x10 else x != 0
            chars.append(chr((c | 0x20 if more else c) + 48))
    return {"size": [int(h), int(w)], "counts": "".join(chars)}


def rle_to_mask(rle: dict) -> np.ndarray:
    """COCO compressed RLE (as in a document) -> a boolean `[H, W]` mask."""
    h, w = rle["size"]
    s, counts, p = rle["counts"], [], 0
    while p < len(s):
        x = k = 0
        more = True
        while more:
            c = ord(s[p]) - 48
            x |= (c & 0x1F) << (5 * k)
            more = bool(c & 0x20)
            p, k = p + 1, k + 1
            if not more and c & 0x10:
                x |= -1 << (5 * k)
        counts.append(x + (counts[-2] if len(counts) > 2 else 0))
    flat = np.zeros(h * w, dtype=bool)
    pos = 0
    for i, c in enumerate(counts):
        flat[pos:pos + c] = i % 2 == 1
        pos += c
    return flat.reshape((h, w), order="F")
