# SPDX-License-Identifier: Apache-2.0
"""vLLM multimodal processing for Molmo3, built on transformers' image and video preprocessing.

`_call_hf_processor` tokenizes the prompt and preprocesses the pixels; vLLM inserts each image's
and video's tokens itself, from `_get_prompt_updates`, so the token layout has one source here.
"""
import os
from collections.abc import Mapping, Sequence
from functools import lru_cache

import numpy as np
import torch
from PIL import ImageOps
from PIL.Image import Image
from transformers import BatchFeature

from vllm.config.multimodal import BaseDummyOptions, VideoDummyOptions
from vllm.inputs import MultiModalDataDict
from vllm.logger import init_logger
from vllm.multimodal.inputs import MultiModalFieldConfig, MultiModalKwargsItems, VideoItem
from vllm.multimodal.parse import (
    ImageProcessorItems, ImageSize, MultiModalDataItems, MultiModalDataParser,
)
from vllm.multimodal.processing import (
    BaseMultiModalProcessor, BaseProcessingInfo, PromptReplacement, PromptUpdate,
    PromptUpdateDetails,
)
from vllm.multimodal.processing.dummy_inputs import BaseDummyInputsBuilder
from vllm.multimodal.processing.processor import MultiModalProcessingInfo

from molmo3_vllm.document import image_num_tokens, load_processor
from molmo3_vllm.state import INDEX_DIGITS

logger = init_logger(__name__)

IMAGE_PROMPT = "<|image|>"
VIDEO_PROMPT = "<|video|>"

#: The settings a request may override, and the defaults when the checkpoint sets none.
#: `uint8_resize` resizes images and frames with torchvision's uint8 kernel: several times faster
#: on a CPU, but pixel values can differ by one level from the float32 resize the model was
#: trained with; `false` gives that resize exactly.
PROCESSOR_DEFAULTS = dict(max_crops=8, max_frames=128, max_fps=2.0, uint8_resize=True)


@lru_cache(maxsize=8)
def _processor_config(model_path: str) -> dict:
    """The checkpoint's `max_crops`, `max_frames` and `max_fps`, from its processor."""
    if not model_path:
        return {}
    try:
        processor = load_processor(model_path)
    except OSError:
        return {}
    image, video = processor.image_processor, processor.video_processor
    config = dict(max_crops=getattr(image, "max_crops", None), max_frames=getattr(video, "num_frames", None),
                  max_fps=getattr(video, "max_fps", None))
    return {k: v for k, v in config.items() if v is not None}


def processor_settings(model_path: str, overrides: Mapping[str, object] | None = None) -> dict:
    """The `PROCESSOR_DEFAULTS` settings for a request: the checkpoint's, then any overrides."""
    settings = {**PROCESSOR_DEFAULTS, **_processor_config(model_path)}
    for key in PROCESSOR_DEFAULTS:
        if overrides and overrides.get(key) is not None:
            settings[key] = _setting(key, overrides[key])
    return settings


def _setting(key: str, value):
    if isinstance(PROCESSOR_DEFAULTS[key], bool):
        if isinstance(value, str):
            if value.lower() not in ("true", "false", "1", "0"):
                raise ValueError(f"{key} must be true or false, got {value!r}")
            return value.lower() in ("true", "1")
        return bool(value)
    return type(PROCESSOR_DEFAULTS[key])(value)


def server_mm_processor_kwargs(model_config) -> dict:
    """The deployment's `--mm-processor-kwargs` (`LLM(mm_processor_kwargs=...)`), or `{}`.

    vLLM merges these under a request's own kwargs only inside `ctx.call_hf_processor` and
    `ctx.get_hf_processor`, and `Molmo3MultiModalProcessor` takes neither path, so every place that
    resolves the settings has to merge them itself.
    """
    mm_config = getattr(model_config, "multimodal_config", None)
    kwargs = getattr(mm_config, "mm_processor_kwargs", None)
    return dict(kwargs) if isinstance(kwargs, Mapping) else {}


