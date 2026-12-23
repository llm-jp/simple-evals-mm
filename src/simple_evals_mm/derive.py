"""`sem run --from JOB`: a derived job reuses an earlier job's trials where they are still valid.

For each (dataset, attempt, task) of the new job's plan, the source job's trial is classified:

  REUSE    same task_checksum and an identical generation_lock (rendered request, settings, endpoint / server
           manifest, seed, commit), and the source's current verification ran with the verifier lock this job would
           use: the trial and its verifier result are copied
  REGRADE  the generation is reusable, but the verifier differs (another judge / verifier lock, the dataset's
           verification files changed between the commits, or the source was not verified), or the task changed but
           only on the verification side (an answer-only change: request_change() renders the request from the new
           task and finds it identical to the one sent): the trial is copied and verified in the new job
  RERUN    everything else (no source trial, a transient source failure, changed task content, other generation
           settings, or the dataset's own / generation files changed between the commits): generated anew

Across commits, provenance.changed_datasets(generation commit, new commit) decides instead of requiring equal commits:
the generation_lock is recomputed with the commit that generated the trial (its `generation_commit`: a job resumed
across commits holds trials of several; everything except the commit must match) and the dataset must not have changed
dataset-own, generation-side or unknown files since that commit; verification-side changes (since the commit of the
source verification) only force a REGRADE.

`sem job resume` across commits runs plan() of the job against itself as its backstop: every stored non-transient
trial must come out REUSE or REGRADE.

`--reuse-unchanged` (opt-in, with --from): a trial that would be RERUN only because files changed since its generation
commit is copied and verified anew (REGRADE, reason REQUEST_UNCHANGED) when the request the new code would send is
provably the one it sent (unchanged_request()):
  - the messages: rendered from the new task by the new code and replayed against the trajectory (rendered_request:
    every system / user text, the images by content hash, the dataset's assistant turns, the model's answers fed back)
    equal the ones recorded; the dataset class attributes that shape a request without being recorded (send_history)
    are unchanged in every changed module (provenance.request_attrs)
  - the rest of the request: the same sampler config incl. its request body (sampling, effort, max tokens, provider
    pin, extra body) and server manifest digest (the generation_lock check, and check_reuse_unchanged() refuses the
    whole job when they differ), every recorded seed equals the one sent now (verifiers.trial_seed)
  - changed framework files are judged by what covers them: the message side (MESSAGE_MODULES) by the rendered
    request; the error policy (errors.py) only for trials that did not fail; the sampler code by the golden request
    bodies (tests/golden/samplers.json) of the job's API format, equal at both commits (this model's own body too, which
    must exist at both when it exists now), and only for trials whose max tokens were not refitted. Any other
    generation-side or unknown file (agent.py, trial.py, ...) still reruns.
Every such copy is verified in the new job (never REUSE), so the whole dataset is scored by the new verifier.

Copies are real copies (trial files stay append-only per job, no hard links) and carry
`reused_from: {job_id, job, trial_id, trial_name, decision, reason, verification_id, verifier_lock, generation_commit}`;
the images their trajectories reference are copied into the new job's images/. A copy keeps the source's timestamps
and usage; its cost was spent by the source job (runner.summarize_dataset reports it as reused_cost_usd, not as this
job's model cost).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections import Counter
from dataclasses import dataclass
from types import SimpleNamespace

from simple_evals_mm import dataset as dataset_mod
from simple_evals_mm import errors
from simple_evals_mm import store as store_mod
from simple_evals_mm.models import TrialResult

REUSE, REGRADE, RERUN = "reuse", "regrade", "rerun"
ANSWER_ONLY = "answer-only task change (the request rendered from the new task is identical to the one sent)"
REQUEST_UNCHANGED = ("request unchanged (--reuse-unchanged): files changed since generation, the request the new code "
                     "renders is identical to the one sent")
# framework modules (package-relative, provenance's names) whose only effect on a request is the messages: a change is
# judged by the rendered request (dataset.py: the Dataset base renders prompts / next turns; sources.py: loading;
# models.py / atif.py: the message and trajectory types)
MESSAGE_MODULES = ("dataset", "sources", "models", "atif")
# the golden request body keys (tests/golden/samplers.json) per API format
GOLDEN_PREFIX = {"openai_chat_completions": "chat:", "openai_responses": "responses:", "google_generate_content": "gemini:"}
SAMPLERS_GOLDEN = "tests/golden/samplers.json"
_IMAGE_RE = re.compile(r"images/[0-9a-f]{64}\.[A-Za-z0-9]+")


@dataclass
class Decision:
    kind: str
    reason: str
    trial: TrialResult | None = None
    commit: str | None = None  # the source trial's generation commit (REUSE / REGRADE)


@dataclass
class Context:
    """What the new job would generate and verify with (start_job / dry_run fill it)."""

    datasets: dict  # name -> Dataset
    tasks: dict  # name -> list[Task]
    checksums: dict  # name -> {task id: task_checksum}
    sampler_config: dict | None  # lock_config of the resolved sampler config
    server_digest: str | None
    commit: str | None
    verifier_locks: dict  # name -> the new job's verifier lock (dataset_mod.verifier_lock)
    judge_config: dict | None
    n_attempts: dict | int  # {dataset: attempts} (an int: the same for every dataset)
    generate_only: bool = False
    sampler_modules: list | None = None  # provenance.sampler_modules of the new job (None: every sampler counts)
    reuse_unchanged: bool = False  # --reuse-unchanged: see unchanged_request()
    agent: str = "direct"


def is_transient(cause: str | None) -> bool:
    """A failure that a resume regenerates (not a stored outcome): retried, or not counted in the score."""
    pol = errors.POLICY.get(cause or "")
    return bool(cause) and (pol is None or pol.retry or not pol.counts_in_score)


_transient = is_transient


def first_commit(lock: dict) -> str | None:
    """The commit of a job's first session (lock.json code.commits[0]; a job written before `commits` was recorded
    ran under one commit only)."""
    code = lock.get("code") or {}
    return (code.get("commits") or [code.get("commit")])[0]


def generation_commit(trial, lock: dict, cache: dict | None = None, _depth: int = 0) -> str | None:
    """The commit that generated `trial` (of the job whose lock.json is `lock`): its generation_commit; for a trial
    written before that field existed, a copy (`reused_from`) resolves through its source job, else the job's first
    commit (resuming across commits was refused until generation_commit was recorded, so such a job had one commit).
    `cache`: {source job dir: (lock, {trial id: (generation_commit, reused_from)})} shared across calls."""
    if trial.generation_commit:
        return trial.generation_commit
    r = trial.reused_from or {}
    if r.get("job") and _depth < 8:
        cache = {} if cache is None else cache
        key = os.path.abspath(r["job"])
        if key not in cache:
            src = store_mod.JobStore.from_path(key)
            try:
                src_lock = src.read_lock()
            except (OSError, ValueError):
                cache[key] = None
            else:
                cache[key] = (src_lock, {t.id: (t.generation_commit, t.reused_from)
                                         for n in src.datasets() for k in src.attempts(n) for t in src.read_trials(n, k)})
        if cache[key] is not None:
            src_lock, index = cache[key]
            hit = index.get(r.get("trial_id"))
            if hit is None:
                return first_commit(src_lock)
            return hit[0] or generation_commit(SimpleNamespace(generation_commit=None, reused_from=hit[1]), src_lock,
                                               cache, _depth + 1)
    return first_commit(lock)


def _sampler_diff(src_lock: dict, ctx: Context) -> list[str]:
    from simple_evals_mm.runner import diff_dicts
    from simple_evals_mm.samplers.base import lock_config

    old = lock_config(((src_lock.get("sampler") or {}).get("config")) or {}) or {}
    new = json.loads(json.dumps(ctx.sampler_config or {}, default=str))  # as stored: tuples are lists in lock.json
    return [line.strip().split(":", 1)[0] for line in diff_dicts(old, new)]


def plan(src: store_mod.JobStore, ctx: Context, changed_datasets=None, show=None) -> dict:
    """{name: {"decisions": {(k, task_id): Decision}, "counts": {...}, "reasons": {reason: n}}}. changed_datasets:
    provenance.changed_datasets, show(commit, repo-relative path) -> text | None: a file at a commit (both injected by
    tests)."""
    from simple_evals_mm import provenance

    if changed_datasets is None:
        changed_datasets = provenance.changed_datasets
    if show is None:
        show = provenance.show_file
    images = _HashStore()  # --reuse-unchanged: images named by content hash, never written
    judged: dict = {}  # (generation commit, dataset) -> why its changed files rule out reuse (None: they do not)
    src_lock = src.read_lock()
    src_server = (src_lock.get("server") or {}).get("digest")
    changes: dict = {}  # commit -> changed_datasets(commit, ctx.commit) or the error text

    def changed(commit: str | None) -> dict | str:
        if commit == ctx.commit:
            return {}
        if commit not in changes:
            try:
                changes[commit] = changed_datasets(commit, ctx.commit, sorted(ctx.datasets),
                                                   sampler_modules=ctx.sampler_modules)
            except Exception as e:  # noqa: BLE001 - an unknown commit: nothing can be compared
                changes[commit] = (f"cannot compare commits {str(commit)[:12]}..{str(ctx.commit)[:12]} "
                                   f"({type(e).__name__})")
        return changes[commit]

    sampler_diff = _sampler_diff(src_lock, ctx)
    gc_cache: dict = {}
    out = {}
    for name, ds in ctx.datasets.items():
        decisions: dict = {}
        vid = src.current_verification_id(name)
        vmeta = src.read_verification_meta(name, vid) if vid else None
        _, vresults = src.read_verification(name, vid) if vid else (None, {})
        verified = {k: {r.task_id for r in rs} for k, rs in vresults.items()}
        # the verifier lock this job would use, computed at the source verification's commit when the commits differ
        vcommit = (vmeta or {}).get("commit")
        vch = changed(vcommit) if vmeta is not None else {}
        ver_changed = [] if isinstance(vch, str) else sorted(set((vch.get(name) or {}).get("verification", [])) |
                                                             set((vch.get(name) or {}).get("dataset", [])))
        if vmeta is None:
            ver_reason = "the source job has no verification of this dataset"
        elif ctx.generate_only and ds.needs_judge:
            ver_reason = "this job verifies later (--generate-only): its judge is not resolved yet"
        elif isinstance(vch, str):
            ver_reason = vch
        elif ver_changed:
            ver_reason = f"verification files changed between the commits: {', '.join(ver_changed[:5])}"
        else:
            want = ctx.verifier_locks.get(name) if vcommit == ctx.commit else \
                dataset_mod.verifier_lock(ds, ctx.judge_config, vcommit)
            ver_reason = None if vmeta.get("verifier_lock") == want else \
                "another verifier lock (judge identity / settings, dataset args or verifier dependencies)"
        src_trials = {k: {t.task_name: t for t in src.read_trials(name, k)} for k in src.attempts(name)}
        n = ctx.n_attempts.get(name, 1) if isinstance(ctx.n_attempts, dict) else ctx.n_attempts
        for k in range(1, n + 1):
            for task in ctx.tasks[name]:
                t = src_trials.get(k, {}).get(task.id)
                gc = generation_commit(t, src_lock, gc_cache) if t is not None else None
                ch = changed(gc) if t is not None else {}
                gen_changed = [] if isinstance(ch, str) else provenance.generation_files(ch.get(name) or {})
                rc = None  # request_change(ds, task, t), computed once
                if t is not None and t.task_checksum != ctx.checksums[name].get(task.id):
                    rc = request_change(ds, task, t, ctx.agent, images) or ""
                why = None  # --reuse-unchanged: why the changed files rule out reusing this trial
                if t is not None and gen_changed and ctx.reuse_unchanged and not isinstance(ch, str):
                    key = (gc, name)
                    if key not in judged:
                        judged[key] = changed_files_problem(ch[name], gc, ctx, show)
                    why = judged[key] or unchanged_request(ds, task, t, k, ch[name], ctx, images, rc)
                if t is None:
                    d = Decision(RERUN, "no trial in the source job")
                elif _transient(t.cause):
                    d = Decision(RERUN, f"the source trial failed ({t.cause})")
                elif rc:
                    d = Decision(RERUN, "task content changed (task_checksum)")
                elif isinstance(ch, str):
                    d = Decision(RERUN, ch)
                elif gen_changed and (not ctx.reuse_unchanged or why):
                    d = Decision(RERUN, f"dataset / generation files changed between the commits: {', '.join(gen_changed[:5])}"
                                 + (" ..." if len(gen_changed) > 5 else "") + (f" (--reuse-unchanged: {why})" if why else ""))
                elif dataset_mod.generation_lock(t.trajectory, ctx.sampler_config, ctx.server_digest,
                                                 commit=gc) != t.generation_lock:
                    parts = []
                    if sampler_diff:
                        parts.append("sampler " + ", ".join(sampler_diff[:6]))
                    if src_server != ctx.server_digest:
                        parts.append("server manifest")
                    d = Decision(RERUN, "generation_lock differs (" + ("; ".join(parts) or "rendered request") + ")")
                elif t.task_checksum != ctx.checksums[name].get(task.id):
                    d = Decision(REGRADE, ANSWER_ONLY, t, gc)  # the source's result scored the old answer
                elif gen_changed:  # --reuse-unchanged, the request is the one sent: verified by the new verifier
                    d = Decision(REGRADE, REQUEST_UNCHANGED, t, gc)
                elif ver_reason is None and task.id in verified.get(k, set()):
                    d = Decision(REUSE, "identical generation and verifier", t, gc)
                else:
                    d = Decision(REGRADE, ver_reason or "the source trial was not verified", t, gc)
                decisions[(k, task.id)] = d
        counts = Counter(d.kind for d in decisions.values())
        rerun: dict = {}
        for (k, tid), d in decisions.items():
            if d.kind == RERUN:
                rerun.setdefault(tid, []).append(k)
        out[name] = {"decisions": decisions,
                     "counts": {REUSE: counts[REUSE], REGRADE: counts[REGRADE], RERUN: counts[RERUN]},
                     "reasons": dict(Counter(f"{d.kind}: {d.reason}" for d in decisions.values())),
                     "rerun_tasks": rerun, "source_verification": vid}
    return out



# ---------------------------------------------------------------- --reuse-unchanged
class _HashStore:
    """atif.ImageStore's naming (images/<sha256>.<ext>) without writing the files (a plan only compares names)."""

    def __init__(self):
        self._seen: dict = {}

    def put(self, path=None, data=None, media_type=None):
        import hashlib
        import mimetypes

        from simple_evals_mm import atif

        if path is not None and path in self._seen:
            rel = self._seen[path]
            return atif.ImageSource(media_type=media_type or atif._media_type(rel), path=rel)
        if data is None:
            with open(path, "rb") as f:
                data = f.read()
        media_type = media_type or (atif._media_type(path) if path else "image/png")
        ext = mimetypes.guess_extension(media_type) or ".bin"
        ext = {".jpe": ".jpg", ".jpeg": ".jpg"}.get(ext, ext)
        rel = f"images/{hashlib.sha256(data).hexdigest()}{ext}"
        if path is not None:
            self._seen[path] = rel
        return atif.ImageSource(media_type=media_type, path=rel)


