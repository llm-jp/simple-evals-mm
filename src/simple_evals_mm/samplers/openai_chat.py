"""The openai_chat_completions API format: OpenAI, Azure, OpenRouter (pinned to one provider) and OpenAI-compatible
servers (sglang, vLLM, serving/hf_server.py).

Retry behaviour is ported from the v0.4 samplers (sampler/openrouter_sampler.py, sglang_sampler.py):
  * 429: jittered backoff capped at 30 s, up to max_rate_limit_tries;
  * other transient errors (connection, timeout, 5xx, OpenRouter's upstream errors inside a 200, the known
    transient 400s): backoff min(2**n, 60) s, up to max_tries (OpenRouter / OpenAI 60, served engines 120);
  * 401/402/403/404 and other 400s fail at once (SamplerError, cause from errors.classify_error);
  * 413 (and requests over max_request_mb): images shrunk by 0.8 instead of spending a retry;
  * served engines: max_tokens is the server's context length unless --max-output-tokens is smaller; the server
    rejects a request whose input leaves less room (sglang / vLLM name the input length in the error), so it is re-sent
    once with max_tokens = context - input - 16 (below 256 tokens of room: context_overflow);
  * OpenRouter: max_tokens is the pinned endpoint's max_completion_tokens, which some endpoints set to the whole
    context; OpenRouter lowers it only by its own (low) estimate of the input, and the provider rejects input + max_tokens
    over the window. The same refit applies: the input length named in the error (the provider's, else OpenRouter's
    estimate), else the endpoint's context length and a conservative estimate of the input (UTF-8 bytes / 3, 4096 per
    image; vLLM's checks of the prompt text, which name characters or "at least" N tokens, count the text only: the
    engine lowers max_tokens to the room the images leave itself); at most 3 refits, each lower than the last. An input
    longer than the context stays context_overflow;
  * an upstream content refusal inside a 200 (OpenRouter error_type "content_policy_violation", or finish_reason
    "error" with a Gemini content stop as native_finish_reason, e.g. RECITATION): refused, not retried;
  * OpenRouter's 404 "No endpoints found" whose routing removed the pinned endpoint at its context-length step (by
    OpenRouter's estimate, input + max_tokens over the endpoint's context; errors.router_context_filtered): the same
    refit, from the conservative estimate, else from one no lower than the routing's (UTF-8 bytes / 4); no room:
    context_overflow;
  * the endpoint is gone (any other 404, OpenRouter "No endpoints found" / "No allowed providers", an upstream
    model-not-found inside a 200, a served engine refusing connections after every retry): endpoint_unavailable, not
    retried.
Per-request timeout: spec.request_timeout_s (served engines 6 h, APIs 3600 s; `--request-timeout-s`), passed to the
client explicitly. The SDK's own retries are off (max_retries=0): the loop above retries, so retries never multiply.
A dead served engine is not detected by the timeout: `sem serve`'s watchdog restarts it, the restart drops the open
connections, and the connection errors (refused / reset: APIConnectionError, errors.is_connection_error) end, after
the retries, as a connection failure the runner's circuit breaker counts.

Connection-level failures of a served engine (refused / reset / DNS) have their own wall-clock budget
(connection_budget_s, the job's retry.connection_budget_s, default 20 min: a watchdog restart plus the model load),
separate from max_tries: once it is spent the request ends as endpoint_unavailable (connection). With a `sem serve`
manifest (server_manifest_path), each connection failure re-reads it: a status "stopped: ..." (the server gave up)
ends the request at once as endpoint_unavailable, no further retries.

prepare() resolves the effective settings (samplers/base.py Sampler): OpenRouter's /models row (default_parameters,
canonical_slug, hugging_face_id) and the pinned endpoint row (max_completion_tokens); a served engine's /v1/models
(model id, root, max_model_len), its version and the model's generation_config.json.
"""

from __future__ import annotations

import base64
import functools
import json
import os
import random
import re
import threading
import time
import urllib.request
from io import BytesIO

from simple_evals_mm import errors
from simple_evals_mm.models import Image, Message, Response, Text, ToolCall
from simple_evals_mm.samplers.base import SAMPLING_FIELDS, Sampler, describe_data_url

OPENROUTER_HEADERS = {"HTTP-Referer": "https://github.com/llm-jp/simple-evals-mm", "X-Title": "simple-evals-mm"}
# Some providers return transient failures as 400 (Google AI Studio: "User location is not supported").
TRANSIENT_400 = ("User location is not supported", "The model is overloaded", "Internal error encountered")
_STANDARD = ("max_tokens", "max_completion_tokens", "messages", "model")

