# Local models (vLLM, SGLang)

**When**: open weights or an in-house checkpoint on your own GPUs. **Needs**: the engine installed in its **own**
venv (vLLM and SGLang are not dependencies of this repository), the model in the Hugging Face cache or a local
directory, and network access from the evaluation process to the server.

## 1. Install the engine once

vLLM:

```bash
uv venv /path/to/vllm-venv --python 3.12 && uv pip install \
    --python /path/to/vllm-venv/bin/python vllm
```

SGLang:

```bash
uv venv /path/to/sglang-venv --python 3.12 && uv pip install \
    --python /path/to/sglang-venv/bin/python "sglang[all]"
```

Any version works; `sem serve` records the engine build in the server manifest, so jobs on different builds are told
apart.

## 2. Serve, then run against the manifest

```bash
# terminal 1 (or a background process): launches the engine and writes the manifest when
# it is ready
sem serve vllm Qwen/Qwen3.8-27B --engine-venv /path/to/vllm-venv \
    --dp 8 \
    --manifest jobs/_servers/qwen38.json -- --reasoning-parser qwen3
# terminal 2
sem run -m vllm/Qwen/Qwen3.8-27B -d hakushobench,mmmu \
    --server jobs/_servers/qwen38.json \
    -n 256 --job-name qwen38-27b__served
```

- `sem serve vllm|sglang MODEL`: `--dp` / `--tp` data / tensor parallelism; arguments after `--` go to the engine
  as they are (recorded in the manifest). A **reasoning model needs the engine's reasoning parser**
  (`--reasoning-parser ...`): a thinking trace left in the answer stops the run with an error instead of being
  graded. LLM-jp's Harmony models are the exception: simple-evals-mm splits their channels
  itself ([LLM-jp models](llm-jp.md)).
- `--server MANIFEST` gives the run the base URL and the server's identity (engine, patches, model files, chat
  template); the job locks its digest, so a resume against another server is refused.
- A served engine has no rate limit: use a high `-n` (128-256).
- `sem serve` restarts an engine that stops answering `/health`.

Without `sem serve` (a server you started yourself): `--base-url http://host:port/v1` (or `VLLM_BASE_URL` /
`SGLANG_BASE_URL`). The job then records less about the server, and the leaderboard does not accept it.

## Model settings