def model_settings(model, overrides: Mapping[str, object] | None = None) -> dict:
    """`processor_settings` for a vLLM model config: the checkpoint's, then the deployment's
    `--mm-processor-kwargs`, then a request's `overrides`. `model` may also be a checkpoint path,
    which has no deployment settings."""
    if isinstance(model, (str, os.PathLike)) or model is None:
        return processor_settings(model, overrides)
    merged = server_mm_processor_kwargs(model)
    # A request that leaves a setting unset (None) keeps the deployment's
    merged.update({k: v for k, v in (overrides or {}).items() if v is not None})
    return processor_settings(getattr(model, "model", None), merged)


def request_max_crops(model, request) -> int:
    """The `max_crops` a chat request's images are preprocessed with.

    `model` is the server's model config (or a checkpoint path). Its `--mm-processor-kwargs` and
    the request's own `mm_processor_kwargs` reach `_call_hf_processor` as overrides, so anything
    that places or decodes a point on the same images has to read them too.
    """
    overrides = getattr(request, "mm_processor_kwargs", None)
    return model_settings(model, overrides if isinstance(overrides, Mapping) else None)[
        "max_crops"]


def exif_transpose(image):
    return ImageOps.exif_transpose(image) if isinstance(image, Image) else image


def image_size(image) -> ImageSize:
    if isinstance(image, Image):
        return ImageSize(*image.size)
    h, w = np.asarray(image).shape[:2]
    return ImageSize(w, h)


def image_token_ids(grid, config) -> list:
    """An image's tokens: the low-res crop, then the high-res crops with a column token per row."""
    low_h, low_w, h, w = (int(v) for v in grid)
    low = ([config.low_res_image_start_token_id] + [config.image_low_res_id] * (low_h * low_w)
           + [config.image_end_token_id])
    high = ([config.image_start_token_id]
            + ([config.image_patch_id] * w + [config.image_col_id]) * h
            + [config.image_end_token_id])
    return low + high


def image_embed_token_ids(grid, config) -> list:
    """`image_token_ids` as the model embeds them: the low-res tokens as `<im_patch>`, which shares
    their embedding row."""
    low = config.image_low_res_id
    return [config.image_patch_id if t == low else t for t in image_token_ids(grid, config)]


def video_token_ids(timestamps, config, tokenizer, tokens_per_frame: int) -> list:
    """A video's tokens: one start/end pair around all frames, each frame after its time."""
    per_frame = [config.image_patch_id] * tokens_per_frame
    ids = [config.frame_start_token_id]
    for i, t in enumerate(timestamps):
        ids += tokenizer.encode(f"{' ' if i else ''}{t:.1f} ", add_special_tokens=False)
        ids += per_frame
    return ids + [config.frame_end_token_id]


def video_embed_token_ids(n_frames: int, config, tokens_per_frame: int) -> list:
    """The embedded positions of `video_token_ids`: the frame tokens, without the time text."""
    return ([config.frame_start_token_id] + [config.image_patch_id] * (tokens_per_frame * n_frames)
            + [config.frame_end_token_id])