def _module(path: str) -> str:
    """provenance's module name of a repo-relative package path (src/simple_evals_mm/samplers/base.py ->
    samplers.base); other paths (data files, datasets.lock entries) unchanged."""
    from simple_evals_mm import provenance

    rel = path.split(f"src/{provenance.PACKAGE}/", 1)[-1]
    if not rel.endswith(".py"):
        return rel
    rel = rel[: -len(".py")]
    return rel[: -len("/__init__")].replace("/", ".") if rel.endswith("/__init__") else rel.replace("/", ".")


def _sampler_side(module: str) -> bool:
    from simple_evals_mm import provenance

    return module.startswith("samplers") or module in provenance.HF_SERVER


def _golden_bodies(text: str | None, prefix: str) -> dict:
    try:
        return {k: v for k, v in json.loads(text or "{}").items() if k.startswith(prefix)}
    except ValueError:
        return {}


def changed_files_problem(rec: dict, commit: str | None, ctx: Context, show) -> str | None:
    """--reuse-unchanged, per dataset and generation commit: why the files changed since `commit` (a changed_datasets
    record) rule out reuse whatever the trial, or None. The per-trial part is unchanged_request()."""
    from simple_evals_mm import provenance

    if rec.get("unknown"):
        return f"unknown package files changed: {', '.join(_module(f) for f in rec['unknown'][:5])}"
    gen = [_module(f) for f in rec.get("generation", [])]
    other = [m for m in gen if m not in MESSAGE_MODULES and m != "errors" and not _sampler_side(m)]
    if other:
        return f"generation files the rendered request does not cover changed: {', '.join(other[:5])}"
    pys = [f for f in rec.get("dataset", []) + rec.get("generation", []) if f.endswith(".py") and ":" not in f]
    attrs = [f for f in pys if provenance.request_attrs(show(commit, f)) != provenance.request_attrs(show(ctx.commit, f))]
    if attrs:
        return f"a request attribute ({', '.join(provenance.REQUEST_ATTRS)}) changed in {', '.join(_module(f) for f in attrs)}"
    if any(_sampler_side(m) for m in gen):
        fmt = (ctx.sampler_config or {}).get("api_format")
        prefix = GOLDEN_PREFIX.get(fmt or "")
        if prefix is None:
            return f"the sampler code changed and the API format {fmt!r} has no golden request bodies"
        old, new = (_golden_bodies(show(c, SAMPLERS_GOLDEN), prefix) for c in (commit, ctx.commit))
        if not old or not new:
            return "the sampler code changed and no golden request bodies exist at both commits"
        differ = sorted(k for k in set(old) & set(new) if old[k] != new[k])
        if differ:
            return f"the sampler code changed the golden request bodies {', '.join(differ[:3])}"
        sc = ctx.sampler_config or {}
        names = {str(sc.get(k) or "").lower() for k in ("model", "api_model")} - {""}
        names |= {n.split("/")[-1] for n in names}
        own = [k for k, v in new.items() if str(((v or {}).get("body") or {}).get("model") or "").lower() in names
               or str(((v or {}).get("body") or {}).get("model") or "").lower().split("/")[-1] in names]
        missing = [k for k in own if k not in old]
        if missing:
            return f"the sampler code changed and this model's golden request body ({missing[0]}) is new since the trial"
    return None


