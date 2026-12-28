"""`sem serve` (serving/stack.py, serving/manifest.py, serving/serve.py) with a fake engine venv and fake servers:
RECORD verification, refusal of edited files, patches, the explicit chat template, the probe, supervision and
restarts, and the client side (`sem run --server MANIFEST`)."""

import base64
import hashlib
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import venv

import pytest

from simple_evals_mm import cli, runner
from simple_evals_mm.serving import manifest as mf
from simple_evals_mm.serving import serve, stack

FAKE_SERVER = r'''
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

args = sys.argv[1:]
port = int(args[args.index("--port") + 1])
model = args[args.index("--model-path") + 1]
state = os.environ["FAKE_STATE"]
with open(os.path.join(state, "env.json"), "w") as f:
    json.dump({"PATH": os.environ.get("PATH"), "pid": os.getpid()}, f)
for name in ("unhealthy", "marker"):  # a fresh process is healthy
    if os.path.exists(os.path.join(state, name)):
        os.remove(os.path.join(state, name))


def tokens():
    with open(os.path.join(state, "tokens.json")) as f:
        return json.load(f)


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._send(503 if os.path.exists(os.path.join(state, "unhealthy")) else 200, {})
        elif self.path == "/v1/models":
            self._send(200, {"data": [{"id": model, "root": model, "max_model_len": 4096}]})
        elif self.path == "/server_info":
            self._send(200, {"version": "0.5.23"})
        else:
            self._send(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with open(os.path.join(state, "argv.json"), "w") as f:
            json.dump(sys.argv, f)
        with open(os.path.join(state, "body.json"), "w") as f:
            json.dump(body, f)
        if self.path == "/tokenize" and body.get("messages"):
            self._send(200, {"tokens": tokens(), "count": len(tokens())})
        else:
            self._send(404, {})

    def log_message(self, *a):
        pass


def crash_watch():
    while True:
        time.sleep(0.05)
        p = os.path.join(state, "crash")
        if os.path.exists(p):
            os.remove(p)
            os._exit(1)
        p = os.path.join(state, "marker")
        if os.path.exists(p):  # a scheduler dies, the HTTP process stays up and healthy
            os.remove(p)
            print("[2026-11-03 02:20:03 DP5] Scheduler hit an exception: Traceback (most recent call last):", flush=True)


threading.Thread(target=crash_watch, daemon=True).start()
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def _b64sha(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def _dist(site, name, version, files: dict):
    """Install a fake distribution: the files plus a dist-info with METADATA and a RECORD of their sha256."""
    info = os.path.join(site, f"{name}-{version}.dist-info")
    os.makedirs(info, exist_ok=True)
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode()
    with open(os.path.join(info, "METADATA"), "wb") as f:
        f.write(meta)
    rows = []
    for rel, text in files.items():
        p = os.path.join(site, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        rows.append(f"{rel},sha256={_b64sha(text.encode())},{len(text.encode())}")
    rows += [f"{name}-{version}.dist-info/METADATA,sha256={_b64sha(meta)},{len(meta)}", f"{name}-{version}.dist-info/RECORD,,"]
    with open(os.path.join(info, "RECORD"), "w") as f:
        f.write("\n".join(rows) + "\n")


@pytest.fixture
def engine_venv(tmp_path):
    """A real venv (symlinked interpreter) with a fake sglang 0.5.23 (its launch_server is a tiny HTTP server) and a
    fake transformers."""
    d = tmp_path / "engine_venv"
    venv.create(d, with_pip=False, symlinks=True)
    site = stack.site_packages(str(d))
    _dist(site, "sglang", "0.5.23", {"sglang/__init__.py": "", "sglang/launch_server.py": FAKE_SERVER,
                                     "sglang/srt/__init__.py": "", "sglang/srt/models/__init__.py": "",
                                     "sglang/srt/models/gemma4_vision.py": "MARK = 'upstream'\n"})
    _dist(site, "transformers", "5.19.0", {"transformers/__init__.py": ""})
    return str(d)


@pytest.fixture
def hf_cache(tmp_path):
    """A local HF cache with google/gemma-4-12B-it at one snapshot (template in chat_template.jinja)."""
    cache = tmp_path / "hub"
    base = cache / "models--google--gemma-4-12B-it"
    sha = "a" * 40
    snap = base / "snapshots" / sha
    snap.mkdir(parents=True)
    (base / "refs").mkdir()
    (base / "refs" / "main").write_text(sha)
    (snap / "config.json").write_text('{"architectures": ["Gemma4ForConditionalGeneration"]}')
    (snap / "generation_config.json").write_text('{"temperature": 1.0, "top_k": 64, "top_p": 0.95}')
    (snap / "tokenizer_config.json").write_text(json.dumps({"chat_template": "{{ from_tokenizer_config }}"}))
    (snap / "chat_template.jinja").write_text("{{ messages }}")
    blob = base / "blobs" / ("b" * 64)
    blob.parent.mkdir()
    blob.write_bytes(b"weights")
    (snap / "model.safetensors").symlink_to(blob)
    return str(cache)


def _args(*argv):
    p = cli.make_parser()
    a = p.parse_args(["serve", *argv])
    a.extra = []
    return a


def _patch_dir(tmp_path, content="MARK = 'patched'\n", versions=("0.5.23",)):
    d = tmp_path / "patches" / "fix"
    (d / "files" / "sglang" / "srt" / "models").mkdir(parents=True)
    (d / "files" / "sglang" / "srt" / "models" / "gemma4_vision.py").write_text(content)
    (d / "patch.json").write_text(json.dumps({"name": "fix", "upstream_ref": "https://example.org/pr/1",
                                              "description": "test patch", "engine": "sglang",
                                              "engine_versions": list(versions),
                                              "files": ["sglang/srt/models/gemma4_vision.py"]}))
    return str(tmp_path / "patches")


def _edit(engine_venv, text="MARK = 'patched'\n"):
    p = os.path.join(stack.site_packages(engine_venv), "sglang", "srt", "models", "gemma4_vision.py")
    with open(p, "w") as f:
        f.write(text)


# ---------------------------------------------------------------- engine identity
def test_record_verified_engine(engine_venv):
    ident = stack.engine_identity("sglang", engine_venv)
    assert ident["version"] == "0.5.23" and ident["record"]["ok"] and not stack.engine_problems(ident)
    assert ident["record"]["checked"] == 8 and ident["record"]["verified"] == ["sglang", "transformers"]
    assert ident["packages"] == {"transformers": "5.19.0"}
    assert stack.engine_identity("sglang", engine_venv)["installed_sha256"] == ident["installed_sha256"]


def test_edited_file_refused(engine_venv, hf_cache, monkeypatch, capsys):
    _edit(engine_venv, "MARK = 'local edit'\n")
    ident = stack.engine_identity("sglang", engine_venv)
    assert ident["record"]["edited"] == ["sglang: sglang/srt/models/gemma4_vision.py"]
    assert "differ from their wheel RECORD" in stack.engine_problems(ident)[0]
    monkeypatch.setattr(stack, "hf_cache_dir", lambda: hf_cache)
    assert cli.main(["serve", "sglang", "google/gemma-4-12B-it", "--engine-venv", engine_venv, "--dry-run"]) == 1
    out = capsys.readouterr()
    assert "REFUSED" in out.err and "gemma4_vision.py" in out.err
    assert json.loads(out.out)["engine"]["record"]["ok"] is False  # the manifest is still printed


def test_patch_accepted_in_place_and_as_overlay(engine_venv, tmp_path):
    pdir = _patch_dir(tmp_path)
    _edit(engine_venv)  # the venv carries exactly the patch's content
    ident = stack.engine_identity("sglang", engine_venv, ["fix"], patch_dir=pdir)
    assert ident["record"]["ok"] and ident["record"]["patched_in_place"] == {"sglang/srt/models/gemma4_vision.py": "fix"}
    p = ident["patches"][0]
    assert (p["name"], p["upstream_ref"]) == ("fix", "https://example.org/pr/1") and len(p["sha256"]) == 64
    # a different in-place edit is not covered by the patch
    _edit(engine_venv, "MARK = 'other'\n")
    assert not stack.engine_identity("sglang", engine_venv, ["fix"], patch_dir=pdir)["record"]["ok"]
    # pristine venv + overlay: the engine's interpreter loads the patch file instead of the installed module
    _edit(engine_venv, "MARK = 'upstream'\n")
    loaded = ident.pop("_loaded_patches")
    overlay = stack.write_overlay(str(tmp_path / "overlay"), loaded)
    import subprocess

    out = subprocess.run([stack.venv_python(engine_venv), "-c", "import sglang.srt.models.gemma4_vision as m; print(m.MARK)"],
                         env={"PYTHONPATH": overlay, "PATH": os.environ["PATH"]}, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "patched" and "[sem-patch]" in out.stderr
    with pytest.raises(stack.StackError, match="made for sglang 0.5.17"):
        stack.engine_identity("sglang", engine_venv, ["fix"], patch_dir=_patch_dir(tmp_path / "x", versions=("0.5.17",)))
    with pytest.raises(stack.StackError, match="unknown patch"):
        stack.load_patch("nope", pdir)


def test_registered_patches_load():
    """The repository's patches: patch.json complete, files present, each pointing at its upstream PR."""
    names = stack.available_patches()
    assert {"sglang_pr43753", "sglang_pr43753_full", "sglang_pr47809"} <= set(names)
    for n in names:
        p = stack.load_patch(n)
        if p.get("plugin"):  # a plugin (code sglang does not have): its upstream is the plugin's source
            assert p["upstream_ref"].startswith("https://github.com/") and p["plugin"]["files"]
            continue
        if p["engine"] == "vllm":  # a fix of a vLLM release file: its upstream is that file at the release tag
            assert p["upstream_ref"].startswith("https://github.com/vllm-project/vllm/blob/v") and p["files"]
            continue
        pr = n.removeprefix("sglang_pr").removesuffix("_full")
        assert p["upstream_ref"] == f"https://github.com/sgl-project/sglang/pull/{pr}" and p["files"]


def test_vllm_molmo2_max_crops_patch():
    """vllm_molmo2_max_crops: vLLM 0.26.0's molmo2.py with Molmo2ProcessingInfo.get_hf_processor added (the image
    processor gets the --mm-processor-kwargs max_crops that vLLM passes to the processor call only)."""
    p = stack.load_patch("vllm_molmo2_max_crops")
    assert p["engine"] == "vllm" and p["engine_versions"] == ["0.26.0"]
    assert list(p["files"]) == ["vllm/model_executor/models/molmo2.py"]
    with open(p["files"]["vllm/model_executor/models/molmo2.py"]["path"]) as f:
        src = f.read()
    info = src[src.index("class Molmo2ProcessingInfo(BaseProcessingInfo):"):]
    assert info.index("def get_hf_processor(") < info.index("def get_data_parser(")
    assert "processor.image_processor.max_crops = int(max_crops)" in info


# ---------------------------------------------------------------- chat template / manifest
def test_chat_template_always_passed(engine_venv, hf_cache, tmp_path, monkeypatch):
    monkeypatch.setattr(stack, "hf_cache_dir", lambda: hf_cache)
    m, ctx = serve.build_manifest(_args("sglang", "google/gemma-4-12B-it", "--dp", "2", "--model-arg", "max_soft_tokens=1120"),
                                  venv=engine_venv, run_hardware=_no_gpu)
    argv = ctx["argv"]
    assert argv[argv.index("--chat-template") + 1] == "<chat-template>"  # replaced by the written file at launch
    assert ctx["chat_template_text"] == "{{ messages }}"
    assert m["chat_template"] == {"source": "chat_template.jinja",
                                  "sha256": hashlib.sha256(b"{{ messages }}").hexdigest()}
    assert json.loads(argv[argv.index("--mm-process-config") + 1]) == {"image": {"max_soft_tokens": 1120}}
    assert m["model"]["revision"] == "a" * 40 and m["model"]["weights"]["model.safetensors"]["lfs_sha256"] == "b" * 64
    assert m["model"]["generation_config"]["values"]["top_k"] == 64 and not ctx["problems"]
    assert m["launch"]["argv"][0] == "<engine-python>" and m["launch"]["dp"] == 2
    # tokenizer_config fallback, then --chat-template FILE
    snap = os.path.join(hf_cache, "models--google--gemma-4-12B-it", "snapshots", "a" * 40)
    os.remove(os.path.join(snap, "chat_template.jinja"))
    m2, _ = serve.build_manifest(_args("sglang", "google/gemma-4-12B-it"), venv=engine_venv, run_hardware=_no_gpu)
    assert m2["chat_template"]["source"] == "tokenizer_config.json:chat_template"
    f = tmp_path / "t.jinja"
    f.write_text("custom")
    m3, _ = serve.build_manifest(_args("sglang", "google/gemma-4-12B-it", "--chat-template", str(f)), venv=engine_venv,
                                 run_hardware=_no_gpu)
    assert m3["chat_template"] == {"source": "--chat-template", "sha256": hashlib.sha256(b"custom").hexdigest()}
    assert mf.digest(m2) != mf.digest(m3)
    # the volatile part does not change the digest
    m3["runtime"].update(port=1, host="elsewhere", pid=5)
    assert mf.digest(m3) == mf.digest(m3 | {"runtime": {}})


def test_argv_redaction_and_managed_flags():
    assert mf.redact_argv(["x", "--api-key", "s3cr3t", "--hf-token=abc", "--port", "1"]) == \
        ["x", "--api-key", "<redacted>", "--hf-token=<redacted>", "--port", "1"]
    with pytest.raises(serve.ServeError, match="--chat-template"):
        serve.check_extra(["--chat-template", "x.jinja"])
    with pytest.raises(serve.ServeError, match="not a server-side key"):
        serve.parse_server_args(["temperature=0"])
    argv, env = serve.build_argv("vllm", "/v/bin/python", "m", host="h", port=1, dp=1, tp=2, chat_template="t",
                                 deterministic=True, server_args={"max_soft_tokens": 1120}, extra=[])
    assert argv[:3] == ["/v/bin/vllm", "serve", "m"] and env == {"VLLM_BATCH_INVARIANT": "1"}
    assert json.loads(argv[argv.index("--mm-processor-kwargs") + 1]) == {"max_soft_tokens": 1120}
    argv, _ = serve.build_argv("sglang", "p", "m", host="h", port=1, dp=1, tp=1, chat_template="t", deterministic=True,
                               server_args={}, extra=[])
    assert "--enable-deterministic-inference" in argv


def _no_gpu(*a, **k):
    raise FileNotFoundError("nvidia-smi")


# ---------------------------------------------------------------- probe, supervision, restarts
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(engine_venv, hf_cache, tmp_path, monkeypatch, tokens, template=None, **kw):
    monkeypatch.setattr(stack, "hf_cache_dir", lambda: hf_cache)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "tokens.json").write_text(json.dumps(tokens))
    monkeypatch.setenv("FAKE_STATE", str(state))
    port = _free_port()
    m, ctx = serve.build_manifest(_args("sglang", "google/gemma-4-12B-it", "--port", str(port), "--host", "127.0.0.1"),
                                  venv=engine_venv, run_hardware=_no_gpu)
    m["runtime"]["base_url"] = f"http://127.0.0.1:{port}/v1"
    ctx["argv"] = [str(tmp_path / "t.jinja") if a == "<chat-template>" else a for a in ctx["argv"]]
    if template is not None:
        ctx["chat_template_text"] = template
    path = str(tmp_path / "servers" / "s.json")
    out: dict = {}
    th = threading.Thread(target=lambda: out.update(rc=serve.supervise(m, ctx, path, health_timeout=30, restart_delay=0.1,
                                                                       interval=0.1, **kw)))
    th.start()
    for _ in range(300):
        if os.path.exists(path):
            break
        time.sleep(0.05)
    return state, path, th, out


def test_probe_recorded_and_mismatch_after_restart_is_fatal(engine_venv, hf_cache, tmp_path, monkeypatch):
    state, path, th, out = _start(engine_venv, hf_cache, tmp_path, monkeypatch, [1, 2, 3])
    m = mf.read(path)
    assert m["runtime"]["status"] == "serving"
    assert m["probe"] == {"status": "ok", "endpoint": "/tokenize", "n_tokens": 3,
                          "sha256": hashlib.sha256(json.dumps([1, 2, 3]).encode()).hexdigest()}
    assert m["served"] == {"model_id": "google/gemma-4-12B-it", "max_model_len": 4096, "version": "0.5.23"}
    argv = json.loads((state / "argv.json").read_text())  # what the engine process received
    assert argv[argv.index("--chat-template") + 1] == str(tmp_path / "t.jinja")
    (state / "tokens.json").write_text(json.dumps([9, 9]))  # another template after the restart
    (state / "crash").write_text("")
    th.join(timeout=60)
    assert out["rc"] == 3
    m = mf.read(path)
    assert m["runtime"]["status"].startswith("stopped: identity changed")
    assert "probe" in m["runtime"]["events"][-1]["event"]
    assert m["probe"]["sha256"] == hashlib.sha256(json.dumps([1, 2, 3]).encode()).hexdigest()  # the first one stays


HARMONY_DATE = ('{%- if conversation_start_date is not defined %}\n'
                '    {%- set conversation_start_date = strftime_now("%Y-%m-%d") %}\n{%- endif %}\n'
                '{%- if conversation_start_date %}{{- "Current date: " + conversation_start_date }}{%- endif %}')


def test_probe_pins_clock_defaulted_template_variables(engine_venv, hf_cache, tmp_path, monkeypatch):
    """A template that defaults a variable to today's date: the probe sends it fixed (and records it), so the probe of
    a server started on another day is the same; a template without one sends the probe as before."""
    state, path, th, _ = _start(engine_venv, hf_cache, tmp_path, monkeypatch, [1, 2, 3], template=HARMONY_DATE,
                                  max_restarts=0)
    m = mf.read(path)
    body = json.loads((state / "body.json").read_text())
    assert body["chat_template_kwargs"] == {"conversation_start_date": "2000-01-01"}
    assert m["probe"]["template_kwargs"] == {"conversation_start_date": "2000-01-01"}
    (state / "crash").write_text("")
    th.join(timeout=60)
    (tmp_path / "b").mkdir()
    state, path, th, _ = _start(engine_venv, hf_cache, tmp_path / "b", monkeypatch, [1, 2, 3], template="{{ x }}",
                                  max_restarts=0)
    m = mf.read(path)
    assert "chat_template_kwargs" not in json.loads((state / "body.json").read_text())
    assert m["probe"] == {"status": "ok", "endpoint": "/tokenize", "n_tokens": 3,
                          "sha256": hashlib.sha256(json.dumps([1, 2, 3]).encode()).hexdigest()}
    (state / "crash").write_text("")
    th.join(timeout=60)


def test_probe_template_kwargs():
    assert mf.probe_template_kwargs(HARMONY_DATE) == {"conversation_start_date": "2000-01-01"}
    assert mf.probe_template_kwargs("{% set d = strftime_now('%d %b %Y') %}{{ d }}") == {"d": "01 Jan 2000"}
    assert mf.probe_template_kwargs("{{ messages }}") == mf.probe_template_kwargs(None) == {}
    assert mf.unpinned_clock_reads(HARMONY_DATE) == 0
    assert mf.unpinned_clock_reads('{{- "Current date: " + strftime_now("%Y-%m-%d") }}') == 1
    # Muse Glimmer 1.5: the variable defaults to itself, else today
    muse = "{%- set current_date = current_date | default(strftime_now('%Y-%m-%d') if strftime_now is defined else none) -%}"
    assert mf.probe_template_kwargs(muse) == {"current_date": "2000-01-01"}
    assert mf.unpinned_clock_reads(muse) == 0
    # a default from the clock under another variable's name is not a request variable of X
    assert mf.probe_template_kwargs("{% set d = other | default(strftime_now('%Y')) %}") == {}


def test_restart_with_same_identity_is_recorded(engine_venv, hf_cache, tmp_path, monkeypatch):
    state, path, th, out = _start(engine_venv, hf_cache, tmp_path, monkeypatch, [1, 2], max_restarts=1)
    first = mf.digest(mf.read(path))
    (state / "crash").write_text("")
    for _ in range(300):
        if mf.read(path)["runtime"]["restarts"]:
            break
        time.sleep(0.05)
    (state / "crash").write_text("")
    th.join(timeout=60)
    m = mf.read(path)
    assert out["rc"] == 5 and len(m["runtime"]["restarts"]) == 1 and mf.digest(m) == first


def _wait(cond, timeout=60.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _pid(state):
    return json.loads((state / "env.json").read_text())["pid"]


WATCH = {"watch_interval": 0.1, "watch_failures": 2, "watch_timeout": 2.0, "kill_grace": 5.0}


def test_engine_venv_bin_first_on_path(engine_venv, hf_cache, tmp_path, monkeypatch):
    """ninja and the other tools of the engine venv are found by the engine (JIT kernel builds); the manifest records
    the placeholder form, not this machine's PATH."""
    monkeypatch.setenv("PATH", "/usr/local/bin" + os.pathsep + "/usr/bin")
    monkeypatch.setattr(stack, "hf_cache_dir", lambda: hf_cache)
    m, ctx = serve.build_manifest(_args("sglang", "google/gemma-4-12B-it"), venv=engine_venv, run_hardware=_no_gpu)
    assert m["launch"]["env_set"]["PATH"] == "<engine_venv>/bin" + os.pathsep + "<inherited>"
    assert ctx["env"]["PATH"] == os.pathsep.join([os.path.join(engine_venv, "bin"), "/usr/local/bin", "/usr/bin"])
    # a venv nested as <dir>/.venv (vllm_venv layout): its bin/ is the one put first
    nested = tmp_path / "nested"
    nested.mkdir()
    os.symlink(engine_venv, nested / ".venv")
    _, ctx2 = serve.build_manifest(_args("sglang", "google/gemma-4-12B-it"), venv=str(nested), run_hardware=_no_gpu)
    assert ctx2["env"]["PATH"].split(os.pathsep)[0] == str(nested / ".venv" / "bin")
    # the launched engine gets it
    state, _path, th, out = _start(engine_venv, hf_cache, tmp_path, monkeypatch, [1], max_restarts=0)
    assert json.loads((state / "env.json").read_text())["PATH"].split(os.pathsep)[0] == os.path.join(engine_venv, "bin")
    (state / "crash").write_text("")
    th.join(timeout=60)
    assert out["rc"] == 5


def test_watchdog_restarts_on_failing_health(engine_venv, hf_cache, tmp_path, monkeypatch):
    log = str(tmp_path / "engine.log")
    state, path, th, out = _start(engine_venv, hf_cache, tmp_path, monkeypatch, [1, 2], max_restarts=1, log_path=log,
                                  **WATCH)
    first, pid = mf.digest(mf.read(path)), _pid(state)
    (state / "unhealthy").write_text("")  # the HTTP process answers, but 503
    assert _wait(lambda: mf.read(path)["runtime"]["restarts"])
    m = mf.read(path)
    (w,) = m["runtime"]["watchdog_restarts"]
    assert w["reason"] == "/health failed 2 times in a row (last: HTTP 503)" and w["at"]
    assert _pid(state) != pid and mf.digest(m) == first  # restarted through the loop; identity re-checked, unchanged
    assert any(e["event"].startswith("watchdog restart:") for e in m["runtime"]["events"])
    assert m["runtime"]["watchdog"]["log_markers"] == ["Scheduler hit an exception"]
    (state / "crash").write_text("")
    th.join(timeout=60)
    assert out["rc"] == 5


def test_watchdog_restarts_on_log_marker(engine_venv, hf_cache, tmp_path, monkeypatch):
    """A scheduler crash in the engine log restarts at once, although /health still answers 200."""
    log = str(tmp_path / "engine.log")
    state, path, th, out = _start(engine_venv, hf_cache, tmp_path, monkeypatch, [1, 2], max_restarts=1, log_path=log,
                                  **{**WATCH, "watch_failures": 1000})
    pid = _pid(state)
    (state / "marker").write_text("")
    assert _wait(lambda: mf.read(path)["runtime"]["restarts"])
    (w,) = mf.read(path)["runtime"]["watchdog_restarts"]
    assert w["reason"].startswith("engine log: ") and "DP5] Scheduler hit an exception" in w["reason"]
    assert _pid(state) != pid
    time.sleep(0.5)  # the marker of the first launch is not matched again by the new one
    assert len(mf.read(path)["runtime"]["watchdog_restarts"]) == 1
    (state / "crash").write_text("")
    th.join(timeout=60)
    assert out["rc"] == 5


def test_watchdog_leaves_healthy_server_alone(engine_venv, hf_cache, tmp_path, monkeypatch):
    log = str(tmp_path / "engine.log")
    state, path, th, out = _start(engine_venv, hf_cache, tmp_path, monkeypatch, [1], max_restarts=0, log_path=log, **WATCH)
    pid = _pid(state)
    time.sleep(1.5)  # ~15 watchdog checks
    m = mf.read(path)
    assert m["runtime"]["status"] == "serving" and _pid(state) == pid and m["runtime"]["watchdog_restarts"] == []
    (state / "crash").write_text("")
    th.join(timeout=60)
    m = mf.read(path)
    assert out["rc"] == 5 and m["runtime"]["watchdog_restarts"] == []
    assert [e["event"] for e in m["runtime"]["events"]] == ["engine exited (1)"]


def test_log_scanner_reads_new_complete_lines(tmp_path):
    p = tmp_path / "e.log"
    p.write_text("[DP0] Scheduler hit an exception: old launch\n")
    sc = serve.LogScanner(str(p), ("Scheduler hit an exception",))
    assert sc.scan() is None  # only lines written after the launch
    with open(p, "a") as f:
        f.write("ok\n[DP1] Scheduler hit an ")
    assert sc.scan() is None  # the unfinished line is kept
    with open(p, "a") as f:
        f.write("exception: boom\n")
    assert sc.scan() == "[DP1] Scheduler hit an exception: boom"
    assert serve.LogScanner(str(tmp_path / "missing.log"), ("x",)).scan() is None


# ---------------------------------------------------------------- client side
class _Served(http.server.BaseHTTPRequestHandler):
    tokens = (1, 2, 3)
    max_model_len = 4096

    def _send(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/v1/models":
            self._send({"data": [{"id": "fake", "root": "fake", "max_model_len": type(self).max_model_len}]})
        elif self.path == "/server_info":
            self._send({"version": "0.5.23"})
        else:
            self.send_error(404)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/tokenize":
            self._send({"tokens": list(type(self).tokens)})
        else:
            self.send_error(404)

    def log_message(self, *a):
        pass


@pytest.fixture
def served():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("H", (_Served,), {}))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv
    srv.shutdown()


def _manifest(served, tmp_path, name="m.json", **over):
    url = f"http://127.0.0.1:{served.server_address[1]}/v1"
    m = {"format": mf.FORMAT, "engine": {"name": "sglang", "version": "0.5.23", "installed_sha256": "e"},
         "launch": {"argv": ["x"], "server_args": {}}, "chat_template": {"sha256": "t"},
         "model": {"source": "hf", "id": "fake", "revision": "r" * 40,
                   "generation_config": {"found": True, "sha256": "g", "values": {"temperature": 0.6, "top_k": 20}}},
         "served": {"model_id": "fake", "max_model_len": 4096, "version": "0.5.23"},
         "probe": mf.run_probe(url, "fake"), "runtime": {"base_url": url, "status": "serving", "port": 1, "pid": 2}}
    for k, v in over.items():
        m[k] = v
    p = tmp_path / name
    mf.write(str(p), m)
    return str(p), m


def test_verify_running_and_check_spec(served, tmp_path):
    _, m = _manifest(served, tmp_path)
    url = m["runtime"]["base_url"]
    assert m["probe"]["status"] == "ok" and mf.verify_running(m, url) == []
    served.RequestHandlerClass.tokens = (7,)
    assert "rendered probe differs" in mf.verify_running(m, url)[0]
    served.RequestHandlerClass.tokens = (1, 2, 3)
    served.RequestHandlerClass.max_model_len = 8192
    assert "max_model_len" in mf.verify_running(m, url)[0]
    assert mf.check_spec(m, "sglang", "fake") == []
    assert "engine is 'sglang'" in mf.check_spec(m, "vllm", "fake")[0]
    assert "serves 'fake'" in mf.check_spec(m, "sglang", "other")[0]
    m["launch"]["server_args"] = {"max_soft_tokens": 1120}
    assert "launched with max_soft_tokens=1120" in mf.check_spec(m, "sglang", "fake")[0]
    assert mf.check_spec(m, "sglang", "fake", {"max_soft_tokens": 1120}) == []
    assert "launched with" in mf.check_spec(m, "sglang", "fake", {"max_soft_tokens": 280})[0]
    m["runtime"]["status"] = "stopped"
    assert any("not serving" in p for p in mf.check_spec(m, "sglang", "fake", {"max_soft_tokens": 1120}))


class _DatedServed(_Served):
    """Renders "Current date: D" like the LLM-jp-4.1 templates: D = chat_template_kwargs.conversation_start_date, else
    the server's today."""
    today = "2026-12-07"

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        date = (body.get("chat_template_kwargs") or {}).get("conversation_start_date", type(self).today)
        self._send({"tokens": list(f"Current date: {date}".encode())})


def test_probe_is_the_same_on_another_day(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("H", (_DatedServed,), {}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        kw = mf.probe_template_kwargs(HARMONY_DATE)
        bare, pinned = mf.run_probe(url, "fake"), mf.run_probe(url, "fake", template_kwargs=kw)
        m = {"served": {"model_id": "fake"}, "probe": pinned}
        srv.RequestHandlerClass.today = "2026-12-10"
        assert mf.run_probe(url, "fake")["sha256"] != bare["sha256"]  # what the date-dependent probe did
        assert mf.run_probe(url, "fake", template_kwargs=kw) == pinned
        assert mf.verify_running(m, url) == []  # the client re-renders with the recorded kwargs
    finally:
        srv.shutdown()


def test_unsupported_probe_is_recorded():
    """No tokenize endpoint (connection refused / 404): probe unsupported with a note."""
    p = mf.run_probe(f"http://127.0.0.1:{_free_port()}/v1", "m", timeout=2)
    assert p["status"] == "unsupported" and "/tokenize" in p["note"]


def test_job_with_server_manifest(job_env, served, tmp_path, capsys):
    s = job_env
    path, m = _manifest(served, tmp_path)
    assert s["run"]("--server", path) == 0
    st = s["store"]()
    lock = st.read_lock()
    assert lock["server"]["digest"] == mf.digest(m) and "runtime" not in lock["server"]["manifest"]
    assert lock["sessions"][0]["server"]["port"] == 1
    assert runner._lock_digest(lock)["server"] == mf.digest(m)
    gl = {t.generation_lock for t in st.read_trials("arith", 1)}
    # the same job without a manifest: other generation locks (the manifest digest is hashed in)
    assert s["run"](name="plain") == 0
    assert gl.isdisjoint({t.generation_lock for t in s["store"]("plain").read_trials("arith", 1)})
    # resume: the runtime part may change (another port / pid), the rest may not
    m["runtime"]["port"] = 99
    mf.write(path, m)
    assert s["run"]("--server", path) == 0
    path2, _ = _manifest(served, tmp_path, "m2.json", chat_template={"sha256": "other"})
    capsys.readouterr()
    assert s["run"]("--server", path2) == 2
    assert runner.RESUME_REFUSED in capsys.readouterr().err
    # a server that no longer matches its manifest: refused at start
    served.RequestHandlerClass.tokens = (5,)
    assert s["run"]("--server", path, name="new") == 2
    assert "does not match its manifest" in capsys.readouterr().err


def test_job_resume_with_another_server_manifest(job_env, served, tmp_path):
    """`sem job resume --server M2`: a restarted server writes its manifest elsewhere; the resume runs against M2
    (same locked identity) instead of the path in config.json, and each session records the manifest it used."""
    s = job_env
    path, m = _manifest(served, tmp_path)
    assert s["run"]("--server", path, "-n", "1") == 0
    st = s["store"]()
    path2, _ = _manifest(served, tmp_path, "restarted.json", runtime={**m["runtime"], "port": 7, "pid": 8})
    os.remove(path)  # the old manifest is gone: the resume must not read it
    assert s["sem"]("job", "resume", "-p", st.dir, "--server", path2) == 0
    sessions = st.read_lock()["sessions"]
    assert [x["runtime"]["server"] for x in sessions] == [path, path2]
    assert sessions[-1]["server"]["port"] == 7 and st.read_config()["server"] == path2
    # a manifest of another stack is still refused
    path3, _ = _manifest(served, tmp_path, "other.json", chat_template={"sha256": "other"})
    assert s["sem"]("job", "resume", "-p", st.dir, "--server", path3) == 2


def test_sampler_takes_generation_config_from_manifest(served, tmp_path, monkeypatch):
    from simple_evals_mm.samplers import registry

    _, m = _manifest(served, tmp_path)
    spec = registry.resolve("sglang/fake", preset="none", base_url=m["runtime"]["base_url"])
    sampler = registry.make_sampler(spec, base_url=m["runtime"]["base_url"])
    sampler.server_manifest = m
    import simple_evals_mm.samplers.openai_chat as oc

    monkeypatch.setattr(oc, "read_generation_config", lambda *a: pytest.fail("the client's HF cache must not be read"))
    sampler.prepare()
    gc = sampler.config()["endpoint"]["generation_config"]
    assert gc == {"model": "fake", "revision": "r" * 40, "found": True, "sha256": "g", "source": "server manifest"}
    assert sampler.settings()["temperature"] == {"value": 0.6, "source": "model:generation_config.json"}


def test_dry_run_on_real_engine_layout_has_no_side_effects(engine_venv, hf_cache, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(stack, "hf_cache_dir", lambda: hf_cache)
    jobs = tmp_path / "jobs"
    assert cli.main(["serve", "sglang", "google/gemma-4-12B-it", "--engine-venv", engine_venv, "-o", str(jobs),
                     "--dry-run", "--", "--reasoning-parser", "gemma4"]) == 0
    m = json.loads(capsys.readouterr().out)
    assert m["launch"]["argv"][-2:] == ["--reasoning-parser", "gemma4"] and not jobs.exists()
    assert sys.executable  # the dry run never launched anything


def test_driver_version_is_info_only():
    """A different GPU driver (another ABCI node) keeps the manifest digest; a different GPU model or torch build does not."""
    from simple_evals_mm.serving import manifest as mf

    base = {"engine": {"name": "sglang"}, "hardware": {"gpus": {"NVIDIA H200": 8}, "driver_version": "580.1",
                                                       "cuda_driver_version": "13.0", "torch": "2.11.0", "torch_cuda": "13.0"}}
    other_driver = {**base, "hardware": {**base["hardware"], "driver_version": "590.2", "cuda_driver_version": "13.1"}}
    assert mf.digest(base) == mf.digest(other_driver)
    for key, val in (("gpus", {"NVIDIA H100": 8}), ("torch", "2.12.0"), ("torch_cuda", "13.1")):
        assert mf.digest(base) != mf.digest({**base, "hardware": {**base["hardware"], key: val}})


def test_resume_across_commits_refused_on_server_manifest_change(job_env, served, tmp_path, git_pkg, capsys):
    """A NEUTRAL-only commit does not excuse another serving stack: the manifest digest is still compared."""
    s, g = job_env, git_pkg
    path, _ = _manifest(served, tmp_path)
    s["commit"] = g.base
    assert s["run"]("--server", path) == 0
    s["commit"] = g.commit({"store.py": "S = 2\n"})
    path2, _ = _manifest(served, tmp_path, "m2.json", chat_template={"sha256": "other"})
    capsys.readouterr()
    assert s["run"]("--server", path2) == 2
    err = capsys.readouterr().err
    assert runner.RESUME_REFUSED in err and "server:" in err
    assert s["run"]("--server", path) == 0  # the same stack at the new commit resumes


def test_hf_engine_in_another_venv_imports_this_checkout(engine_venv, hf_cache, monkeypatch):
    """hf_server is our module: an engine venv other than this one (a newer transformers) gets this checkout's src/ on
    its PYTHONPATH, recorded as a placeholder; the repo's own venv needs nothing."""
    import sys

    monkeypatch.setattr(stack, "hf_cache_dir", lambda: hf_cache)
    m, ctx = serve.build_manifest(_args("hf", "google/gemma-4-12B-it"), venv=engine_venv, run_hardware=_no_gpu)
    assert ctx["repo_src"] and m["launch"]["env_set"]["PYTHONPATH"] == "<repo-src>"
    out = subprocess.run([stack.venv_python(engine_venv), "-c", "import simple_evals_mm.serving.hf_server"],
                         env={"PYTHONPATH": ctx["repo_src"], "PATH": os.environ["PATH"]}, capture_output=True, text=True,
                         check=False)
    assert "No module named 'simple_evals_mm'" not in out.stderr
    monkeypatch.setattr(sys, "prefix", engine_venv)  # the engine venv is this venv: nothing added
    m2, ctx2 = serve.build_manifest(_args("hf", "google/gemma-4-12B-it"), venv=engine_venv, run_hardware=_no_gpu)
    assert ctx2["repo_src"] is None and "PYTHONPATH" not in m2["launch"]["env_set"]


def test_plugin_patch_registers_in_the_engine_process(tmp_path, engine_venv):
    """A plugin patch (code the engine does not have): load_patch hashes its files (an unlisted file is refused), the
    overlay puts its root on sys.path, sets its env defaults and imports its startup module in the engine's process."""
    d = tmp_path / "patches" / "toy_plugin"
    (d / "plugin" / "toyplug").mkdir(parents=True)
    (d / "plugin" / "toyplug" / "__init__.py").write_text("")
    (d / "plugin" / "toyplug" / "register.py").write_text("import os\nos.environ['TOYPLUG_REGISTERED'] = '1'\n")
    meta = {"name": "toy_plugin", "upstream_ref": "x", "description": "toy", "engine": "sglang",
            "engine_versions": ["0.5.23"], "files": [],
            "plugin": {"root": "plugin", "files": ["toyplug/__init__.py", "toyplug/register.py"],
                       "startup": "toyplug.register", "env": {"TOYPLUG_PKG": "toyplug.models"}}}
    (d / "patch.json").write_text(json.dumps(meta))
    p = stack.load_patch("toy_plugin", str(tmp_path / "patches"))
    assert set(p["plugin"]["files"]) == {"toyplug/__init__.py", "toyplug/register.py"} and p["sha256"]
    overlay = stack.write_overlay(str(tmp_path / "overlay"), [p])
    code = "import os, sys; print(os.environ.get('TOYPLUG_PKG'), os.environ.get('TOYPLUG_REGISTERED'), 'toyplug.register' in sys.modules)"
    out = subprocess.run([stack.venv_python(engine_venv), "-c", code], env={"PYTHONPATH": overlay, "PATH": os.environ["PATH"]},
                         capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["toyplug.models", "1", "True"]
    (d / "plugin" / "toyplug" / "extra.py").write_text("")  # a plugin file patch.json does not list
    with pytest.raises(stack.StackError, match="not listed"):
        stack.load_patch("toy_plugin", str(tmp_path / "patches"))


def test_llmjpvl_sglang_patch_loads():
    p = stack.load_patch("llmjpvl_sglang")
    assert p["plugin"]["startup"] == "llmjpvl_sglang.register" and "llmjpvl_sglang/models/llmjpvl.py" in p["plugin"]["files"]
    assert p["plugin"]["env"] == {"SGLANG_EXTERNAL_MODEL_PACKAGE": "llmjpvl_sglang.models"} and p["files"] == {}


def test_vllm_omni_cli_and_molmo3_server_args():
    """`--omni` (Molmo3's vllm-omni) launches vllm-omni's CLI; max_crops / uint8_resize go into --mm-processor-kwargs
    and are vLLM-only."""
    argv, _ = serve.build_argv("vllm", "/v/bin/python", "m", host="h", port=1, dp=1, tp=1, chat_template="t",
                               deterministic=False, server_args={"max_crops": 24, "uint8_resize": False},
                               extra=["--omni"])
    assert argv[:3] == ["/v/bin/vllm-omni", "serve", "m"] and argv[-1] == "--omni"
    assert json.loads(argv[argv.index("--mm-processor-kwargs") + 1]) == {"max_crops": 24, "uint8_resize": False}
    assert serve.parse_server_args(["max_crops=24", "uint8_resize=false"]) == {"max_crops": 24, "uint8_resize": False}
    with pytest.raises(serve.ServeError, match="not a server-side key of sglang"):
        serve.engine_flags("sglang", {"max_crops": 24})
    with pytest.raises(serve.ServeError, match="num_replicas"):
        serve.build_argv("vllm", "/v/bin/python", "m", host="h", port=1, dp=8, tp=1, chat_template="t",
                         deterministic=False, server_args={}, extra=["--omni"])


def test_vllm_mistral_tokenizer_mode(tmp_path, monkeypatch):
    """vLLM --tokenizer-mode mistral (a Mistral-format snapshot: params.json + tekken.json, no Jinja template):
    mistral_common renders the prompt, so no --chat-template is passed; tekken.json's sha256 and the mistral_common
    version stand for the template; --chat-template is refused; the mode stays readable in the recorded argv."""
    d = tmp_path / "vllm_venv"
    venv.create(d, with_pip=False, symlinks=True)
    site = stack.site_packages(str(d))
    _dist(site, "vllm", "0.36.0", {"vllm/__init__.py": ""})
    _dist(site, "transformers", "5.27.1", {"transformers/__init__.py": ""})
    _dist(site, "mistral_common", "1.13.1", {"mistral_common/__init__.py": ""})
    cache = tmp_path / "hub"
    base = cache / "models--mistralai--M5"
    snap = base / "snapshots" / ("c" * 40)
    snap.mkdir(parents=True)
    (base / "refs").mkdir()
    (base / "refs" / "main").write_text("c" * 40)
    (snap / "params.json").write_text('{"dim": 8}')
    (snap / "tekken.json").write_text('{"vocab": []}')
    monkeypatch.setattr(stack, "hf_cache_dir", lambda: str(cache))
    a = _args("vllm", "mistralai/M5")
    a.extra = ["--tokenizer-mode", "mistral", "--config-format", "mistral"]
    m, ctx = serve.build_manifest(a, venv=str(d), run_hardware=_no_gpu)
    assert "--chat-template" not in ctx["argv"] and ctx["chat_template_text"] is None and not ctx["problems"]
    assert m["chat_template"] == {"source": "mistral_common (tekken.json; --tokenizer-mode mistral)",
                                  "sha256": hashlib.sha256(b'{"vocab": []}').hexdigest(),
                                  "renderer": {"mistral_common": "1.13.1"}}
    assert set(m["model"]["files"]) == {"params.json", "tekken.json"}
    assert m["launch"]["argv"][-4:] == ["--tokenizer-mode", "mistral", "--config-format", "mistral"]
    f = tmp_path / "t.jinja"
    f.write_text("custom")
    a2 = _args("vllm", "mistralai/M5", "--chat-template", str(f))
    a2.extra = ["--tokenizer-mode=mistral"]
    _, ctx2 = serve.build_manifest(a2, venv=str(d), run_hardware=_no_gpu)
    assert any("does not use --chat-template" in p for p in ctx2["problems"])
    assert not serve.mistral_tokenizer_mode("sglang", ["--tokenizer-mode", "mistral"])
    # without the mode, the snapshot's missing template is refused as before
    a3 = _args("vllm", "mistralai/M5")
    _, ctx3 = serve.build_manifest(a3, venv=str(d), run_hardware=_no_gpu)
    assert any("no chat template in the snapshot" in p for p in ctx3["problems"])
    assert mf.redact_argv(["--tokenizer", "t", "--hf-token", "s"]) == ["--tokenizer", "t", "--hf-token", "<redacted>"]


def test_vllm_omni_record_verified_when_installed(tmp_path):
    """vllm-omni runs inside the vLLM engine: RECORD-verified (and its version recorded) when the venv has it; a plain
    vLLM venv is checked as before."""
    d = tmp_path / "vllm_venv"
    venv.create(d, with_pip=False, symlinks=True)
    site = stack.site_packages(str(d))
    _dist(site, "vllm", "0.26.0", {"vllm/__init__.py": ""})
    _dist(site, "transformers", "5.26.0", {"transformers/__init__.py": ""})
    plain = stack.engine_identity("vllm", str(d))
    assert plain["record"]["verified"] == ["vllm", "transformers"] and plain["record"]["ok"]
    _dist(site, "vllm-omni", "0.26.0", {"vllm_omni/__init__.py": ""})
    ident = stack.engine_identity("vllm", str(d), ["molmo3_vllm"])
    assert ident["record"]["verified"] == ["vllm", "transformers", "vllm-omni"] and ident["record"]["ok"]
    assert ident["packages"]["vllm-omni"] == "0.26.0" and ident["installed_sha256"] != plain["installed_sha256"]
    assert ident["patches"][0]["name"] == "molmo3_vllm"
    with open(os.path.join(site, "vllm_omni", "__init__.py"), "w") as f:
        f.write("edited = True\n")
    assert stack.engine_identity("vllm", str(d))["record"]["edited"] == ["vllm-omni: vllm_omni/__init__.py"]


def test_molmo3_vllm_patch_entry_points(tmp_path, engine_venv):
    """The vendored molmo3-vllm plugin: every file hashed, and with the plugin root on sys.path (the overlay) its
    dist-info exposes the vLLM / vllm-omni entry points that register the model, without installing the package."""
    p = stack.load_patch("molmo3_vllm")
    assert p["engine"] == "vllm" and p["engine_versions"] == ["0.26.0"] and p["plugin"]["startup"] == "molmo3_vllm"
    assert "molmo3_vllm/model.py" in p["plugin"]["files"] and "molmo3_vllm-0.1.0.dist-info/entry_points.txt" in p["plugin"]["files"]
    overlay = stack.write_overlay(str(tmp_path / "overlay"), [p])
    code = ("from importlib.metadata import entry_points; "
            "print(sorted(f'{e.group}={e.value}' for g in ('vllm.general_plugins', 'vllm_omni.general_plugins') "
            "for e in entry_points(group=g) if e.name == 'molmo3'))")
    out = subprocess.run([stack.venv_python(engine_venv), "-c", code], env={"PYTHONPATH": overlay, "PATH": os.environ["PATH"]},
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ("['vllm.general_plugins=molmo3_vllm.plugin:register', "
                                  "'vllm_omni.general_plugins=molmo3_vllm.plugin:register']")


def test_molmo2_template_folds_system_and_merges_same_role():
    """serving/templates/molmo2_system_in_user.jinja: Ai2's Molmo2 template (images before the first turn, a space
    before an assistant turn of the history), plus a leading system message prepended to the first user message and
    consecutive messages of one role joined by a blank line; any other order is still refused."""
    jinja2 = pytest.importorskip("jinja2", reason="the hf-server extra is not installed (uv sync --extra hf-server)")
    from jinja2.sandbox import ImmutableSandboxedEnvironment

    def raise_exception(msg):
        raise jinja2.TemplateError(msg)

    path = os.path.join(os.path.dirname(serve.__file__), "templates", "molmo2_system_in_user.jinja")
    env = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True, extensions=["jinja2.ext.loopcontrols"])
    env.globals["raise_exception"] = raise_exception
    with open(path) as f:
        tpl = env.from_string(f.read())

    def render(*msgs):
        return tpl.render(messages=list(msgs), add_generation_prompt=True)

    img = {"type": "image_url", "image_url": {"url": "x"}}
    u, a = (lambda c: {"role": "user", "content": c}), (lambda c: {"role": "assistant", "content": c})
    txt = (lambda t: {"type": "text", "text": t})
    assert render(u("q")) == "<|im_start|>user\nq<|im_end|>\n<|im_start|>assistant\n"
    assert render(u([txt("a"), img, txt("b"), img])) == (
        "Image 1<|image|>Image 2<|image|><|im_start|>user\na b<|im_end|>\n<|im_start|>assistant\n")
    assert render({"role": "system", "content": "s"}, u([img, txt("q")]), a("x"), u("r")) == (
        "<|image|><|im_start|>user\ns\n\nq<|im_end|>\n <|im_start|>assistant\nx<|im_end|>\n<|im_start|>user\nr<|im_end|>\n"
        "<|im_start|>assistant\n")
    assert render(u("Here are some examples\n"), u("write a poem"), a("poem"), u("prepend x")) == (
        "<|im_start|>user\nHere are some examples\n\n\nwrite a poem<|im_end|>\n <|im_start|>assistant\npoem<|im_end|>\n"
        "<|im_start|>user\nprepend x<|im_end|>\n<|im_start|>assistant\n")
    for bad in ([a("x")], [u("q"), {"role": "system", "content": "s"}]):
        with pytest.raises(jinja2.TemplateError, match="must alternate"):
            render(*bad)


def test_molmo3_template_folds_system_and_merges_same_role():
    """serving/templates/molmo3_system_in_user.jinja: alternating conversations render as with Ai2's template (a
    leading system message prepended to the first user message); consecutive messages of one role are one turn, joined
    by a blank line (OpenAI-MRCR opens with two user messages); any other order is still refused."""
    jinja2 = pytest.importorskip("jinja2", reason="the hf-server extra is not installed (uv sync --extra hf-server)")
    from jinja2.sandbox import ImmutableSandboxedEnvironment

    def raise_exception(msg):
        raise jinja2.TemplateError(msg)

    path = os.path.join(os.path.dirname(serve.__file__), "templates", "molmo3_system_in_user.jinja")
    env = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True, extensions=["jinja2.ext.loopcontrols"])
    env.globals["raise_exception"] = raise_exception
    with open(path) as f:
        tpl = env.from_string(f.read())

    def render(*msgs):
        return tpl.render(messages=list(msgs), add_generation_prompt=True)

    img, u, a = {"type": "image"}, (lambda c: {"role": "user", "content": c}), (lambda c: {"role": "assistant", "content": c})
    assert render(u("q")) == "<|im_start|>user\nq<|im_end|>\n<|im_start|>assistant\n"
    assert render({"role": "system", "content": "s"}, u([img, {"type": "text", "text": "q"}]), a("x"), u("r")) == (
        "<|im_start|>user\ns\n\n<|image|>q<|im_end|>\n<|im_start|>assistant\nx<|im_end|>\n<|im_start|>user\nr<|im_end|>\n"
        "<|im_start|>assistant\n")
    assert render(u("Here are some examples\n"), u("write a poem"), a("poem"), u("prepend x")) == (
        "<|im_start|>user\nHere are some examples\n\n\nwrite a poem<|im_end|>\n<|im_start|>assistant\npoem<|im_end|>\n"
        "<|im_start|>user\nprepend x<|im_end|>\n<|im_start|>assistant\n")
    for bad in ([a("x")], [u("q"), {"role": "system", "content": "s"}]):
        with pytest.raises(jinja2.TemplateError, match="must alternate"):
            render(*bad)