# (context, input tokens) of the served engines' overflow errors
_CTX_RES = (
    # sglang: "Requested token count exceeds the model's maximum context length of 8192 tokens. You requested a total
    # of 9000 tokens: 1000 tokens from the input messages and 8000 tokens for the completion."
    re.compile(r"maximum context length of (?P<ctx>\d+) tokens\. You requested a total of \d+ tokens: "
               r"(?P<inp>\d+) tokens from the input"),
    # vLLM: "This model's maximum context length is 8192 tokens. However, you requested 8192 output tokens and your
    # prompt contains 1000 input tokens, for a total of 9192 tokens."
    # vLLM 0.26 tokenizes at most (context - max_tokens + 1) tokens and says "at least" that many: a lower bound only,
    # doubled by _fit_max_tokens (else each refit lowers max_tokens by one token's worth and the refits run out)
    re.compile(r"maximum context length is (?P<ctx>\d+) tokens\. However, you requested \d+ output tokens and your "
               r"prompt contains (?P<atleast>at least )?(?P<inp>\d+) input tokens"),
    # vLLM, the input alone is too long (never refitted): "The input (293266 tokens) is longer than the model's context
    # length (262144 tokens)."
    re.compile(r"The input \((?P<inp>\d+) tokens\) is longer than the model\W{1,3}s context length \((?P<ctx>\d+) tokens\)"),
    # OpenRouter's own check, by its estimate of the input: "This endpoint's maximum context length is 262144 tokens.
    # However, you requested about 568372 tokens (306231 of text input, 262141 in the output)."
    re.compile(r"maximum context length is (?P<ctx>\d+) tokens\. However, you requested about \d+ tokens "
               r"\((?P<inp>\d+) of text input"),
)
# (context) of vLLM's check of the prompt TEXT before tokenizing (vLLM 0.26, renderers/params.py), which names its
# length in characters, not tokens: "This model's maximum context length is 16384 tokens. However, you requested 16384
# output tokens and your prompt contains 171 characters (more than 0 characters, which is the upper bound for 0 input
# tokens)." Both this check and the token check after it ("prompt contains [at least] N input tokens") see the prompt
# text only, each image a placeholder: the multimodal processor runs after them, and then vLLM itself lowers max_tokens
# to the context left by the whole input (images included; "Input length (N) exceeds model's maximum context length"
# when the input alone is over it). So the input of these two errors is the conservative estimate of the TEXT
# (_estimate_input_tokens(image_tokens=0)): with 4096 per image, 4 images of a 16k context left no room and the request
# was never sent (Molmo3-8B, MuirBench)
_CTX_CHARS_RES = (re.compile(r"maximum context length is (?P<ctx>\d+) tokens\. However, you requested \d+ output tokens "
                             r"and your prompt contains \d+ characters"),)
# (context, input + max_tokens) of an overflow error that names the total only: Moonshot (Kimi) "Your request exceeded
# model token limit: 1048576 (requested: 1066872)"; the input is the total minus the max_tokens sent
_TOTAL_RES = (re.compile(r"exceeded model token limit: (?P<ctx>\d+) \(requested: (?P<total>\d+)\)"),)
ESTIMATE_BYTES_PER_TOKEN = 3  # conservative: English ~4.5, Japanese ~3.6, code ~3.5 UTF-8 bytes per token
# OpenRouter's routing counts about 4 characters per token (3,149,742 bytes of English, 699,947 DeepSeek tokens, were
# routed as 710k-800k tokens): UTF-8 bytes / 4 is never below it, so a max_tokens fitted to it passes the routing's
# context-length step, and the provider, which counts exactly, accepts the request or names the overflow itself
ROUTER_BYTES_PER_TOKEN = 4
ESTIMATE_IMAGE_TOKENS = 4096


def _estimate_input_tokens(api_messages: list[dict], bytes_per_token: int = ESTIMATE_BYTES_PER_TOKEN,
                           image_tokens: int = ESTIMATE_IMAGE_TOKENS) -> int:
    """A conservative (high) estimate of a request's input tokens, for an overflow error that names no input length.
    `image_tokens` per image (0: the text only, as vLLM's text and token checks see it)."""
    n = 0
    for m in api_messages:
        c = m.get("content")
        parts = c if isinstance(c, list) else [{"type": "text", "text": c or ""}]
        for p in parts:
            if p.get("type") == "text":
                n += len((p.get("text") or "").encode()) // bytes_per_token + 1
            elif p.get("type") == "image_url":
                n += image_tokens
        n += 16 + len(json.dumps(m.get("tool_calls") or "").encode()) // bytes_per_token
    return n


def _fit_max_tokens(err: str, max_tokens: int, margin: int = 16, floor: int = 256, context: int | None = None,
                    estimate: int | None = None, overflow: bool = False, text_estimate: int | None = None):
    """max_tokens that fits the context given an overflow error text, or None (no room, not an overflow). The input
    length is the one the error names; an overflow error that names none uses `context` and `estimate` (when given).
    vLLM's checks of the prompt text (characters, "at least" N tokens) use `text_estimate` (the text only), else
    `estimate`. `overflow`: the caller knows the error is an overflow (OpenRouter's routing 404,
    errors.router_context_filtered)."""
    text_est = estimate if text_estimate is None else text_estimate
    m = next((m for r in _CTX_RES if (m := r.search(err))), None)
    t = None if m else next((t for r in _TOTAL_RES if (t := r.search(err))), None)
    c = None if m or t else next((c for r in _CTX_CHARS_RES if (c := r.search(err))), None)
    if m:
        ctx, inp = int(m["ctx"]), int(m["inp"])
        if m.groupdict().get("atleast"):
            inp = max(2 * inp, text_est or 0)
    elif t:
        ctx, inp = int(t["ctx"]), int(t["total"]) - max_tokens
    elif c and text_est is not None:
        ctx, inp = int(c["ctx"]), text_est
    elif context and estimate is not None and (overflow or errors.classify_error(err) == errors.CONTEXT_OVERFLOW):
        ctx, inp = int(context), estimate
    else:
        return None
    fit = ctx - inp - margin
    if fit < floor or fit >= max_tokens:
        return None
    return fit


def _reasoning_of(message) -> str:
    """The separated reasoning trace: `reasoning_content` (sglang, older vLLM) or `reasoning` (vLLM >= 0.32, OpenRouter)."""
    return (getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None)
            or _extra(message, "reasoning_content") or _extra(message, "reasoning") or "").strip()