A model with a preset (`sem models list`) gets its recommended sampling. A checkpoint without one (an in-house
model) takes a **family** preset: `--preset qwen3.8` (the family's settings; `sem models list` ends with the
families) or `--preset none` (the engine's defaults), plus `--temperature` / `--top-p` / `--top-k` / `--model-arg k=v` as needed. Everything is recorded.

### Qwen4-35B-A3B

No SGLang release supports Qwen4 yet (1.0.0 does not): install SGLang from the head of PR #55182, pinned by commit, in
its own venv.

```bash
SG=git+https://github.com/sgl-project/sglang
REV=b69214f35e86050e9e7663fefb0836c2b630b323
V=/path/to/sglang-qwen4-venv
uv venv $V --python 3.12 && uv pip install \
    --python $V/bin/python "sglang @ $SG@$REV#subdirectory=python"
```

The tokenizer is remote code (`Qwen4Tokenizer`, which renders the conversation in Python and needs
`--trust-remote-code`). The snapshot has no top-level chat template, so `sem serve` is given the model's own
`tokenizer-compat/chat_template.jinja` (recorded; `Qwen4Tokenizer` renders the same text from `encoding_qwen4.py`,
whose hash the manifest also records). The efforts are the card's: `off`, `low`, `high` (default) and `xhigh`.

```bash
SNAP=$HF_HOME/hub/models--Qwen--Qwen4-35B-A3B/snapshots
SNAP=$SNAP/849378c8db0d4537b7c6731738147378729d8920
sem serve sglang Qwen/Qwen4-35B-A3B --engine-venv /path/to/sglang-qwen4-venv --dp 8 \
    --chat-template $SNAP/tokenizer-compat/chat_template.jinja \
    --manifest jobs/_servers/qwen4.json -- --trust-remote-code --reasoning-parser qwen4
```

### Inkling 2 Mini and Inkling 2 Small

Both run on SGLang from PR #51926 (merged after the 0.5.x releases), pinned by commit, in their own venv:

```bash
SG=git+https://github.com/sgl-project/sglang
REV=b736e624fec767d239a49b581578fe2da45154dc
V=/path/to/sglang-inkling-venv
uv venv $V --python 3.12 && uv pip install \
    --python $V/bin/python "sglang @ $SG@$REV#subdirectory=python"
```

The experts are NVFP4 and need expert parallelism equal to tensor parallelism (the model refuses SGLang's data
parallelism). Inkling 2 Small (594B, 17B active; the NVFP4 checkpoint is about 390 GB) runs on one node of 8 H200:

```bash
sem serve sglang thinkingmachines/Inkling-2-Small \
    --engine-venv /path/to/sglang-inkling-venv --tp 8 \
    --manifest jobs/_servers/inkling2small.json \
    -- --ep-size 8 --reasoning-parser inkling --enable-multimodal
```

Hopper has no FP4 tensor cores: there SGLang runs the experts through Marlin (the FP4 weights dequantized to BF16,
the activations rounded to their NVFP4 values first), an emulation of the native Blackwell numerics, not a bit-exact
copy. The efforts are the chat template's `reasoning_effort` (`none` to `max`; `xhigh` and `max` are the same 0.99,
default `high`); neither the card nor the generation config recommends sampling, so the preset uses temperature 1.0
(Inkling 2 Mini's generation config).

### DeepSeek-V4.1-Flash-1214

DeepSeek-V4.1-Flash-1214 (763B in total, image and text input) has the architecture, config and tokenizer of
DeepSeek-V4.1-Flash. It runs on the Qwen4 build of SGLang above (commit b69214f), which already supports
`deepseek_v41`. The checkpoint is about 510 GB: FP8 dense weights (32 x 32 blocks with UE8M0 scales) and FP4
routed experts. It runs on one node of 8 H200:

```bash
sem serve sglang deepseek-ai/DeepSeek-V4.1-Flash-1214 \
    --engine-venv /path/to/sglang-qwen4-venv --tp 8 --health-timeout 7200 \
    --manifest jobs/_servers/dsv41-1214.json \
    -- --ep-size 8 --reasoning-parser deepseek-v41 \
    --moe-runner-backend flashinfer_mxfp4 \
    --mem-fraction-static 0.78 --max-running-requests 128
```

With SGLang's default memory fraction the KV pool takes all but about 4 GB of each GPU, and the first batch with long
prompts runs out of memory in the sparse-attention indexer (its prefill logits); 0.78 leaves room for it.

SGLang builds the prompt with DeepSeek's `deepseek-recipe` library (0.2.0), the encoding of the model's `encoding/`
folder; it does not use the snapshot's Jinja template, which the card calls a reference only. `thinking` comes from
the chat-template arguments and the effort from the request's `reasoning_effort`: `low`, `high` and `max` are the
budgets 50, 75 and 100 of the prompt's `Reasoning Effort` line (default `high`). The card recommends temperature
1.0 and top_p 1.0; the preset sends both.

Hopper has no FP4 tensor cores: there the `flashinfer_mxfp4` backend multiplies the MXFP4 expert weights with BF16
activations (W4A16), while DeepSeek's reference kernels and Blackwell quantize the activations to FP8 first. The
outputs are close to the reference numerics, not bit-exact. The engram tables (about 189 GiB) are sharded over the
8 GPUs. Their NVLink check reads `CUDA_VISIBLE_DEVICES` as integer indices: where the scheduler sets GPU UUIDs (ABCI),
every rank fails at start-up, so set e.g. `export CUDA_VISIBLE_DEVICES=0,1,2,3,4,5,6,7` before serving.

### Molmo3-8B

Ai2's Molmo3-8B: VLM training on Ai2's open data and code, over an open-weight LLM (Qwen3-8B) and the SigLIP 2
vision encoder. SGLang does not support it; it runs on vLLM 0.26.0 with vllm-omni 0.26.0 and Ai2's molmo3-vllm
plugin, which simple-evals-mm carries as the `molmo3_vllm` patch (commit 8f1c319, its files hashed in the server
manifest; nothing is installed for it). Molmo3 needs transformers 5.26, installed in a second step as the plugin's
README says (vllm-omni's `diffusers` pin then reports a conflict, which Molmo3 does not touch):

```bash
V=/path/to/vllm-molmo3-venv
uv venv $V --python 3.12 && uv pip install \
    --python $V/bin/python vllm==0.26.0 vllm-omni==0.26.0 einops
uv pip install --python $V/bin/python "transformers==5.26.*"
```

`-- --omni` makes `sem serve` launch `vllm-omni serve` (plain `vllm serve` cannot carry the model's grounding
heads). The snapshot's chat template refuses a system message (HLE, AA-Omniscience send one), so the server is given
`serving/templates/molmo3_system_in_user.jinja`: the same template, with a leading system message prepended to the
first user message. The original also refuses two consecutive messages of one role ("Conversation roles must
alternate"; OpenAI-MRCR's conversations open with two user messages, the examples then the first ask): the template
merges them into one turn, their contents joined by a blank line. Any conversation without a system message whose
roles alternate renders exactly as with the original. Two server-side `--model-arg`
keys set the image preprocessing: `max_crops=24` (the checkpoint's default is 8; the card evaluates with 24) and
`uint8_resize=false` (the float32 resize of training instead of the plugin's faster uint8 one):

vLLM's data parallelism does not start under vllm-omni (`sem serve` refuses `--dp` above 1 with `--omni`):
vllm-omni replicates the model's stage itself, one replica per GPU, given as `--stage-overrides` after `--`.
`CUDA_VISIBLE_DEVICES` must list integer indices: given GPU UUIDs (as some schedulers set it, ABCI among them),
vllm-omni's start-up lock takes every replica for device 0 and they time out one after another. Set it before
serving, e.g. `export CUDA_VISIBLE_DEVICES=0,1,2,3,4,5,6,7`.

```bash
sem serve vllm allenai/Molmo3-8B --engine-venv /path/to/vllm-molmo3-venv \
    --patch molmo3_vllm \
    --chat-template src/simple_evals_mm/serving/templates/molmo3_system_in_user.jinja \
    --model-arg max_crops=24 --model-arg uint8_resize=false \
    --manifest jobs/_servers/molmo3.json -- --omni \
    --stage-overrides '{"0": {"num_replicas": 8, "devices": "0,1,2,3,4,5,6,7"}}'
```

A job passes the same `--model-arg` values (checked against the manifest):

```bash
sem run -m vllm/allenai/Molmo3-8B -d countbenchqa,charxiv \
    --server jobs/_servers/molmo3.json \
    --model-arg max_crops=24 --model-arg uint8_resize=false -n 128
```

The preset is greedy (the card's examples and `generation_config.json`) with no effort control: Molmo3 does not
think and answers briefly. Its context is 16,384 tokens (`max_position_embeddings`), so long-context tasks
(LongBench v2, MRCR, GraphWalks, AA-LCR) mostly exceed it, and an image takes up to about 2,800 tokens at 24 crops.
A request that leaves no room for the output is re-sent with the room left (vLLM checks the prompt text first, then
lowers max_tokens to the room the images leave; [Inference settings](../reference/inference-settings.md)), so
prompts with many images (MuirBench, GDP.pdf) are answered unless the whole input is over 16,384 tokens.

### Molmo2-8B

Ai2's Molmo2-8B, Molmo3's predecessor: the same recipe over Qwen3-8B and SigLIP 2, for images, multi-image and
video. Unlike Molmo3, it is in vLLM's own model registry (`Molmo2ForConditionalGeneration`), so it runs on plain
`vllm serve` with no vllm-omni; the image processor is the checkpoint's remote code (`--trust-remote-code`). The
Molmo3 venv above (vLLM 0.26.0, transformers 5.26) serves it, so both models run on one engine build.

The snapshot's chat template refuses a system message and two consecutive messages of one role, as Molmo3's does,
so the server is given `serving/templates/molmo2_system_in_user.jinja`: Molmo2's template with the same two changes
(a leading system message prepended to the first user message, consecutive messages of one role joined by a blank
line). Everything else is the original's: the images of the whole conversation come before the first turn ("Image
1", "Image 2", ... before each when there are several), and an assistant turn of the history is preceded by a space.
The report evaluates images with up to 24 crops (the checkpoint's default is 8), so the server gets
`--model-arg max_crops=24`; an image then takes up to about 2,800 tokens, as with Molmo3. vLLM 0.26 needs the
`vllm_molmo2_max_crops` patch for it: `max_crops` is a call-time option of the checkpoint's processor, so vLLM builds
the processor without it and passes it to the processor call only, while vLLM's Molmo2 code counts the crops from the
processor's own `max_crops` (still 8). Every image larger than 8 crops then fails with HTTP 500 (`assert
sum(num_crops) == len(processed_outputs["pixel_values"])`). The patch (vLLM's `molmo2.py` with one method added)
gives the image processor the requested value; without `max_crops` it changes nothing. vLLM 0.35 has the same code.

vLLM's data parallelism works here (`--dp 8`); with GPU UUIDs in `CUDA_VISIBLE_DEVICES`, set integer indices first,
as above. vLLM refuses to start with its default `--max-num-batched-tokens` (8,192), below the largest multimodal
item it profiles (a video, 31,872 tokens), so it is raised to 32,768:

```bash
sem serve vllm allenai/Molmo2-8B --engine-venv /path/to/vllm-molmo3-venv --dp 8 \
    --patch vllm_molmo2_max_crops \
    --chat-template src/simple_evals_mm/serving/templates/molmo2_system_in_user.jinja \
    --model-arg max_crops=24 --manifest jobs/_servers/molmo2.json \
    -- --trust-remote-code --max-num-batched-tokens 32768
```

A job passes the same `--model-arg` value (checked against the manifest):

```bash
sem run -m vllm/allenai/Molmo2-8B -d countbenchqa,muirbench \
    --server jobs/_servers/molmo2.json --model-arg max_crops=24 -n 128
```

The preset is greedy (the report's inference setting) with no effort control. The context is 36,864 tokens
(`max_position_embeddings`, the report's long-context training length), so the default output limit is 36,864
tokens and each request is refitted to the room its input leaves; long-context tasks over it score 0 as usual.

### Muse Glimmer 1.5 30B

Meta's Muse Glimmer 1.5 (29.6B dense, a perception encoder for images and video, 1,048,576-token context) changes
the vision encoder's 2D position encoding (`use_ij_pos_encoding`), which no vLLM release supports yet: the
`muse_glimmer` model of vLLM 0.32 has no such option (1.0's encoding). The model's Getting Started guide points to the
draft vLLM PR #75696 (one file, `vllm/model_executor/models/muse_glimmer.py`). Install vLLM from its head, pinned by
commit, on the precompiled wheel of its merge base with main (0baddc7, CUDA 13.2), in its own venv:

```bash
V=/path/to/vllm-museg15-venv
SRC=/path/to/vllm  # git clone https://github.com/vllm-project/vllm.git
git -C $SRC fetch origin pull/75696/head
git -C $SRC checkout 9a768a06047ee64ea7c9b8598d4f3c67e3174162
uv venv $V --python 3.12 && uv pip install --python $V/bin/python \
    --extra-index-url https://download.pytorch.org/whl/cu132 \
    torch==2.14.0 torchvision==0.29.2 torchaudio==2.11.1 \
    -r $SRC/requirements/build/cuda.txt
BASE=0baddc70506291acb8871dd02b444fe83e13fa4f
WHL=vllm-0.36.0rc1.dev259%2Bg0baddc705-cp311-abi3-manylinux_2_28_x86_64.whl
export VLLM_USE_PRECOMPILED=1
export VLLM_PRECOMPILED_WHEEL_LOCATION=https://wheels.vllm.ai/$BASE/$WHL
uv pip install --python $V/bin/python --no-build-isolation $SRC \
    --extra-index-url https://download.pytorch.org/whl/cu132
```

The BF16 checkpoint fits one GPU, so one replica per GPU of an 8-GPU node. The reasoning (the template's `to=self`
channel) is split by vLLM's `muse_glimmer` parser:

```bash
sem serve vllm meta-models/Muse-Glimmer-1.5-30B \
    --engine-venv /path/to/vllm-museg15-venv --dp 8 \
    --manifest jobs/_servers/museg15.json -- --reasoning-parser muse_glimmer
```

The efforts are the chat template's `reasoning_effort`: `low`, `medium`, `high` and `xhigh` (reasoning strength 8,
32, 256 and 512; the card's and the template's default is `xhigh`, as is the preset's). The card recommends
temperature 1.0, top_p 0.95 and top_k 64. The template writes `Current date: <today>` into the system message unless
`current_date` is given; the preset sends the fixed date of the LLM-jp-4.1 models (`2026-10-01`), so a job resumed on
another day sends the same prompt.

### Amazon Ergo

Amazon's Ergo 1.0 (1.1T in total, 55B active; text only; 1M tokens of context, up to 128K of output) runs on vLLM
0.36.0, which added it with Hopper kernels for its MXFP4 experts. `Amazon-FMR/Ergo` is the card's default
checkpoint (626 GB): the routed experts are MXFP4 and everything else BF16, quantized from `Amazon-FMR/Ergo-bf16`
(Amazon also publishes MXFP8, 1.17 TB, and BF16, 2.22 TB, which do not fit one node). It runs on one node of 8 H200
with expert parallelism:

```bash
V=/path/to/vllm-0.36-venv
uv venv $V --python 3.12 && uv pip install --python $V/bin/python vllm==0.36.0 \
    --extra-index-url https://download.pytorch.org/whl/cu132 \
    --index-strategy unsafe-best-match
```

```bash
sem serve vllm Amazon-FMR/Ergo --engine-venv /path/to/vllm-0.36-venv --tp 8 \
    --manifest jobs/_servers/ergo.json \
    -- --enable-expert-parallel --reasoning-parser ergo
```

vLLM selects Ergo's own prompt encoder (`tokenizer_mode` `ergo`), which renders the same format as the snapshot's
chat template (recorded, and passed as usual) but does not read it; the server's probe pins what it renders. Hopper
has no FP4 tensor cores: vLLM multiplies the MXFP4 experts with FP8 activations (W4A8), not the native Blackwell
numerics. Ergo always reasons unless `enable_thinking` is false: the efforts are `high` (default) and `none`. The
preset sends the card's sampling, temperature 1.0 and top_p 0.99; the card's maximum output is 131,072 tokens,
which a job sets with `--max-output-tokens 131072`. SGLang 1.0.1 has Ergo, but its MXFP4 kernels need Blackwell.

### Mistral 5 Flash Preview

Mistral's NemoChonk-Flash-422B-A24B-Preview ("Mistral 5 Flash", 422B in total, 24B active; text and image input;
1M tokens of context) is a Mistral-format checkpoint (`params.json`, `tekken.json`; the routed experts MXFP4, about
258 GB). vLLM 0.36.0 does not have it; vLLM's main branch does since PR #75326. Install the nightly wheel of a main
commit, pinned, in its own venv:

```bash
V=/path/to/vllm-mistral5-venv
REV=38360287b4a048aad89c34e0d4056582662b9b52
uv venv $V --python 3.12 && uv pip install --python $V/bin/python \
    "vllm==0.36.0rc1.dev866+g38360287b" \
    --extra-index-url https://wheels.vllm.ai/$REV \
    --extra-index-url https://download.pytorch.org/whl/cu132 \
    --index-strategy unsafe-best-match --prerelease=allow
```

The card's command serves it with `--tokenizer-mode mistral`: `mistral_common` renders the prompt from `tekken.json`
(there is no Jinja template), so `sem serve` passes no `--chat-template` and records `tekken.json`'s sha256 and the
`mistral_common` version in its place; vLLM then refuses `chat_template_kwargs` in a request, and the preset sends
none. One replica needs four H200, so one node serves two:

```bash
sem serve vllm mistralai/NemoChonk-Flash-422B-A24B-Preview \
    --engine-venv /path/to/vllm-mistral5-venv --dp 2 --tp 4 \
    --manifest jobs/_servers/mistral5flash.json -- --tokenizer-mode mistral \
    --config-format mistral --load-format mistral --reasoning-parser mistral
```

The efforts are the request's `reasoning_effort`: `low`, `high` (the card's default) and `max`; thinking cannot be
turned off. The preset sends the card's sampling: temperature 1.0, top_p 1.0 and min_p 0.005. The card's MTP
speculative decoding is not used.

### Nemotron 3.5 Super VL

NVIDIA's Nemotron 3.5 Super VL (120B in total, 12B active: a Mamba-2 / attention hybrid MoE with a C-RADIO vision
encoder; images and video; up to 1M tokens of context) is in vLLM's model registry (`NemotronH_Omni_Reasoning_V3`;
the card names vLLM 0.32 and later). It runs on vLLM 0.35.0 with no patch. The BF16 checkpoint (about 249 GB) needs
four H200 for one replica, so one node of 8 H200 serves two (`--dp 2 --tp 4`); the image processor is the
checkpoint's remote code (`--trust-remote-code`), and the reasoning is split by vLLM's `nemotron_v3` parser:

```bash
sem serve vllm nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16 \
    --engine-venv /path/to/vllm-venv --dp 2 --tp 4 \
    --manifest jobs/_servers/nemotron35.json \
    -- --trust-remote-code --reasoning-parser nemotron_v3
```

The efforts are the chat template's `enable_thinking`: `none` (off) and `high` (on, the template's default). The
card's third level, "on (medium)", sets `medium_effort` as well; it is not an effort here, and runs with
`--model-arg extra_body='{"chat_template_kwargs": {"enable_thinking": true, "medium_effort": true}}'`.
The preset sends the card's general sampling (temperature 1.0, top_p 0.95, as in `generation_config.json`) for
every task: vision tasks also run at it, although the card suggests temperature 0.6 for vision (`--temperature 0.6`
runs that setting). The card's serving
examples limit a request to one image (memory at 1M tokens of context); vLLM's default (999 per prompt) is kept, so
multi-image tasks run. An image takes 256 to 3,328 tokens (1,024 to 13,312 patches of 16 px, downsampled by 2 x 2).
The card's MTP speculative decoding is not used.

## On a cluster

Serve and run in the same batch job, so the server stops with it. `pbs/run_eval.sh` is a PBS example: it starts
`sem serve` in the background, waits for the manifest, runs `sem run --server` and stops the server:

```bash
VENV=/path/to/vllm-venv
JOB_NAME=qwen38-27b__served MODEL=vllm/Qwen/Qwen3.8-27B DATASETS="hakushobench mmmu" \
  CONCURRENCY=256 \
  SERVE="vllm Qwen/Qwen3.8-27B --engine-venv $VENV --dp 8 -- --reasoning-parser qwen3" \
  sh pbs/run_eval.sh
```

**Load the model once.** One server can serve any number of `sem run` jobs: effort, sampling, datasets and `-l` are
request settings, so only server-side options (engine arguments, `--dp` / `--tp`, patches, the chat template, a
server-side `--model-arg`) need a new server. `EFFORTS="low xhigh"` in `pbs/run_eval.sh` runs one job per effort
(`JOB_NAME__low`, `JOB_NAME__xhigh`) against the same server; otherwise start `sem serve` once and run several
`sem run --server MANIFEST` in the background. If loading takes over an hour, raise `sem serve --health-timeout`
(seconds, default 3600).

Compute nodes without internet: download the data first on a login node (`sem datasets download -d ...`) and keep
the model in the shared Hugging Face cache (`HF_HOME`).