def unchanged_request(ds, task, trial, k: int, rec: dict, ctx: Context, images=None, rc: str | None = None) -> str | None:
    """--reuse-unchanged, per trial (after changed_files_problem): None when the request the new code would send for
    attempt k of `task` is the one `trial` sent, else why not. `rc`: request_change() already computed ("" = same)."""
    from simple_evals_mm.verifiers import trial_seed

    gen = [_module(f) for f in rec.get("generation", [])]
    if "errors" in gen and trial.cause:
        return f"the error policy changed and the trial failed ({trial.cause})"
    why = rc if rc is not None else request_change(ds, task, trial, ctx.agent, images)
    if why:
        return why
    steps = [s for s in trial.trajectory.steps if s.source == "agent" and not s.is_copied_context]
    want = trial_seed(f"{task.id}__a{k}")
    if any((s.extra or {}).get("seed") not in (None, want) for s in steps):
        return "the seed sent differs from the one sent now"
    if any(_sampler_side(m) for m in gen):
        limit = (((ctx.sampler_config or {}).get("settings") or {}).get("max_output_tokens") or {}).get("value")
        sent = {(s.extra or {}).get("max_tokens_sent") for s in steps} - {None}
        if sent and sent != {limit}:
            return "the sampler code changed and the trial's max tokens were refitted (or not recorded)"
    return None


