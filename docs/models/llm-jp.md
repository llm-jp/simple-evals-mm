# LLM-jp models

**When**: evaluating LLM-jp-4-VL (vision-language) or LLM-jp-4.1 thinking (text) checkpoints, released or in
development, on your own GPUs. Both follow [Local models](local-models.md) (`sem serve`, then `sem run --server`);
this page has the model-specific parts. The leaderboard rows LLM-jp-4-VL 9B and LLM-jp-4.1 8B thinking were made this
way.

| | LLM-jp-4-VL 9B | LLM-jp-4.1 8B thinking |
|---|---|---|
| Architecture | `LLMjpVLModel`, custom code | Llama, custom tokenizer |
| SGLang | 0.5.23 with the serving patch `llmjpvl_sglang` (in this repository) | any recent version, `--trust-remote-code` |
| vLLM | not yet (a plugin is being prepared in llm-jp/llmjpvl) | 0.32; or 0.30 + llm-jp-vllm (the cookbook's setup) |
| Without an engine | `sem serve hf` | – |
| Preset | `llm-jp-vl`: greedy, effort medium | `llm-jp-4-text`: temperature 0.7, top_p 0.9 (the llm-jp-4-cookbook's setting), effort medium |

## Reasoning (Harmony)

Both models answer in the Harmony format (`<|channel|>analysis` for the reasoning, `<|channel|>final` for the answer,
the same tokens as gpt-oss). The presets ask the server to keep the special tokens (`skip_special_tokens: false`) and
**simple-evals-mm splits the channels itself**, so no reasoning parser is needed on the server, unlike other reasoning
models. A server-side split works too and gives the same results: SGLang `--reasoning-parser gpt-oss`, or vLLM 0.30 +
llm-jp-vllm `--reasoning-parser llmjp4 --reasoning-parser-plugin llm_jp_vllm.llmjp4`.

The effort (`--effort low|medium|high`) is Harmony's reasoning effort.

### The date in the system message

LLM-jp-4.1's chat template writes `Current date: <today>` into the system message when no date is given (Jinja
`strftime_now`), so the same job run on another day would send a different prompt. simple-evals-mm always passes the
date explicitly, and the job records it:

| Model | Default | Where it comes from |
|---|---|---|
| LLM-jp-4.1 thinking (`llm-jp-4-text`) | `Current date: 2026-10-01` | a fixed date for every run (the preset) |
| LLM-jp-4-VL (`llm-jp-vl`) | no date line | its chat template has none |
| LLM-jp-4.1-VL (`llm-jp-4.1-vl`) | `Current date: 2026-10-01` | the 4.1 template (as the 4.1 thinking models) |

- Another date: `--model-arg date=2026-11-19`; no date line: `--model-arg date=none`. Either changes the prompt, so the
  job is not comparable with one made with the default (`sem jobs compare` shows it).
- When comparing with an evaluation outside simple-evals-mm (for example llm-jp-4-cookbook or swallow-evaluation-instruct
  with the template's default), the prompts differ by this line: those runs use the day they ran.

## LLM-jp-4.1 8B thinking

SGLang (dp 8 = one replica per GPU of an 8-GPU node):

```bash
sem serve sglang llm-jp/llm-jp-4.1-8b-thinking \
    --engine-venv /path/to/sglang-venv --dp 8 \
    --manifest jobs/_servers/llmjp41.json -- --trust-remote-code
```

Then run the text benchmarks against it:

```bash
sem run -m sglang/llm-jp/llm-jp-4.1-8b-thinking \
    --server jobs/_servers/llmjp41.json --effort medium \
    -d aime26,gpqa,ifbench,livecodebench,jamcqa -n 128 --max-output-tokens 65536 \
    --dataset-arg livecodebench.allow_exec=true --job-name llmjp41-8b__medium__text
```

- **vLLM 0.32**: `sem serve vllm ...` with the same arguments, and `-m vllm/llm-jp/llm-jp-4.1-8b-thinking`.
- **vLLM 0.30 + llm-jp-vllm**: add the reasoning-parser arguments above after `--`. vLLM 0.30 refuses a request whose
  output limit plus prompt exceeds the 64k context (every request fails with `context_overflow`), so pass
  `--max-output-tokens 63488`. vLLM 0.32 and SGLang shorten the limit to fit instead.
- **A checkpoint in development** (a local directory or another Hugging Face id) has no preset of its own: add
  `--preset llm-jp-4-text`, which gives it the same settings.
- **HLE-Diamond and JFinBench** contain questions with images. A text-only model runs their text-only versions,
  `hle_diamond_text` (728 of 1,000) and `jfinbench_text` (309 of 321, needs the rebuilt JFinBench data,
  [Task setup](../task_setup.md)); the leaderboard marks those cells `*` and leaves them out of Overall.

The preset's sampling (0.7 / 0.9) was chosen in a sweep on 200 questions of five text tasks: the sampled settings
scored about 3.5 points above greedy, and greedy cut off the most answers at the output limit.

## LLM-jp-4-VL 9B

Serve it with the patch:

```bash
sem serve sglang llm-jp/llm-jp-4-vl-9b \
    --engine-venv /path/to/sglang-0.5.23-venv \
    --patch llmjpvl_sglang --dp 8 --manifest jobs/_servers/llmjp4vl.json -- \
    --trust-remote-code
```

Then run against it:

```bash
sem run -m sglang/llm-jp/llm-jp-4-vl-9b \
    --server jobs/_servers/llmjp4vl.json --effort medium \
    -d hakushobench,jgraphqa,cvqaja -n 128 --max-output-tokens 65536 \
    --job-name llmjp4-vl-9b__medium
```

- `--patch llmjpvl_sglang` loads the SGLang port of `LLMjpVLModel` without changing the installed SGLang; it is
  checked against SGLang 0.5.23 ([Serving internals](../reference/serving.md)).
- A checkpoint in development: `--preset llm-jp-vl`.
- On a cluster that loads a system cuDNN module, unload it for this model (use the cuDNN that comes with torch).
- Without SGLang: `sem serve hf llm-jp/llm-jp-4-vl-9b` and `-m hf/llm-jp/llm-jp-4-vl-9b` (the Hugging Face
  implementation, after `uv sync --frozen --extra hf-server`; slower; the default `--batch 1` keeps greedy outputs
  independent of batching).

## LLM-jp-4.1-VL 9B

`llm-jp/llm-jp-4.1-vl-9b-sft` has the architecture of LLM-jp-4-VL 9B on llm-jp-4.1-8b-thinking, so it is served the
same way (SGLang 0.5.23 with `--patch llmjpvl_sglang`). Its chat template is the 4.1 Harmony template: the identity
"LLM-jp-4" and a `Current date` line, which the preset fixes to the date of the 4.1 thinking models. The preset
(`llm-jp-4.1-vl` family) samples at temperature 1.0, top_p 0.97 (the maintainer's choice; the card's own quick eval
is greedy); effort `low` / `medium` (default) / `high`.

```bash
sem run -m sglang/llm-jp/llm-jp-4.1-vl-9b-sft \
    --server jobs/_servers/llmjp41vl.json --effort medium \
    -d hakushobench,mmmu_pro,gpqa -n 128 --max-output-tokens 65536 \
    --job-name llmjp41-vl-9b-sft__medium
```

- A 4.1-VL checkpoint in development: `--preset llm-jp-4.1-vl` (greedy, the fixed date).
- The card notes that `high` often reaches the output limit (64k context).

## Reproducing the leaderboard rows

Each row lists its jobs, commits and commands in its details on the [leaderboard](https://llm-jp.github.io/simple-evals-mm/)
(click the row). [Run a job](../jobs/run-a-job.md) explains the job names and resuming; on a PBS cluster,
`pbs/run_eval.sh` serves and runs in one batch job.
