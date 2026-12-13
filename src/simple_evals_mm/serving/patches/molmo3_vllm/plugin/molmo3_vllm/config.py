# SPDX-License-Identifier: Apache-2.0
"""The transformers Molmo3 config, completed with the settings the vLLM model reads.

transformers supports one Molmo3 architecture and hard-codes its settings in the model, so
`config.json` leaves them out. The vLLM model reads them off the config, so `Molmo3VllmConfig`
fills them in.
"""
try:
    from transformers import Molmo3Config
except ImportError as e:
    raise ImportError(
        "molmo3-vllm needs transformers>=5.26 for Molmo3. It has to be installed after the package, "
        "as its own step: pip install 'transformers>=5.26' (see the README)") from e

#: Extended grounding tokens minted after the 152064-row vocabulary, in id order. PATCH and
#: CENTER_PATCH carry one extra slot for the end-of-points class.
N_PATCH_TOKENS = 32768
N_SUBPATCH_TOKENS = 9

#: Settings the transformers model hard-codes, under the names the vLLM model reads them by
FIXED = dict(
    add_image_features=False,
    bi_directional_attn="continuous_image_tokens",
    box3d_format="plain",
    center_patch_can_be_eop=False,
    continuation_stop_argmax=True,
    dist_scale="m",
    embed_location=True,
    end_of_points_class="zero",
    grounding_token_format="extended",
    include_point_number="no_space_id_last",
    input_points_eop=True,
    is_mm_prefix_lm=True,
    keep_pointing_bias=0.0,
    mask_patches=False,
    normal_format="flag",
    patch_locations_as_classifier=True,
    rotate_segment_q="to_token",
    segmentation_min_component=0.0,
    self_closing_tags=True,
    shared_low_high_embedding=True,
    subpatch_k_predictor="mlp_conv",
    subpatch_pos_embed=True,
    support_segmentation=True,
    token_prediction_rotary="one_d",
    use_frame_special_tokens=True,
    use_segmentation_label=True,
    forbid_repeated_center_patch=True,
    extended_patch_tokens=N_PATCH_TOKENS,
    extended_subpatch_tokens=N_SUBPATCH_TOKENS,
    extended_center_patch_tokens=N_PATCH_TOKENS,
)

FIXED_VIT = dict(num_key_value_heads=16)
FIXED_ADAPTER = dict(pooling_attention_mask=True, num_key_value_heads=16, positional_embeddings=9,
                     pooling_out_layer=False, post_norm=False, post_norm_eps=1e-6)
FIXED_TEXT = dict(additional_vocab_size=128, qkv_bias=False, use_qk_norm=True, qk_norm_type="qwen3", norm_after=False,
                  rope_scaling_layers=None)

#: Image and video preprocessing constants, as transformers' processor fixes them
IMAGE_POOLING = (2, 2)
VIDEO_POOLING = (3, 3)


class Molmo3VllmConfig(Molmo3Config):
    """`Molmo3Config` plus the fixed settings above, registered for `model_type: molmo3`."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        for name, value in FIXED.items():
            if getattr(self, name, None) is None:
                setattr(self, name, value)
        vit, adapter, text = self.vision_config, self.adapter_config, self.text_config
        for sub, fixed in ((vit, FIXED_VIT), (adapter, FIXED_ADAPTER), (text, FIXED_TEXT)):
            for name, value in fixed.items():
                if not hasattr(sub, name):
                    setattr(sub, name, value)
        # The names the vLLM model reads, from the transformers config's
        vit.grid_size = vit.image_size[0] // vit.patch_size
        text.rope_theta = text.rope_parameters["rope_theta"]
        vit.image_default_input_size = tuple(vit.image_size)
        vit.image_patch_size = vit.patch_size
        vit.image_num_pos = vit.grid_size ** 2
        vit.image_num_patch = (vit.grid_size, vit.grid_size)
        adapter.vit_layers = list(adapter.vision_feature_layer)
        adapter.hidden_size = vit.hidden_size
        adapter.text_hidden_size = text.hidden_size
        text.layer_norm_eps = text.rms_norm_eps
        self.center_point_id = self.center_patch_id
        self.image_high_res_id = self.image_patch_id
        self.token_prediction_rotary_theta = self.pointer_rope_theta

    @property
    def vocab_size(self) -> int:
        return self.text_config.vocab_size

    @property
    def vit_config(self):
        return self.vision_config

    @property
    def patch_location(self) -> int:
        return self.subpatch_location_size

    @property
    def subpatch_hidden(self) -> int:
        return self.subpatch_hidden_size

    @property
    def n_locations(self) -> int:
        return self.patch_location ** 2

    @property
    def vit_feature_dim(self) -> int:
        return self.vision_config.hidden_size * len(self.adapter_config.vision_feature_layer)

    @property
    def subpatch_dim(self) -> int:
        return self.subpatch_hidden or self.vit_feature_dim

    @property
    def hidden_size(self) -> int:
        return self.text_config.hidden_size

    @property
    def num_attention_heads(self) -> int:
        return self.text_config.num_attention_heads

    @property
    def num_key_value_heads(self) -> int:
        return self.text_config.num_key_value_heads

    @property
    def head_dim(self) -> int:
        return self.text_config.head_dim

    @property
    def num_hidden_layers(self) -> int:
        return self.text_config.num_hidden_layers

    @property
    def max_position_embeddings(self) -> int:
        return self.text_config.max_position_embeddings

    @property
    def first_extended_token_id(self) -> int:
        """Id of `<|PATCH_0|>`, one past the last embedding row (`vocab_size` counts them all)."""
        return self.vocab_size

    @property
    def extended_token_layout(self) -> dict:
        """`{kind: (first_id, count)}` in absolute ids, in mint order."""
        counts = (("PATCH", self.extended_patch_tokens + 1),
                  ("SUBPATCH", self.extended_subpatch_tokens),
                  ("LOC", self.n_locations),
                  ("MASK", 1),
                  ("CENTER_PATCH", self.extended_center_patch_tokens + 1))
        layout, first = {}, self.first_extended_token_id
        for kind, count in counts:
            layout[kind] = (first, count)
            first += count
        return layout

    @property
    def extended_eop_token_id(self) -> int:
        return self.extended_token_layout["PATCH"][0] + self.extended_patch_tokens

    @property
    def extended_mask_token_id(self) -> int:
        return self.extended_token_layout["MASK"][0]

    @property
    def uses_extended_grounding_tokens(self) -> bool:
        return self.grounding_token_format == "extended"

    @property
    def num_extended_tokens(self) -> int:
        return sum(count for _, count in self.extended_token_layout.values())


def register_config() -> None:
    from transformers import AutoConfig
    from vllm.transformers_utils.config import _CONFIG_REGISTRY
    AutoConfig.register("molmo3", Molmo3VllmConfig, exist_ok=True)
    # vLLM then uses this class even with --trust-remote-code, which would otherwise pick a
    # checkpoint's remote-code Molmo3Config
    _CONFIG_REGISTRY["molmo3"] = Molmo3VllmConfig