def check_reuse_unchanged(src_lock: dict, ctx: Context, agent_config: dict | None) -> list[str]:
    """--reuse-unchanged refuses a derived job whose model / sampler settings (request body, endpoint), server
    manifest or agent differ from the source's: it reuses trials of the same setting only."""
    problems = [f"  sampler {line}" for line in _sampler_diff(src_lock, ctx)]
    if ((src_lock.get("server") or {}).get("digest")) != ctx.server_digest:
        problems.append("  server manifest digest differs")
    if agent_config is not None and src_lock.get("agent") and src_lock.get("agent") != agent_config:
        problems.append(f"  agent {src_lock.get('agent')} -> {agent_config}")
    return problems


# ---------------------------------------------------------------- answer-only task changes
def sent_request(traj) -> list:
    """What the dataset contributed to the requests of a trajectory, as sent: every non-agent step and every assistant
    turn the dataset supplied (copied context), [source, ATIF message] with images by content hash; the model's own
    answers are left out (the replay feeds them back). The `messages` part of dataset.generation_lock without them."""
    return [["assistant" if s.is_copied_context else s.source, s.to_dict().get("message")]
            for s in traj.steps if s.is_copied_context or s.source != "agent"]


def rendered_request(ds, task, traj, images=None) -> list | str:
    """The requests the `direct` agent would send for `task` today, replayed against the trajectory: prompt(task),
    then per recorded model answer next_turn(task, history with that answer), up to where the trajectory stopped (a
    trial that failed at turn n has n-1 answers). Same form as sent_request(); a reason string when the request cannot
    be compared exactly (a role or tool call the trajectory does not record faithfully, more answers than turns).
    `images`: an atif.ImageStore to name the images with (default: a temporary one)."""
    from simple_evals_mm import atif
    from simple_evals_mm.agent import atif_message
    from simple_evals_mm.models import assistant

    answers = [s.text for s in traj.steps if s.source == "agent" and not s.is_copied_context]
    out, history, i = [], [], 0
    with tempfile.TemporaryDirectory() as tmp:  # images by content hash, as the job's images/ names them
        images = images or atif.ImageStore(tmp)
        turn = ds.prompt(task)
        while turn is not None:
            for m in turn:
                # agent.Direct records system / developer as "system" and anything else not assistant as "user":
                # only the roles it records exactly are compared
                if m.role not in ("system", "user", "assistant") or m.tool_calls or m.tool_call_id:
                    return f"a {m.role} message{' with tool calls' if m.tool_calls else ''} is not recorded exactly"
                copied = m.role == "assistant"
                step = atif.Step(step_id=0, source="agent" if copied else m.role, message=atif_message(m, images),
                                 is_copied_context=copied or None)
                out.append(["assistant" if copied else m.role, step.to_dict().get("message")])
                history.append(m)
            if i >= len(answers):
                break
            history.append(assistant(answers[i]))
            i += 1
            turn = ds.next_turn(task, history)
    if i < len(answers):
        return "the trajectory holds more answers than the task has turns"
    return out