def _extra(obj, name: str):
    """Field the OpenAI SDK does not model (OpenRouter adds `provider`, `usage.cost`, `message.reasoning`):
    pydantic keeps them in model_extra."""
    v = getattr(obj, name, None)
    if v is None and getattr(obj, "model_extra", None):
        v = obj.model_extra.get(name)
    return v


def _slug(name: str) -> str:
    return name.lower().replace(" ", "-").replace(".", "")


def _norm_provider(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").split("/")[0].lower())


_HARMONY_FINAL = re.compile(r"<\|channel\|>\s*final\s*<\|message\|>")
_HARMONY_ANALYSIS = re.compile(r"<\|channel\|>\s*analysis\s*<\|message\|>(.*?)(?:<\|end\|>|<\|start\|>|<\|channel\|>|$)", re.DOTALL)


def split_harmony(raw: str, reasoning: str = "") -> tuple[str, str]:
    """(answer, reasoning) of a Harmony completion served with skip_special_tokens=False (v0.4 HarmonyServedSampler):
      <|channel|>analysis<|message|>{cot}<|end|><|start|>assistant<|channel|>final<|message|>{answer}<|return|>
    Text without channel markers (hf_server already split it) is returned as it is."""
    if "<|channel|>" not in raw and "<|message|>" not in raw:
        return raw, reasoning
    matches = list(_HARMONY_FINAL.finditer(raw))
    answer = raw[matches[-1].end():] if matches else ""
    answer = re.sub(r"<\|(?:return|end|endoftext)\|>", "", answer).strip()
    am = _HARMONY_ANALYSIS.search(raw)
    return answer, (am.group(1).strip() if am else reasoning)


class ThinkLeakError(RuntimeError):
    """The server returned the thinking trace inside `content` (no --reasoning-parser): grading it would be wrong."""


def fetch_endpoint_info(model_id: str, providers: list[str], quant: list[str] | None = None, timeout: float = 15.0,
                        base_url: str = "https://openrouter.ai/api/v1") -> dict | None:
    """The pinned endpoint's row from OpenRouter's /models/{id}/endpoints (quantization, max_completion_tokens,
    pricing, supported_parameters), or None when the catalog is unreachable."""
    try:
        with urllib.request.urlopen(f"{base_url}/models/{model_id}/endpoints", timeout=timeout) as r:
            rows = json.loads(r.read().decode("utf-8")).get("data", {}).get("endpoints", [])
    except Exception as e:  # noqa: BLE001 - offline compute node etc.
        print(f"[openrouter] endpoint catalog unavailable for {model_id}: {type(e).__name__}")
        return None
    want = [p.lower() for p in providers]

    def match(e):
        tag = (e.get("tag") or "").lower()
        pn = _slug(e.get("provider_name") or "")
        return any(tag == w or tag.startswith(w + "/") or pn == _slug(w) for w in want)

    cands = [e for e in rows if match(e)]
    if quant:
        q = [e for e in cands if (e.get("quantization") or "") in quant]
        cands = q or cands
    if not cands:
        return {"model_id": model_id, "matched": False, "available_tags": [e.get("tag") for e in rows]}
    # several tags of one provider (openai, openai/flex, openai/fast): the plain tag is the default route
    cands.sort(key=lambda e: (len(e.get("tag") or ""), e.get("tag") or ""))
    e = cands[0]
    p = e.get("pricing") or {}
    return {
        "model_id": model_id, "matched": True, "provider_name": e.get("provider_name"), "tag": e.get("tag"),
        "quantization": e.get("quantization"), "context_length": e.get("context_length"),
        "max_completion_tokens": e.get("max_completion_tokens"),
        # per-token price strings x 1e6, rounded: float("0.0000004") * 1e6 == 0.39999999999999997
        "price_per_mtok": {"prompt": round(float(p.get("prompt", 0)) * 1e6, 6), "completion": round(float(p.get("completion", 0)) * 1e6, 6),
                           "image": float(p.get("image", 0) or 0)},
        "supported_parameters": e.get("supported_parameters"),
    }


_CATALOG: dict[str, dict] = {}
_CATALOG_LOCK = threading.Lock()


def fetch_model_info(model_id: str, timeout: float = 30.0, base_url: str = "https://openrouter.ai/api/v1") -> dict | None:
    """The model's row of OpenRouter's /models catalog (default_parameters, canonical_slug, hugging_face_id,
    context_length): {} when the model is not listed, None when the catalog is unreachable. Fetched once per process."""
    with _CATALOG_LOCK:
        if base_url not in _CATALOG:
            try:
                with urllib.request.urlopen(f"{base_url}/models", timeout=timeout) as r:
                    _CATALOG[base_url] = {m["id"]: m for m in json.loads(r.read().decode("utf-8")).get("data", [])}
            except Exception as e:  # noqa: BLE001
                print(f"[openrouter] model catalog unavailable: {type(e).__name__}")
                return None
        row = _CATALOG[base_url].get(model_id)
    if row is None:
        return {}
    return {"default_parameters": dict(row.get("default_parameters") or {}), "canonical_slug": row.get("canonical_slug"),
            "hugging_face_id": row.get("hugging_face_id"), "catalog_context_length": row.get("context_length"),
            "supported_parameters": row.get("supported_parameters")}


def _get_json(url: str, key: str | None, timeout: float):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_server_info(base_url: str, engine: str, key: str | None = None, timeout: float = 15.0) -> dict | None:
    """What a served engine says about itself: /v1/models (model id, root = the path it loaded, max_model_len = its
    context length; sglang, vLLM and serving/hf_server.py) and the version (vLLM /version, sglang /server_info).
    None when /models does not answer."""
    try:
        rows = _get_json(base_url.rstrip("/") + "/models", key, timeout).get("data") or []
    except Exception as e:  # noqa: BLE001
        print(f"[{engine}] GET /models failed: {type(e).__name__}")
        return None
    m = rows[0] if rows else {}
    info = {"engine": engine, "model_id": m.get("id"), "root": m.get("root"), "max_model_len": m.get("max_model_len"),
            "version": None}
    root_url = re.sub(r"/v1/?$", "", base_url.rstrip("/"))
    for path in ("/version", "/server_info"):
        try:
            info["version"] = _get_json(root_url + path, key, timeout).get("version")
        except Exception:  # noqa: BLE001, S112 - optional
            continue
        if info["version"]:
            break
    return info


GEN_CONFIG_KEYS = ("temperature", "top_p", "top_k", "min_p", "repetition_penalty", "presence_penalty", "frequency_penalty")


def read_generation_config(model: str) -> tuple[dict, dict]:
    """(sampling defaults, provenance) from the model's generation_config.json: a local model directory, else the HF
    snapshot in the local cache (the one the server loaded), else the Hub. These are the defaults vLLM / sglang apply
    (vLLM --generation-config auto); sending them explicitly removes the dependence on the engine's defaulting."""
    import hashlib

    path, prov = None, {"model": model if not os.path.isabs(model) else os.path.basename(model.rstrip("/"))}
    if os.path.isdir(model):
        path = os.path.join(model, "generation_config.json")
        path = path if os.path.isfile(path) else None
    else:
        try:
            from huggingface_hub import hf_hub_download

            for local in (True, False):
                try:
                    path = hf_hub_download(model, "generation_config.json", local_files_only=local)
                    break
                except Exception:  # noqa: BLE001, S112 - not cached / offline / not on the Hub
                    continue
        except ImportError:
            pass
        m = re.search(r"/snapshots/([0-9a-f]{40})/", path or "")
        prov["revision"] = m.group(1) if m else None
    if not path:
        print(f"[served] {model}: no generation_config.json found; the engine's own sampling defaults apply to the "
              "fields not given (recorded as not reported)")
        return {}, {**prov, "found": False}
    with open(path, "rb") as f:
        raw = f.read()
    cfg = json.loads(raw)
    return ({k: cfg[k] for k in GEN_CONFIG_KEYS if cfg.get(k) is not None},
            {**prov, "found": True, "sha256": hashlib.sha256(raw).hexdigest()})


def manifest_generation_config(manifest: dict) -> tuple[dict, dict]:
    """(sampling defaults, provenance) from a `sem serve` manifest: the generation_config.json of the snapshot the
    server loaded (its sha256 and the snapshot revision), not whatever the client's HF cache holds."""
    m = manifest.get("model") or {}
    g = m.get("generation_config") or {}
    values = g.get("values") or {}
    prov = {"model": m.get("id") or os.path.basename(str(m.get("path") or "").rstrip("/")), "revision": m.get("revision"),
            "found": bool(g.get("found")), "sha256": g.get("sha256"), "source": "server manifest"}
    return {k: values[k] for k in GEN_CONFIG_KEYS if values.get(k) is not None}, prov


# ---------------------------------------------------------------- images
def _encode_png(img) -> str:
    with BytesIO() as buf:
        img.save(buf, format="PNG")  # lossless for every backend (JPEG flips fine-detail answers)
        return base64.b64encode(buf.getvalue()).decode("utf-8")


def _resize(img, factor: float):
    from PIL import Image as PILImage

    return img.resize((max(1, round(img.width * factor)), max(1, round(img.height * factor))), PILImage.LANCZOS)


@functools.lru_cache(maxsize=64)  # multi-turn tasks re-send the same images every turn
def _encode_file(path: str, max_px: int | None, max_b64_mb: float | None) -> str:
    from PIL import Image as PILImage

    if not os.path.isfile(path):
        raise ValueError(f"Image path is not valid: {path}")
    with PILImage.open(path) as im:
        return _encode_pil(im.convert("RGB"), max_px, max_b64_mb)


def _encode_pil(img, max_px: int | None, max_b64_mb: float | None) -> str:
    if max_px and max(img.size) > max_px:
        img = _resize(img, max_px / max(img.size))
    data = _encode_png(img)
    while max_b64_mb and len(data) > max_b64_mb * 1e6 and max(img.size) > 512:
        img = _resize(img, 0.8)
        data = _encode_png(img)
    return data


CONNECTION_BUDGET_S = 20 * 60.0


def manifest_stopped(path: str | None) -> str | None:
    """The `sem serve` manifest's runtime.status when it says the server stopped, else None (unreadable: None)."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            st = str((json.load(f).get("runtime") or {}).get("status") or "")
    except (OSError, ValueError):
        return None
    return st if st.startswith("stopped") else None


class OpenAIChatSampler(Sampler):
    api_format = "openai_chat_completions"
    # served engines: wall-clock budget of consecutive connection-level failures (runner: retry.connection_budget_s)
    connection_budget_s: float = CONNECTION_BUDGET_S
    server_manifest_path: str | None = None  # `sem run --server MANIFEST`: re-read on connection failures

    def clock(self) -> float:  # tests: a fake clock
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def __init__(self, spec, base_url: str | None = None):
        super().__init__(spec)
        self._cli_base_url = base_url
        self._client = None
        self._client_lock = threading.Lock()

    # ------------------------------------------------------------------ setup
    @property
    def client(self):
        with self._client_lock:
            if self._client is None:
                self._client = self._make_client()
            return self._client

    def _make_client(self):
        import httpx
        import openai

        s = self.spec
        conns = int(os.environ.get(f"{s.provider.upper()}_MAX_CONNS", "512" if s.provider in ("sglang", "vllm", "hf") else "64"))
        timeout = s.request_timeout_s if s.request_timeout_s is not None else openai.DEFAULT_TIMEOUT
        http = httpx.Client(limits=httpx.Limits(max_connections=conns, max_keepalive_connections=conns), timeout=timeout)
        base_url = s.base_url(self._cli_base_url)
        # max_retries=0: __call__ retries (max_tries / max_rate_limit_tries); SDK retries would multiply them
        if s.provider == "azure":
            return openai.AzureOpenAI(api_key=s.api_key(), api_version=s.api_version, azure_endpoint=base_url,
                                      timeout=timeout, max_retries=0, http_client=http)
        headers = OPENROUTER_HEADERS if s.provider == "openrouter" else None
        return openai.OpenAI(api_key=s.api_key(), base_url=base_url, timeout=timeout, max_retries=0,
                             default_headers=headers, http_client=http)

    @property
    def served(self) -> bool:
        return self.spec.provider in ("sglang", "vllm", "hf")

    def base_url(self) -> str | None:
        return self.spec.base_url(self._cli_base_url)

    @property
    def queries_defaults(self) -> bool:  # type: ignore[override]
        return self.spec.provider == "openrouter" or self.served

    def _prepare(self) -> None:
        s = self.spec
        if s.provider == "openrouter":
            url = (self.base_url() or "").rstrip("/")  # the catalog of the API the requests go to
            info = fetch_model_info(s.model, base_url=url)
            if info is None:
                raise errors.SetupError(f"{s.model}: OpenRouter's model catalog ({url}/models) is unreachable: the job cannot "
                                   "start because the settings it would run with (default_parameters, the pinned endpoint "
                                   "row, the endpoint maximum of max_output_tokens) cannot be resolved and recorded")
            if not info:
                raise errors.SetupError(f"{s.model}: not in OpenRouter's model catalog (GET /models)")
            self.model_defaults = {k: v for k, v in info.pop("default_parameters").items() if k in SAMPLING_FIELDS and v is not None}
            self.model_defaults_source = "openrouter:default_parameters"
            endpoint = {"model_id": s.model, **info}
            if s.provider_pin:
                ep = fetch_endpoint_info(s.model, s.provider_pin, s.quant, base_url=url)
                if ep is None:
                    raise errors.SetupError(f"{s.model}: OpenRouter's endpoint catalog ({url}/models/{s.model}/endpoints) is "
                                       "unreachable: the job cannot start because the pinned endpoint row (tag, "
                                       "quantization, max_completion_tokens) cannot be resolved and recorded")
                if not ep.get("matched"):
                    raise errors.SetupError(f"{s.model}: no OpenRouter endpoint matches provider={s.provider_pin} quant={s.quant}; "
                                       f"available: {ep.get('available_tags')}")
                endpoint.update(ep)
                if ep.get("max_completion_tokens"):
                    self.endpoint_max, self.endpoint_max_source = ep["max_completion_tokens"], "openrouter:endpoint max_completion_tokens"
                elif ep.get("context_length"):
                    self.endpoint_max, self.endpoint_max_source = ep["context_length"], "openrouter:endpoint context_length"
            self.endpoint_info = endpoint
            self._check_effort_supported(endpoint)
        elif self.served:
            info = fetch_server_info(s.base_url(self._cli_base_url) or "", s.provider, os.environ.get(s.api_key_name or ""))
            if info is None:
                raise errors.SetupError(f"{s.provider}: the server ({s.base_url_source}) does not answer GET /models")
            manifest = getattr(self, "server_manifest", None)
            if manifest is not None:  # `sem serve` manifest: the snapshot the server loaded, not the client's HF cache
                self.model_defaults, info["generation_config"] = manifest_generation_config(manifest)
            else:
                self.model_defaults, info["generation_config"] = read_generation_config(info.get("root") or info.get("model_id") or s.model)
            self.model_defaults_source = "model:generation_config.json"
            if info.get("max_model_len"):
                self.endpoint_max, self.endpoint_max_source = int(info["max_model_len"]), f"{s.provider}:max_model_len"
            self.endpoint_info = info

    def _check_effort_supported(self, endpoint: dict) -> None:
        """An effort (requested or the preset's default) on an OpenRouter endpoint whose supported_parameters (the
        pinned endpoint's row, else the model's) lack reasoning / reasoning_effort would be dropped silently: refuse."""
        s, sp = self.spec, endpoint.get("supported_parameters")
        if s.effort is None or s.effort_field != "reasoning" or sp is None or {"reasoning", "reasoning_effort"} & set(sp):
            return
        where = f"endpoint {endpoint.get('tag')}" if endpoint.get("tag") else "model"
        fix = ("drop --effort" if s.effort_source == "cli" else
               "the preset's default effort is wrong for this endpoint: fix the preset (efforts / effort) or run with --preset none")
        raise errors.SetupError(f"{s.model}: effort {s.effort!r} ({s.effort_source}) cannot be sent: the OpenRouter {where} does "
                                f"not support reasoning / reasoning_effort (supported_parameters: {', '.join(sp)}); {fix}")

    def _no_max_reason(self) -> str:
        if self.spec.provider == "openrouter":
            return "OpenRouter without a provider pin: give --provider" if not self.spec.provider_pin else "the endpoint row has none"
        if self.served:
            return "the server reports no max_model_len on /v1/models"
        return "no documented output limit (output_limit) in the preset"

    def preflight(self, timeout: float = 10.0) -> list[str]:
        """Key variable set and base URL answering GET /models (any HTTP status counts as reachable). Messages name
        the variables, never their values."""
        import urllib.error

        s, problems = self.spec, []
        key = os.environ.get(s.api_key_name or "")
        if s.api_key_required and not key:
            problems.append(f"{s.api_key_name} is not set (provider {s.provider})")
        url = s.base_url(self._cli_base_url)
        if not url:
            return problems + [f"no base URL ({s.base_url_source} is empty)"]
        req = urllib.request.Request(url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"} if key else {})
        try:
            with urllib.request.urlopen(req, timeout=timeout):
                pass
        except urllib.error.HTTPError:
            pass  # the server answered
        except Exception as e:  # noqa: BLE001 - connection refused, DNS, timeout
            problems.append(f"base URL from {s.base_url_source} is unreachable ({type(e).__name__})")
        return problems

    def request_body(self) -> dict:
        """Exactly what is sent next to model / messages (and recorded in the job config)."""
        s = self.spec
        body: dict = {s.max_tokens_field: self.effective_max_output_tokens(), **self.sampling()}
        template_kwargs = dict(s.template_kwargs)
        if s.effort is not None:
            if s.effort_field == "reasoning":
                if s.effort == "none" and s.reasoning_none != "effort":
                    body["reasoning"] = {"enabled": False}
                else:
                    body["reasoning"] = {"enabled": True} if s.toggle and s.effort != "none" else {"effort": s.effort}
            elif s.effort_field == "reasoning_effort":
                body["reasoning_effort"] = s.effort
            elif s.effort_field == "template_toggle":
                template_kwargs[s.effort_key] = s.effort != "none"
            else:
                template_kwargs[s.effort_key] = s.effort
        if template_kwargs:
            body["chat_template_kwargs"] = template_kwargs
        if s.provider == "openrouter":
            if s.provider_pin:
                # after prepare(): the matched endpoint itself (its tag, e.g. "openai" rather than "openai/flex"; its
                # quantization), so OpenRouter cannot route to another endpoint of the same provider
                ep = self.endpoint_info if (self.endpoint_info or {}).get("matched") else None
                prov: dict = {"order": [ep["tag"]] if ep and ep.get("tag") else list(s.provider_pin), "allow_fallbacks": False}
                # a concrete quantization only: closed / unlabelled hosts report "unknown", and the tag pin already
                # selects that one endpoint (no live request needed to learn how OpenRouter treats an "unknown" filter)
                if ep and ep.get("quantization") and ep["quantization"] != "unknown":
                    prov["quantizations"] = [ep["quantization"]]
                elif s.quant:
                    prov["quantizations"] = list(s.quant)
                body["provider"] = prov
            body["usage"] = {"include": True}
        body.update(s.extra_body)
        return body

    def config(self) -> dict:
        return {**super().config(), "request_body": self.request_body()}

    # ------------------------------------------------------------------ messages
    def _image_part(self, p: Image) -> dict:
        s = self.spec
        if p.path is not None:
            data = _encode_file(p.path, s.max_image_px, s.max_image_b64_mb)
        else:
            from PIL import Image as PILImage

            with PILImage.open(BytesIO(p.data)) as im:
                data = _encode_pil(im.convert("RGB"), s.max_image_px, s.max_image_b64_mb)
        url: dict = {"url": f"data:image/png;base64,{data}"}
        if s.image_detail:
            url["detail"] = s.image_detail
        return {"type": "image_url", "image_url": url}

    def to_api_messages(self, messages: list[Message]) -> list[dict]:
        s = self.spec
        out = []
        if s.system_message:
            out.append({"role": s.system_role, "content": [{"type": "text", "text": s.system_message}]})
        for m in messages:
            if m.role == "tool":
                out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.text})
                continue
            content = [{"type": "text", "text": p.text} if isinstance(p, Text) else self._image_part(p) for p in m.content]
            msg: dict = {"role": m.role, "content": content}
            if m.tool_calls:
                msg["tool_calls"] = [{"id": t.id, "type": "function", "function": {
                    "name": t.name, "arguments": t.arguments if isinstance(t.arguments, str) else json.dumps(t.arguments)}}
                    for t in m.tool_calls]
            out.append(msg)
        return out

    @staticmethod
    def _sent_images(api_messages) -> list[dict]:
        """{sha256, width, height, media_type} of every image in the final request (after any downscaling)."""
        out = []
        for m in api_messages:
            for p in m.get("content") if isinstance(m.get("content"), list) else []:
                url = p.get("image_url")
                url = url.get("url") if isinstance(url, dict) else url
                if p.get("type") in ("image_url", "input_image") and isinstance(url, str):
                    out.append(describe_data_url(url) or {"url": url[:200]})
        return out

    @staticmethod
    def _payload_bytes(api_messages) -> int:
        return sum(len(p["image_url"]["url"]) for m in api_messages if isinstance(m.get("content"), list)
                   for p in m["content"] if p.get("type") == "image_url")

    @staticmethod
    def _shrink_images(api_messages, factor: float) -> list:
        from PIL import Image as PILImage

        out = []
        for m in api_messages:
            c = m.get("content")
            if not isinstance(c, list):
                out.append(m)
                continue
            parts = []
            for part in c:
                if part.get("type") == "image_url" and part["image_url"]["url"].startswith("data:image/png;base64,"):
                    img = PILImage.open(BytesIO(base64.b64decode(part["image_url"]["url"].split(",", 1)[1])))
                    part = {"type": "image_url", "image_url": {**part["image_url"], "url": f"data:image/png;base64,{_encode_png(_resize(img, factor))}"}}
                parts.append(part)
            out.append(dict(m, content=parts))
        return out

    # ------------------------------------------------------------------ call
    def __call__(self, messages: list[Message], tools: list[dict] | None = None, seed: int | None = None) -> Response:
        import openai

        s = self.spec
        self.ensure_prepared()
        api_messages = self.to_api_messages(messages)
        body = self.request_body()
        if tools:
            body["tools"] = tools
        if seed is not None:
            body["seed"] = seed
        shrinks = 0
        while s.max_request_mb and self._payload_bytes(api_messages) > s.max_request_mb * 1e6 and shrinks < 8:
            api_messages = self._shrink_images(api_messages, 0.8)
            shrinks += 1
        served = self.served
        # the context-overflow refit: served engines and OpenRouter (whose endpoints may default max_tokens to the context)
        refit = served or s.provider == "openrouter"
        refits = 0
        last, refused_conn = "", False
        answered = True  # every failed try so far was an error answer from the provider (no timeout / connection error)
        trial = rl = conn = 0
        conn_since: float | None = None  # start of the current run of connection failures
        while True:
            rate_limited = refused_conn = False
            try:
                resp = self.client.chat.completions.create(model=s.request_model, messages=api_messages, extra_body=body)
            except openai.BadRequestError as e:
                fitted = None
                if refit and refits < 3:
                    ep = self.endpoint_info or {}
                    ctx = None if served else (ep.get("context_length") or ep.get("catalog_context_length"))
                    fitted = _fit_max_tokens(str(e), body[s.max_tokens_field], context=ctx,
                                             estimate=_estimate_input_tokens(api_messages),
                                             text_estimate=_estimate_input_tokens(api_messages, image_tokens=0))
                if fitted is not None:
                    print(f"[WARN] context overflow: max_tokens {body[s.max_tokens_field]} -> {fitted}")
                    body[s.max_tokens_field] = fitted
                    refits += 1
                    continue
                if any(sig in str(e) for sig in TRANSIENT_400):
                    last = f"transient 400: {str(e)[:160]}"
                else:
                    raise errors.SamplerError(str(e), exc_type=type(e).__name__) from e
            except openai.RateLimitError as e:
                rate_limited = True
                last = f"RateLimitError: {str(e)[:160]}"
            except openai.APIStatusError as e:
                pinned = (body.get("provider") or {}).get("order") or ()
                if e.status_code == 404 and s.provider == "openrouter" and errors.router_context_filtered(str(e), pinned):
                    # OpenRouter's routing removed the endpoint for the context: its estimate of input + max_tokens is
                    # over the endpoint's context. Refit max_tokens to the conservative estimate of the input, else to
                    # one no lower than the routing's own (the provider then decides); no room: context_overflow
                    fitted = None
                    ep = self.endpoint_info or {}
                    ctx = ep.get("context_length") or ep.get("catalog_context_length")
                    if refits < 3 and ctx:
                        for bpt in (ESTIMATE_BYTES_PER_TOKEN, ROUTER_BYTES_PER_TOKEN):
                            fitted = _fit_max_tokens(str(e), body[s.max_tokens_field], context=ctx, overflow=True,
                                                     estimate=_estimate_input_tokens(api_messages, bpt))
                            if fitted is not None:
                                break
                    if fitted is not None:
                        print(f"[WARN] context overflow (routing): max_tokens {body[s.max_tokens_field]} -> {fitted}")
                        body[s.max_tokens_field] = fitted
                        refits += 1
                        continue
                    raise errors.SamplerError(str(e), errors.CONTEXT_OVERFLOW, exc_type=type(e).__name__) from e
                if e.status_code == 404:  # the model / pinned endpoint / deployment is gone
                    raise errors.SamplerError(str(e), errors.ENDPOINT_UNAVAILABLE, exc_type=type(e).__name__) from e
                if e.status_code in (401, 402, 403):  # key / credits / permission: retrying cannot help
                    # a 403 can also be a content refusal (OpenRouter moderation): the text decides first
                    cause = errors.classify_error(str(e))
                    raise errors.SamplerError(str(e), errors.CONFIG_ERROR if cause == errors.PROVIDER_FAILED else cause,
                                              exc_type=type(e).__name__) from e
                if e.status_code == 413 and shrinks < 8:  # provider body limit: shrink the images, not the retry budget
                    api_messages = self._shrink_images(api_messages, 0.8)
                    shrinks += 1
                    continue
                last = f"{type(e).__name__}: {str(e)[:200]}"
            except Exception as e:  # noqa: BLE001 - connection errors, timeouts: retried
                last = f"{type(e).__name__}: {str(e)[:200]}"
                refused_conn = errors.is_connection_error(e)
                answered = False
            else:
                err = _extra(resp, "error")
                choices = getattr(resp, "choices", None) or []
                finish = (choices[0].finish_reason or "") if choices else ""
                if err or not choices or finish == "error":  # OpenRouter reports upstream failures inside a 200
                    last = f"upstream error: {err or finish or 'no choices'}"
                    upstream_cause = errors.classify_error(str(err)) if err else None
                    if upstream_cause == errors.ENDPOINT_UNAVAILABLE:  # the provider lost the model
                        raise errors.SamplerError(last, errors.ENDPOINT_UNAVAILABLE, exc_type="UpstreamError")
                    native = str(_extra(choices[0], "native_finish_reason") or "") if choices else ""
                    if native.lower() in errors.GEMINI_CONTENT_STOPS:  # Gemini stopped it (RECITATION, SAFETY, ...)
                        last = f"upstream error: {finish or 'error'} (native_finish_reason {native})"
                        upstream_cause = errors.REFUSED
                    if upstream_cause == errors.REFUSED:  # a content refusal (Gemini "content_policy_violation")
                        raise errors.SamplerError(last, errors.REFUSED, exc_type="UpstreamError")
                else:
                    r = self._parse(resp)
                    r.extra = {"sent_images": self._sent_images(api_messages), "max_tokens_sent": body[s.max_tokens_field],
                               "seed": body.get("seed"), "response_id": getattr(resp, "id", None)}
                    return r
            if served and refused_conn:
                stopped = manifest_stopped(self.server_manifest_path)
                if stopped:
                    raise errors.SamplerError(f"the server is down for good (manifest status {stopped!r}): {last}",
                                              errors.ENDPOINT_UNAVAILABLE, exc_type="ServerStopped", connection=True)
                now = self.clock()
                conn_since = now if conn_since is None else conn_since
                conn += 1
                if now - conn_since >= self.connection_budget_s:
                    raise errors.SamplerError(f"connection failures for {now - conn_since:.0f} s (budget "
                                              f"{self.connection_budget_s:.0f} s, {conn} attempts): {last}",
                                              errors.ENDPOINT_UNAVAILABLE, exc_type="ConnectionBudgetExhausted",
                                              connection=True)
                backoff = min(2 ** min(conn, 6), 60)
                print(f"[{s.provider}] {s.model}: {last} (connection failure {conn}, "
                      f"{now - conn_since:.0f}/{self.connection_budget_s:.0f} s, retry in {backoff}s)", flush=True)
                self.sleep(backoff)
                continue
            conn_since = None
            if rate_limited:
                rl += 1
                if rl > s.max_rate_limit_tries:
                    break
                backoff = min(2 ** min(rl, 5), 30) * (0.5 + random.random())
            else:
                trial += 1
                if trial > s.max_tries:
                    break
                backoff = min(2 ** trial, 60)
                print(f"[{s.provider}] {s.model}: {last} (attempt {trial}/{s.max_tries}, retry in {backoff}s)", flush=True)
            self.sleep(backoff)
        # a served engine that still refuses connections after every retry is down, not overloaded; an API that answered
        # every error try of this request with an error (never a timeout) until the error retries ran out rejects the
        # request itself. Rate limits in between say nothing about the request (they come from the account's other
        # requests, e.g. jobs run in parallel) and have their own budget: only running out of that budget first keeps it
        # provider_failed
        if served and refused_conn:
            cause = errors.ENDPOINT_UNAVAILABLE
        elif not served and answered and trial > s.max_tries:
            cause = errors.REQUEST_REJECTED
        else:
            cause = errors.PROVIDER_FAILED
        raise errors.SamplerError(f"gave up after {trial} errors / {rl} rate limits: {last}", cause, exc_type="RetryExhausted",
                                  connection=refused_conn and not rate_limited)

    def _parse(self, resp) -> Response:
        s = self.spec
        choice = resp.choices[0]
        msg = choice.message
        text = (msg.content or "").strip()
        reasoning = _reasoning_of(msg)
        if s.response_parser == "harmony":
            text, reasoning = split_harmony(text, reasoning)
        # a <think> model served without --reasoning-parser; Harmony models split their channels here (a literal
        # "</think>" in their final answer is the model's text, not a leaked trace)
        if s.provider in ("sglang", "vllm", "hf") and s.response_parser != "harmony" and "</think>" in text and not reasoning:
            raise ThinkLeakError("thinking trace in content (</think>) and no reasoning_content: serve with --reasoning-parser")
        usage = resp.usage
        details = getattr(usage, "completion_tokens_details", None) if usage else None
        pdetails = getattr(usage, "prompt_tokens_details", None) if usage else None
        r_t = ((getattr(details, "reasoning_tokens", 0) or 0) if details else 0) or (getattr(usage, "reasoning_tokens", 0) or 0 if usage else 0)
        cost = _extra(usage, "cost") if usage else None
        provider = _extra(resp, "provider")
        if s.provider_pin and provider and _norm_provider(provider) not in {_norm_provider(p) for p in s.provider_pin}:
            raise errors.SamplerError(f"pinned provider {s.provider_pin} but served by {provider!r}", errors.PROVIDER_FAILED,
                                      exc_type="ProviderMismatch")
        tool_calls = []
        for t in getattr(msg, "tool_calls", None) or []:
            args = t.function.arguments
            try:
                args = json.loads(args)
            except (TypeError, ValueError):
                pass
            tool_calls.append(ToolCall(id=t.id, name=t.function.name, arguments=args))
        finish = choice.finish_reason or ""
        return Response(
            text=text, reasoning=reasoning, tool_calls=tool_calls,
            input_tokens=(usage.prompt_tokens or 0) if usage else 0,
            output_tokens=(usage.completion_tokens or 0) if usage else 0,
            reasoning_tokens=r_t, cached_tokens=(getattr(pdetails, "cached_tokens", 0) or 0) if pdetails else 0,
            finish_reason={"max_tokens": "length"}.get(finish, finish),
            model=getattr(resp, "model", None), provider=provider,
            system_fingerprint=getattr(resp, "system_fingerprint", None),
            cost_usd=float(cost) if cost is not None else None, raw=resp,
        )