def video_tokens_per_frame(processor) -> int:
    """Pooled tokens per video frame: every frame is resized to the same size."""
    vp = processor.video_processor
    pool_h, pool_w = vp.pooling_size
    return (-(-vp.size.height // vp.patch_size // pool_h)) * (-(-vp.size.width // vp.patch_size // pool_w))


def sample_times(duration: float, max_frames: int, max_fps: float) -> np.ndarray:
    """Every `1/max_fps` seconds, or `max_frames` evenly spaced times when that would not fit, as
    Molmo3 was trained."""
    if max_frames / max_fps >= duration:
        times = np.arange(0.0, duration, 1 / max_fps)
    else:
        times = np.linspace(0, duration, num=max_frames, endpoint=False, dtype=np.float64)
    return times if len(times) else np.zeros(1)


def load_video(path: str, max_frames: int = 128, max_fps: float = 2.0) -> dict:
    """Decode the frames at `sample_times`; returns `{"frames": [T, H, W, 3] uint8, "timestamps": [T]}`."""
    try:
        from torchcodec.decoders import VideoDecoder
    except ImportError:
        return _load_video_pyav(path, max_frames, max_fps)
    decoder = VideoDecoder(path, seek_mode="exact", num_ffmpeg_threads=0)
    meta = decoder.metadata
    times = sample_times(meta.duration_seconds, max_frames, max_fps)
    offset = meta.begin_stream_seconds_from_content
    lo, hi = offset + 1e-6, meta.end_stream_seconds_from_content - 1e-6
    played = [max(lo, min(hi, float(t) + offset)) for t in times]
    frames = decoder.get_frames_played_at(played).data.numpy().transpose(0, 2, 3, 1)
    return dict(frames=frames, timestamps=times)


def _load_video_pyav(path: str, max_frames: int, max_fps: float) -> dict:
    try:
        import av
    except ImportError:
        raise ImportError("video loading needs torchcodec or PyAV (`pip install torchcodec` or `av`)")
    with av.open(path) as container:
        stream = container.streams.video[0]
        frames = list(container.decode(video=0))
        start = float(frames[0].pts * stream.time_base)
        ends = np.array([float(f.pts * stream.time_base) - start for f in frames[1:]])
        fps = float(stream.average_rate or stream.guessed_rate)
        duration = float(frames[-1].pts * stream.time_base) - start + 1 / fps
        times = sample_times(duration, max_frames, max_fps)
        ix = np.minimum(np.searchsorted(np.append(ends, duration), times, side="right"), len(frames) - 1)
        video = np.stack([frames[i].to_ndarray(format="rgb24") for i in ix])
    return dict(frames=video, timestamps=times)


def uniform_frame_indices(n_frames: int, fps: float, max_frames: int, max_fps: float) -> np.ndarray:
    """Frame indices for `sample_times`, for a loader that returned every frame."""
    times = sample_times(n_frames / fps, max_frames, max_fps)
    return np.minimum(np.round(times * fps).astype(int), n_frames - 1)


def index_image_hashes(mm_hashes: dict) -> dict:
    """Key each image after the first by its position too; that fixes its patch `t` offset."""
    images = mm_hashes.get("image")
    if not images:
        return mm_hashes
    return {**mm_hashes, "image": [h if i == 0 else f"{h}@{i}" for i, h in enumerate(images)]}


class Molmo3ProcessingInfo(BaseProcessingInfo):
    def get_data_parser(self):
        return MultiModalDataParser(
            video_needs_metadata=True,
            expected_hidden_size=self._get_expected_hidden_size(),
        )

    def get_supported_mm_limits(self) -> Mapping[str, int | None]:
        return {"image": None, "video": 1}

    def get_settings(self, **overrides) -> dict:
        return model_settings(self.ctx.model_config, overrides)

    def get_hf_processor(self, **kwargs):
        return load_processor(self.ctx.model_config.model,
                              uint8_resize=self.get_settings(**kwargs)["uint8_resize"])

    def get_image_grid(self, width: int, height: int, max_crops: int) -> list:
        """`[low_res_h, low_res_w, h, w]` in pooled tokens, for an image of that size."""
        grid, _ = self.get_hf_processor().image_processor.get_image_grid_and_crops(
            height, width, {"max_crops": max_crops})
        return grid

    def get_num_image_tokens(self, *, image_width: int, image_height: int, max_crops: int) -> int:
        low_h, low_w, h, w = self.get_image_grid(image_width, image_height, max_crops)
        return 2 + low_h * low_w + 2 + h * (w + 1)

    def get_tokens_per_frame(self) -> int:
        return video_tokens_per_frame(self.get_hf_processor())

    def get_num_video_tokens(self, *, num_frames: int) -> int:
        # The time text before each frame is a few tokens; 6 is an upper bound for `12345.6 `
        return 2 + num_frames * (self.get_tokens_per_frame() + 6)

    def get_image_size_with_most_features(self) -> ImageSize:
        max_crops = self.get_settings()["max_crops"]
        image_processor = self.get_hf_processor().image_processor
        left, right = image_processor.overlap_margins
        patch_size = image_processor.patch_size
        grid = image_processor.size.height // patch_size
        margin = patch_size * (left + right)
        window = (grid - left - right) * patch_size
        best, best_size = 0, None
        for i in range(1, max_crops + 1):
            for j in range(1, max_crops // i + 1):
                height, width = i * window + margin, j * window + margin
                n = self.get_num_image_tokens(image_width=width, image_height=height,
                                              max_crops=max_crops)
                if n > best:
                    best, best_size = n, ImageSize(width=width, height=height)
        return best_size

    def get_num_frames_with_most_features(self, seq_len: int, mm_counts: Mapping[str, int]) -> int:
        max_frames = self.get_settings()["max_frames"]
        per_frame = self.get_num_video_tokens(num_frames=1)
        n_videos = max(mm_counts.get("video", 0), 1)
        return max(min(seq_len // per_frame // n_videos, max_frames), 1)

    def video_frame_plan(self, metadata: Mapping[str, object],
                         mm_kwargs: Mapping[str, object] | None = None) -> tuple:
        """`(indices, timestamps)` for one video under a request's `mm_kwargs`.

        `indices` selects the frames to show from those the loader returned, or is None when the
        loader already sampled them; `timestamps` is the time of each shown frame, as the prompt
        prints it. The one place both `_call_hf_processor` and `_get_prompt_updates` decide this,
        so the frames and the prompt cannot disagree.
        """
        mm_kwargs = mm_kwargs or {}
        fps = float(metadata["fps"])
        do_sample = mm_kwargs.get("do_sample_frames")
        if do_sample is None:
            do_sample = metadata.get("do_sample_frames", False)
        if not do_sample:
            return None, [float(i) / fps for i in metadata["frames_indices"]]
        # The request's own max_frames / max_fps, as the frames are selected with
        settings = self.get_settings(**mm_kwargs)
        indices = uniform_frame_indices(int(metadata["total_num_frames"]), fps,
                                        settings["max_frames"], settings["max_fps"])
        return indices, [float(i) / fps for i in indices]


class Molmo3DummyInputsBuilder(BaseDummyInputsBuilder[Molmo3ProcessingInfo]):
    def get_dummy_text(self, mm_counts: Mapping[str, int]) -> str:
        n_images, n_videos = mm_counts.get("image", 0), mm_counts.get("video", 0)
        if n_images == 1:
            images = IMAGE_PROMPT
        else:
            images = "".join(f"Image {i + 1}{IMAGE_PROMPT}" for i in range(n_images))
        return images + VIDEO_PROMPT * n_videos

    def get_dummy_mm_data(self, seq_len: int, mm_counts: Mapping[str, int],
                          mm_options: Mapping[str, BaseDummyOptions]) -> MultiModalDataDict:
        n_images, n_videos = mm_counts.get("image", 0), mm_counts.get("video", 0)
        images, videos = [], []
        if n_images:
            size = self.info.get_image_size_with_most_features()
            images = self._get_dummy_images(width=size.width, height=size.height,
                                            num_images=n_images, overrides=mm_options.get("image"))
        if n_videos:
            n_frames = self.info.get_num_frames_with_most_features(seq_len, mm_counts)
            overrides = mm_options.get("video")
            if isinstance(overrides, VideoDummyOptions) and overrides.num_frames:
                n_frames = max(min(n_frames, overrides.num_frames), 2)
            size = self.info.get_hf_processor().video_processor.size
            videos = self._get_dummy_videos(width=size.width, height=size.height, num_frames=n_frames,
                                            num_videos=n_videos)
        return {"image": images, "video": videos}

    def _get_dummy_videos(self, *, width: int, height: int, num_frames: int, num_videos: int,
                          overrides: VideoDummyOptions | None = None) -> list[VideoItem]:
        videos = super()._get_dummy_videos(width=width, height=height, num_frames=num_frames,
                                           num_videos=num_videos, overrides=overrides)
        items = []
        for video in videos:
            n = video.shape[0]
            items.append((video.copy(), {
                "fps": 2.0, "duration": n / 2.0, "total_num_frames": n,
                "frames_indices": list(range(n)), "video_backend": "molmo3",
                "do_sample_frames": False, "height": height, "width": width}))
        return items


class Molmo3MultiModalProcessor(BaseMultiModalProcessor[Molmo3ProcessingInfo]):
    def _hf_processor_applies_updates(self, prompt_text, mm_items, hf_processor_mm_kwargs,
                                      tokenization_kwargs) -> bool:
        return False   # vLLM inserts the image and video tokens, from `_get_prompt_updates`

    def _apply_hf_processor_tokens_only(self, prompt_tokens: list[int]) -> list[int]:
        return prompt_tokens   # qwen3 prompts have no BOS

    def _cached_apply_hf_processor(self, inputs, timing_ctx):
        """Multi-image prompts: re-process every image together and key each by its position.

        An image's patch `t` continues from the images before it, each of which adds the same
        amount, so its processed inputs depend on its pixels and its index. Indexed hashes keep the
        processor, encoder and prefix caches from reusing an image processed at another index.
        """
        if inputs.mm_data_items.get_count("image", strict=False) <= 1:
            return super()._cached_apply_hf_processor(inputs, timing_ctx)

        with timing_ctx.record("get_mm_hashes"):
            mm_hashes = index_image_hashes(inputs.get_mm_hashes(self.info.model_id))
        _, passthrough_data = self._get_hf_mm_data(inputs.mm_data_items)
        if self.cache is None or passthrough_data:
            prompt_ids, mm_info, is_update_applied = self._apply_hf_processor(inputs, timing_ctx)
            return prompt_ids, mm_info._replace(hashes=mm_hashes), is_update_applied

        # As the parent's cache path, but with every item treated as missing
        with timing_ctx.record("apply_hf_processor"):
            prompt_ids, mm_processed_data, is_update_applied = self._apply_hf_processor_main(
                prompt=inputs.prompt,
                mm_items=inputs.mm_data_items,
                hf_processor_mm_kwargs=inputs.hf_processor_mm_kwargs,
                tokenization_kwargs=inputs.tokenization_kwargs,
                enable_hf_prompt_update=False,
            )
        mm_kwargs = MultiModalKwargsItems.from_hf_inputs(
            mm_processed_data,
            self._get_mm_fields_config(mm_processed_data, inputs.hf_processor_mm_kwargs),
        )
        mm_prompt_updates = self._get_mm_prompt_updates(
            inputs.mm_data_items, inputs.hf_processor_mm_kwargs, mm_kwargs)
        with timing_ctx.record("merge_mm_kwargs"):
            mm_kwargs, mm_prompt_updates = self._merge_mm_kwargs(
                self.cache,
                mm_hashes=mm_hashes,
                mm_is_cached={m: [False] * len(h) for m, h in mm_hashes.items()},
                mm_missing_kwargs=mm_kwargs,
                mm_missing_prompt_updates=mm_prompt_updates,
            )
        return prompt_ids, MultiModalProcessingInfo(
            kwargs=mm_kwargs, hashes=mm_hashes, prompt_updates=mm_prompt_updates
        ), is_update_applied

    def _call_hf_processor(self, prompt: str, mm_data: Mapping[str, object],
                           mm_kwargs: Mapping[str, object],
                           tok_kwargs: Mapping[str, object]) -> BatchFeature:
        tokenizer = self.info.get_tokenizer()
        input_ids = tokenizer.encode(prompt, add_special_tokens=False)
        out = {"input_ids": torch.tensor([input_ids], dtype=torch.long)}
        settings = self.info.get_settings(**mm_kwargs)
        if mm_data.get("images"):
            out.update(self._process_images(mm_data["images"], settings["max_crops"], mm_kwargs))
        if mm_data.get("videos"):
            out.update(self._process_videos(mm_data["videos"], mm_kwargs))
        return BatchFeature(out)

    def _process_images(self, images, max_crops: int, mm_kwargs) -> dict:
        config = self.info.get_hf_config()
        processor = self.info.get_hf_processor(**mm_kwargs)
        images = [exif_transpose(image) for image in images]
        sizes = [list(image_size(image)) for image in images]
        # Together, so the patch `t` continues across a prompt's images
        out = processor(text=processor.image_token * len(images), images=images, max_crops=max_crops,
                        return_tensors="pt")
        grids = out["image_grids"].long()
        n_crops = out["image_num_crops"].long()
        tokens = [torch.tensor(image_embed_token_ids(g, config), dtype=torch.long) for g in grids]
        return dict(
            pixel_values=_to_uint8(out["pixel_values"]),
            image_token_pooling=out["image_token_pooling"].long(),
            image_patch_pos_ids=out["image_position_ids"].long(),
            image_grids=grids,
            image_original_sizes=torch.tensor(sizes, dtype=torch.long),
            image_num_crops=n_crops,
            image_num_pooled_patches=grids[:, :2].prod(dim=1) + grids[:, 2:].prod(dim=1),
            image_num_patches=n_crops * out["pixel_values"].shape[1],
            image_tokens=torch.cat(tokens),
            num_image_tokens=torch.tensor([len(t) for t in tokens], dtype=torch.long),
        )

    def _process_videos(self, videos, mm_kwargs) -> dict:
        from transformers.video_utils import VideoMetadata

        config = self.info.get_hf_config()
        processor = self.info.get_hf_processor(**mm_kwargs)
        tokens_per_frame = self.info.get_tokens_per_frame()
        keys = ("pixel_values_videos", "video_token_pooling", "video_patch_pos_ids",
                "video_timestamps", "video_original_sizes", "video_num_crops",
                "video_num_pooled_patches", "video_num_patches", "video_tokens", "num_video_tokens")
        lists = {k: [] for k in keys}
        for frames, metadata in videos:
            frames = np.asarray(frames)
            indices, timestamps = self.info.video_frame_plan(metadata, mm_kwargs)
            if indices is not None:
                if len(frames) != int(metadata["total_num_frames"]):
                    raise ValueError(f"Molmo3: {len(frames)} frames for a video whose metadata "
                                     f"says {metadata['total_num_frames']}, so frames cannot be "
                                     "sampled by time")
                frames = frames[indices]
            if len(timestamps) != len(frames):
                raise ValueError(f"Molmo3: {len(timestamps)} frame times for {len(frames)} frames")
            n = len(frames)
            # The prompt's frame times are built in `_get_prompt_updates`; the processor only needs
            # the frames, so its metadata is a placeholder
            part = processor(text=processor.video_token, videos=[frames], do_sample_frames=False,
                             video_metadata=[VideoMetadata(total_num_frames=n, fps=1.0)], return_tensors="pt")
            pooling = part["image_token_pooling"].long()
            # Pooling indices ride the embedding columns as INDEX_DIGITS base-256 digits; past
            # that the head would decode another frame's patch
            if int(pooling.max()) >= 256 ** INDEX_DIGITS:
                raise ValueError(f"Molmo3: {len(frames)} frames is too many to ground; lower the "
                                 "frame count")
            tokens = torch.tensor(video_embed_token_ids(n, config, tokens_per_frame), dtype=torch.long)
            h, w = frames.shape[1:3]
            pixels = part["pixel_values"]
            lists["pixel_values_videos"].append(_to_uint8(pixels))
            lists["video_token_pooling"].append(pooling)
            lists["video_patch_pos_ids"].append(part["image_position_ids"].long())
            lists["video_timestamps"].append(torch.tensor(timestamps, dtype=torch.float32))
            lists["video_original_sizes"].append(torch.tensor([[int(w), int(h)]], dtype=torch.long))
            lists["video_num_crops"].append(torch.tensor([n]))
            lists["video_num_pooled_patches"].append(torch.tensor([len(pooling)]))
            lists["video_num_patches"].append(torch.tensor([n * pixels.shape[1]]))
            lists["video_tokens"].append(tokens)
            lists["num_video_tokens"].append(torch.tensor([len(tokens)]))
        return {k: torch.cat(v) for k, v in lists.items()}

    def _get_mm_fields_config(self, hf_inputs: BatchFeature,
                              hf_processor_mm_kwargs: Mapping[str, object]
                              ) -> Mapping[str, MultiModalFieldConfig]:
        image_num_crops = hf_inputs.get("image_num_crops", torch.empty(0))
        image_num_pooled = hf_inputs.get("image_num_pooled_patches", torch.empty(0))
        video_num_crops = hf_inputs.get("video_num_crops", torch.empty(0))
        video_num_pooled = hf_inputs.get("video_num_pooled_patches", torch.empty(0))
        num_image_tokens = hf_inputs.get("num_image_tokens", torch.empty(0))
        num_video_tokens = hf_inputs.get("num_video_tokens", torch.empty(0))
        flat, batched = MultiModalFieldConfig.flat_from_sizes, MultiModalFieldConfig.batched
        return dict(
            pixel_values=flat("image", image_num_crops),
            image_patch_pos_ids=flat("image", image_num_crops),
            image_token_pooling=flat("image", image_num_pooled),
            image_num_crops=batched("image"),
            image_num_pooled_patches=batched("image"),
            image_num_patches=batched("image"),
            image_tokens=flat("image", num_image_tokens),
            num_image_tokens=batched("image"),
            image_grids=batched("image"),
            image_original_sizes=batched("image"),
            pixel_values_videos=flat("video", video_num_crops),
            video_token_pooling=flat("video", video_num_pooled),
            video_patch_pos_ids=flat("video", video_num_crops),
            video_timestamps=flat("video", video_num_crops),
            video_original_sizes=batched("video"),
            video_num_crops=batched("video"),
            video_num_pooled_patches=batched("video"),
            video_num_patches=batched("video"),
            video_tokens=flat("video", num_video_tokens),
            num_video_tokens=batched("video"),
        )

    def _get_prompt_updates(self, mm_items: MultiModalDataItems,
                            hf_processor_mm_kwargs: Mapping[str, object],
                            out_mm_kwargs: MultiModalKwargsItems) -> Sequence[PromptUpdate]:
        config = self.info.get_hf_config()
        tokenizer = self.info.get_tokenizer()
        vocab = tokenizer.get_vocab()
        max_crops = self.info.get_settings(**hf_processor_mm_kwargs)["max_crops"]
        embedded = [config.image_patch_id, config.image_col_id, config.image_start_token_id,
                    config.low_res_image_start_token_id, config.frame_start_token_id,
                    config.image_end_token_id, config.frame_end_token_id, config.image_low_res_id]

        def image_replacement(item_idx: int):
            image = exif_transpose(mm_items.get_items("image", ImageProcessorItems).get(item_idx))
            size = image_size(image)
            grid = self.info.get_image_grid(size.width, size.height, max_crops)
            return PromptUpdateDetails.select_token_ids(image_token_ids(grid, config), embedded)

        def video_replacement(item_idx: int):
            _, metadata = mm_items["video"][item_idx]
            _, timestamps = self.info.video_frame_plan(metadata, hf_processor_mm_kwargs)
            return PromptUpdateDetails.select_token_ids(
                video_token_ids(timestamps, config, tokenizer, self.info.get_tokens_per_frame()), embedded)

        return [
            PromptReplacement(modality="image", target=[vocab[IMAGE_PROMPT]],
                              replacement=image_replacement),
            PromptReplacement(modality="video", target=[vocab[VIDEO_PROMPT]],
                              replacement=video_replacement),
        ]


def _to_uint8(pixel_values: torch.Tensor) -> torch.Tensor:
    """The processor's normalized pixels back as the uint8 values they were made from, a quarter the
    size to send to the engine; the model normalizes them again."""
    return ((pixel_values + 1) * 127.5).round().clamp(0, 255).to(torch.uint8)