def request_change(ds, task, trial, agent: str = "direct", images=None) -> str | None:
    """None when the request rendered from `task` (the current data) with the job's dataset settings is identical to
    the one `trial` sent: a task change that only the verifier sees (an answer fix). Else why not. `agent`: the job's
    agent (only `direct` is replayed)."""
    if agent != "direct":
        return f"the {agent} agent is not replayed"
    if trial.trajectory is None:
        return "the trial has no trajectory"
    got = rendered_request(ds, task, trial.trajectory, images)
    if isinstance(got, str):
        return got
    return None if got == sent_request(trial.trajectory) else "the request rendered from the new task differs"


def summary(p: dict) -> dict:
    """The printable part of a plan: counts, reasons and the rerun tasks ({task id: [attempts]}) per dataset."""
    return {name: {"counts": v["counts"], "reasons": v["reasons"], "rerun_tasks": v.get("rerun_tasks", {})}
            for name, v in p.items()}


def copy_trials(src: store_mod.JobStore, dst: store_mod.JobStore, p: dict, src_job_id: str,
                verifier_locks: dict) -> dict:
    """Copy the REUSE / REGRADE trials into the new job's trial files (append; trials already there or attempts
    already complete are left alone) with reused_from, and the images they reference. Returns {name: n copied}."""
    out = {}
    for name, v in p.items():
        n = 0
        by_attempt: dict = {}
        for (k, _tid), d in v["decisions"].items():
            if d.kind in (REUSE, REGRADE):
                by_attempt.setdefault(k, []).append(d)
        for k, ds in sorted(by_attempt.items()):
            if dst.is_complete(name, k):
                continue
            have = {t.task_name for t in dst.read_trials(name, k)}
            for d in ds:
                t = d.trial
                if t.task_name in have:
                    continue
                c = TrialResult.from_dict(t.to_dict())
                c.id = TrialResult.__dataclass_fields__["id"].default_factory()  # type: ignore[misc]
                c.reused_from = {"job_id": src_job_id, "job": os.path.abspath(src.dir), "trial_id": t.id,
                                 "trial_name": t.trial_name, "decision": d.kind, "reason": d.reason,
                                 "verification_id": v["source_verification"] if d.kind == REUSE else None,
                                 "verifier_lock": verifier_locks.get(name), "generation_commit": d.commit}
                c.verifier_lock = verifier_locks.get(name) or c.verifier_lock
                c.generation_commit = d.commit or c.generation_commit
                _copy_images(src.dir, dst.dir, t)
                dst.append_trial(name, c)
                n += 1
        out[name] = n
    return out


