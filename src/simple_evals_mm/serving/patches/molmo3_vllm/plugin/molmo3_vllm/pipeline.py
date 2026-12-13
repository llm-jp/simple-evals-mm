# SPDX-License-Identifier: Apache-2.0
"""Molmo3 stage topology for vllm-omni: one autoregressive stage, text plus grounding outputs."""

from vllm_omni.config.stage_config import (
    PipelineConfig,
    StageExecutionType,
    StagePipelineConfig,
)

MOLMO3_PIPELINE = PipelineConfig(
    model_type="molmo3",
    model_arch="Molmo3ForConditionalGeneration",
    stages=(
        StagePipelineConfig(
            stage_id=0,
            model_stage="language_model",
            execution_type=StageExecutionType.LLM_AR,
            input_sources=(),
            final_output=True,
            final_output_type="text",
            # NOT "text", even though this stage's user-facing output is text: the wire channel that
            # carries multimodal payloads is switched off for text stages
            # (worker/gpu_ar_model_runner.py:_build_multimodal_outputs returns None immediately), so
            # points and masks would be dropped with no error. `engine_output_type` also reaches an
            # unguarded OutputModality.from_string (outputs/output_processor.py:397), so it has to be
            # one of text/image/audio/latent -- of those, "latent" is the honest one for internal
            # model tensors, and it accumulates with CONCAT_DIM0 (what we want across decode steps)
            # and is not drained in DELTA mode. The payload's own key names stay free-form.
            engine_output_type="latent",
            owns_tokenizer=True,
            requires_multimodal_data=True,
        ),
    ),
)
