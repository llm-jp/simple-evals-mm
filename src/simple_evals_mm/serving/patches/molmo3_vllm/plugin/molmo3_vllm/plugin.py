# SPDX-License-Identifier: Apache-2.0
"""vLLM plugin hook that registers Molmo3 for vllm-omni in every process.

vllm-omni starts its stage subprocesses with `spawn`, so they never inherit a registration made in
the launching process. Entry-point plugins are the hook that does run there: vLLM loads
`vllm.general_plugins` from `EngineArgs`, `EngineCore.__init__` and worker init, and vllm-omni loads
`vllm_omni.general_plugins` from the same places.
"""


def register() -> None:
    from molmo3_vllm.config import register_config
    from molmo3_vllm.model import register as register_model
    from molmo3_vllm.tokenizer import install as install_tokenizer

    register_config()
    install_tokenizer()
    register_model()