def _copy_images(src_dir: str, dst_dir: str, trial: TrialResult) -> None:
    for rel in set(_IMAGE_RE.findall(json.dumps(trial.to_dict()))):
        a, b = os.path.join(src_dir, rel), os.path.join(dst_dir, rel)
        if os.path.exists(a) and not os.path.exists(b):
            os.makedirs(os.path.dirname(b), exist_ok=True)
            shutil.copyfile(a, b + ".part")
            os.replace(b + ".part", b)


def reused_results(trials: list[TrialResult], name: str, k: int, vlock: str) -> dict:
    """{task_name: VerifierResult} copied from the source verification for the REUSE trials of one attempt whose
    planned verifier lock equals the lock of this verification."""
    out, cache = {}, {}
    for t in trials:
        r = t.reused_from or {}
        if r.get("decision") != REUSE or r.get("verifier_lock") != vlock or not r.get("verification_id"):
            continue
        key = (r["job"], r["verification_id"])
        if key not in cache:
            st = store_mod.JobStore.from_path(r["job"])
            try:
                _, res = st.read_verification(name, r["verification_id"])
            except OSError:
                res = {}
            cache[key] = {kk: {g.task_id: g for g in gs} for kk, gs in res.items()}
        g = cache[key].get(k, {}).get(t.task_name)
        if g is not None:
            out[t.task_name] = g
    return out
