"""The crop layout of an image: how its ViT patches map to the tokens the model sees.

Free of vLLM so the request hook and the tests can both use it. The layout depends only on an
image's height and width -- the processor's index arithmetic never reads a pixel -- which is what
lets a point be placed before the real image has been processed.
"""
import base64
import io
import urllib.request

import einops
import torch


def build_crop_metadata(
    token_pooling: torch.Tensor,
    image_grids: torch.Tensor,
    original_size: torch.Tensor,
    pooling_size: tuple[int, int],
    patch_size: int,
) -> dict:
    """The crop layout a consumer needs to turn triples and masks into pixels, without the image.

    The mapping is the inverse of `arange_for_pooling`, so un-pooling the high-res rows of
    `token_pooling` reproduces it -- verified bit-exact against the image processor across nine
    image shapes. Any constant batch offset in `token_pooling` appears identically in the mapping
    derived from it and cancels in the client's `argwhere(mapping == pooling[...])` lookup.
    """
    resized_h, resized_w, h, w = (int(v) for v in image_grids)
    pool_h, pool_w = int(pooling_size[0]), int(pooling_size[1])

    # The whole image must be here. The head primes from the image-token rows of one prefill
    # chunk, so an item split across chunks leaves it holding a partial image -- and the later
    # chunk finds the request already primed and adds nothing. `molmo3_vllm/scheduler.py`
    # closes the scheduler gap that allowed the split, so this should be unreachable; it stays
    # because the rearrange below is where a partial image first becomes visible, as an einops
    # shape mismatch that says nothing about the cause.
    expected = resized_h * resized_w + h * w
    if token_pooling.shape[0] != expected:
        raise RuntimeError(
            f"grounding: got {token_pooling.shape[0]} pooled image positions but the grid "
            f"({resized_h}x{resized_w} low-res + {h}x{w} high-res) needs {expected}. Either these "
            "rows span more than one image -- callers must slice per image, by `image_index` -- or "
            "one image was split across prefill chunks, which the scheduler patch in "
            "molmo3_vllm/scheduler.py exists to prevent; check that it was installed in "
            "the engine core process (it rides register(), via the vllm.general_plugins entry "
            "point).")

    high = token_pooling[resized_h * resized_w:]
    mapping = einops.rearrange(
        high, "(h w) (a b) -> (h a) (w b)", h=h, w=w, a=pool_h, b=pool_w)
    # `arange_for_pooling` pads the last pooling window with -1 when the grid does not divide
    # evenly, so trailing all -1 rows/columns are padding rather than patches.
    keep_rows = int((~(mapping == -1).all(dim=1)).sum())
    keep_cols = int((~(mapping == -1).all(dim=0)).sum())
    mapping = mapping[:keep_rows, :keep_cols]

    width, height = (int(v) for v in original_size)
    as_int = lambda values: torch.tensor(values, dtype=torch.int32)
    return dict(
        image_size=as_int([width, height]),
        resized_size=as_int([keep_cols * patch_size, keep_rows * patch_size]),
        vit_patch_mapping=mapping.to(torch.int32).cpu(),
        token_pooling=token_pooling.to(torch.int32).cpu(),
    )


def crop_metadata_from_processor(outputs, image_sizes, pooling_size, patch_size) -> list:
    """Per-image crop layout straight from the image processor, at request time.

    The same shape `crop_metadata_from_payload` recovers on the decode side, but available before
    the prompt is tokenized -- which is what an input point needs, since the patch containing an
    `(x, y)` is a function of this layout and nothing else knows it yet.

    `image_token_pooling` is flat across a request's images while `build_crop_metadata` un-pools
    against a single grid, so it is sliced per image by that image's own pooled-token count.
    """
    pooling = outputs["image_token_pooling"]
    grids = outputs["image_grids"]
    counts = (grids[:, :2].prod(dim=1) + grids[:, 2:].prod(dim=1)).tolist()

    metas, at = [], 0
    for index, count in enumerate(counts):
        count = int(count)
        metas.append(build_crop_metadata(
            pooling[at:at + count], grids[index], image_sizes[index], pooling_size, patch_size))
        at += count
    return metas


def crop_metadata_for_size(width: int, height: int, image_processor) -> dict:
    """One image's crop layout, from its size alone.

    Runs the checkpoint's own image processor on a blank image of that size, so the layout comes
    from the same code the pipeline runs later and there is no second copy of the tiling math.
    """
    from PIL import Image

    # ponytail: ignores per-request mm_processor_kwargs such as max_crops; pass them through if a
    # deployment ever sets them.
    outputs = image_processor(images=[Image.new("RGB", (width, height))], return_tensors="pt")
    meta = crop_metadata_from_processor(
        outputs, [(width, height)], image_processor.pooling_size, image_processor.patch_size)[0]
    # numpy, the form the decode path hands the formatter too
    return {key: value.numpy() for key, value in meta.items()}


#: EXIF orientations that turn the image a quarter turn, swapping width and height.
_QUARTER_TURNS = {5, 6, 7, 8}


def image_size_from_url(url: str, timeout: float = 10.0) -> tuple:
    """`(width, height)` of the image at `url` as the model sees it, EXIF orientation applied.

    A remote URL is read only until PIL has parsed the header, capped at `_MAX_HEADER_BYTES`,
    except a PNG with no EXIF in its header, which is read in full.
    """
    try:
        if url.startswith("data:"):
            return _oriented_size(iter([base64.b64decode(url.split(",", 1)[1])]))
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return _oriented_size(iter(lambda: response.read(_CHUNK_BYTES), b""))
    except Exception as e:
        raise ValueError(f"could not read the image to place a point on it: {e}") from e


def _oriented_size(chunks) -> tuple:
    """`(width, height)` with EXIF orientation applied, reading only as much of `chunks` as needed."""
    from PIL import Image

    image, head = _parse_header(chunks)
    width, height = image.size
    if image.format == "PNG" and "exif" not in image.info:
        # A PNG may put its eXIf chunk after the pixel data, so read the rest of the file
        orientation = Image.open(io.BytesIO(head + b"".join(chunks))).getexif().get(0x0112)
    else:
        # from the header; `getexif()` would try to load pixels the parser never read
        exif = Image.Exif()
        if "exif" in image.info:
            exif.load(image.info["exif"])
        orientation = exif.get(0x0112)
    return (height, width) if orientation in _QUARTER_TURNS else (width, height)


_CHUNK_BYTES = 16 * 1024
#: Large enough for JPEG metadata (EXIF, ICC, XMP) that sits ahead of the frame header.
_MAX_HEADER_BYTES = 4 * 1024 * 1024


def _parse_header(chunks):
    """The image opened from just enough of `chunks` to know its size, and the bytes it took."""
    from PIL import ImageFile

    parser, read = ImageFile.Parser(), []
    for chunk in chunks:
        parser.feed(chunk)
        read.append(chunk)
        if parser.image is not None:
            return parser.image, b"".join(read)
        if sum(map(len, read)) >= _MAX_HEADER_BYTES:
            raise ValueError(f"no image header in the first {_MAX_HEADER_BYTES} bytes")
    raise ValueError("not a readable image")
