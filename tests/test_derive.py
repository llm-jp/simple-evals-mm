"""`sem run --from JOB` (derive.py): per (dataset, attempt, task) REUSE / REGRADE / RERUN, copies with reused_from,
reused verifier results, `--dry-run` counts, lock.json derived_from."""

import functools
import json
import subprocess

import pytest

from simple_evals_mm import datalock, derive, provenance, runner
from simple_evals_mm import dataset as dataset_mod
from simple_evals_mm.models import Image, Task, Text, VerifierResult, user
from simple_evals_mm.samplers import registry
from tests.fakes import ANSWERS, VERDICT, Arith, FakeSampler, png


class JudgedArith(Arith):
    """Arith verified by the judge (its verifier lock includes the judge's identity)."""

    name = "jarith"
    needs_judge = True

    @staticmethod
    def verifier(task, traj, judge):
        from simple_evals_mm.models import user

        r = judge([user(task.id)])  # FakeSampler: the reply text is the verdict
        return VerifierResult(task.id, float("correct: yes" in r.text and traj.final_text == task.answer), method="judge")


class SettingsSampler(FakeSampler):
    """A fake whose config carries the resolved sampling (as the real samplers' config does)."""

    def config(self):
        return {**super().config(), "sampling": dict(self.spec.sampling)}


@pytest.fixture
def env(job_env, monkeypatch):
    s = job_env
    monkeypatch.setitem(dataset_mod.DATASETS, "jarith", JudgedArith)
    s["sampler"] = SettingsSampler(lambda q: ANSWERS[q])

    def make(spec, base_url=None):
        if "judge" in spec.model:
            return s["judge"]
        s["sampler"].spec = spec
        return s["sampler"]

    monkeypatch.setattr(registry, "make_sampler", make)

    def run(*extra, name="j", ds="arith"):
        return s["sem"]("run", "-m", "sglang/fake", "-d", ds, "--job-name", name, "-o", s["jobs"], "-n", "1",
                        "--judge-model", "sglang/judge", *extra)

    s["run"] = run
    return s


def _reused(st, ds="arith"):
    return {t.task_name: (t.reused_from or {}).get("decision") for t in st.read_trials(ds, 1)}


def test_identical_config_reuses_everything(env, capsys):
    s = env
    assert s["run"](name="a") == 0
    src = s["store"]("a")
    s["sampler"].calls = []
    capsys.readouterr()
    assert s["run"]("--from", src.dir, "--dry-run", "--json", name="b") == 0
    plan = json.loads(capsys.readouterr().out)["from"]["datasets"]["arith"]
    assert plan["counts"] == {"reuse": 3, "regrade": 0, "rerun": 0}
    assert s["run"]("--from", src.dir, name="b") == 0
    st = s["store"]("b")
    assert not s["sampler"].calls  # nothing generated
    assert _reused(st) == {"2+2?": "reuse", "3+3?": "reuse", "capital of France?": "reuse"}
    t = st.read_trials("arith", 1)[0]
    src_t = src.read_trials("arith", 1)[0]
    assert t.reused_from["job_id"] == src.read_lock()["job_id"] and t.reused_from["trial_id"] == src_t.id
    assert t.id != src_t.id and t.generation_lock == src_t.generation_lock
    lock = st.read_lock()
    assert lock["derived_from"]["counts"]["arith"] == {"reuse": 3, "regrade": 0, "rerun": 0}
    assert st.read_verification_meta("arith")["reused_results"] == 3
    assert runner.summarize_job(st)["arith"]["reward"] == runner.summarize_job(src)["arith"]["reward"]
    assert st.check() == []
    # resuming the derived job copies nothing twice
    assert s["run"]("--from", src.dir, name="b") == 0
    assert len(st.read_trials("arith", 1)) == 3


def test_judge_changed_regrades(env):
    s = env
    assert s["run"](name="a", ds="jarith") == 0
    s["judge"] = FakeSampler(VERDICT.format("yes"), slug="sglang/judge", endpoint={"model_id": "judge-2"})
    s["sampler"].calls = []
    assert s["run"]("--from", s["store"]("a").dir, name="b", ds="jarith") == 0
    st = s["store"]("b")
    assert not s["sampler"].calls and set(_reused(st, "jarith").values()) == {"regrade"}
    assert "another verifier lock" in st.read_trials("jarith", 1)[0].reused_from["reason"]
    assert "reused_results" not in st.read_verification_meta("jarith")  # verified anew with the new judge
    assert st.read_lock()["derived_from"]["counts"]["jarith"] == {"reuse": 0, "regrade": 3, "rerun": 0}


def test_sampler_setting_changed_reruns(env, capsys):
    s = env
    assert s["run"](name="a") == 0
    s["sampler"].calls = []
    capsys.readouterr()
    assert s["run"]("--from", s["store"]("a").dir, "--temperature", "0.3", "--dry-run", "--json", name="b") == 0
    plan = json.loads(capsys.readouterr().out)["from"]["datasets"]["arith"]
    assert plan["counts"] == {"reuse": 0, "regrade": 0, "rerun": 3}
    assert any("generation_lock differs (sampler sampling.temperature" in r for r in plan["reasons"])
    assert s["run"]("--from", s["store"]("a").dir, "--temperature", "0.3", name="b") == 0
    assert len(s["sampler"].calls) == 3 and set(_reused(s["store"]("b")).values()) == {None}


def test_task_content_changed_reruns_that_task(env, monkeypatch):
    """A task whose request changed is generated again (an answer-only change is regraded: test_job.py)."""
    s = env
    monkeypatch.setattr(Arith, "load", lambda self: [Task(id=q, data={"q": q}, answer=self.truth[q]) for q in self.questions])
    monkeypatch.setattr(Arith, "prompt", lambda self, task: [user(task.data["q"])])
    assert s["run"](name="a") == 0
    s["sampler"].reply = lambda q: ANSWERS[q.strip()]
    monkeypatch.setattr(Arith, "load", lambda self: [Task(id=q, data={"q": q + " "}, answer=self.truth[q])
                                                     if q == "3+3?" else Task(id=q, data={"q": q}, answer=self.truth[q])
                                                     for q in self.questions])
    s["sampler"].calls = []
    assert s["run"]("--from", s["store"]("a").dir, name="b") == 0
    assert [m[-1].text for m in s["sampler"].calls] == ["3+3? "]
    assert _reused(s["store"]("b")) == {"2+2?": "reuse", "capital of France?": "reuse", "3+3?": None}


def test_transient_source_failure_reruns(env):
    from simple_evals_mm import errors

    s = env
    s["sampler"].fail = {"capital": errors.SamplerError("503 overloaded")}
    assert s["run"]("-r", "0", name="a") == 0
    s["sampler"].fail, s["sampler"].calls = {}, []
    assert s["run"]("--from", s["store"]("a").dir, name="b") == 0
    assert [m[-1].text for m in s["sampler"].calls] == ["capital of France?"]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(repo, files: dict) -> str:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "c")
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("changed_file,expect", [("verifiers.py", "regrade"), ("tasks/arith.py", "rerun"),
                                                 ("agent.py", "rerun"), ("samplers/openai_chat.py", "rerun"),
                                                 ("samplers/gemini.py", "reuse"), ("store.py", "reuse"),
                                                 ("newmod.py", "rerun")])
def test_commits_differ(env, tmp_path, monkeypatch, changed_file, expect):
    """Different commits: provenance.changed_datasets decides (a verifier-side change regrades; a change of the
    dataset's own, the generation-side files, this job's sampler or an unknown package file reruns; another API
    format's sampler and NEUTRAL files reuse), in a temporary git repository."""
    s = env
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    pkg = "src/simple_evals_mm"
    c1 = _commit(repo, {f"{pkg}/__init__.py": "", f"{pkg}/verifiers.py": "V = 1\n", f"{pkg}/agent.py": "A = 1\n",
                        f"{pkg}/store.py": "S = 1\n", f"{pkg}/samplers/openai_chat.py": "C = 1\n",
                        f"{pkg}/samplers/gemini.py": "G = 1\n",
                        f"{pkg}/tasks/arith.py": "from simple_evals_mm import verifiers\n"})
    c2 = _commit(repo, {f"{pkg}/{changed_file}": "# changed\n"})
    monkeypatch.setattr(provenance, "changed_datasets", functools.partial(
        provenance.changed_datasets, repo=str(repo), package_dir=str(repo / pkg),
        modules={"arith": "simple_evals_mm.tasks.arith"}))
    s["commit"] = c1
    assert s["run"](name="a") == 0
    s["commit"] = c2
    s["sampler"].calls = []
    assert s["run"]("--from", s["store"]("a").dir, name="b") == 0
    st = s["store"]("b")
    assert st.read_lock()["derived_from"]["counts"]["arith"][expect] == 3
    if expect == "reuse":
        assert not s["sampler"].calls
    elif expect == "regrade":
        assert not s["sampler"].calls and "verification files changed" in st.read_trials("arith", 1)[0].reused_from["reason"]
        assert "reused_results" not in st.read_verification_meta("arith")
    else:
        assert len(s["sampler"].calls) == 3


def test_same_settings_other_commit_without_changes_reuses(env, tmp_path, monkeypatch):
    s = env
    monkeypatch.setattr(derive, "plan", functools.partial(derive.plan, changed_datasets=lambda a, b, names, **kw: {
        n: {"changed": False, "dataset": [], "generation": [], "verification": [], "unknown": []} for n in names}))
    s["commit"] = "c1"
    assert s["run"](name="a") == 0
    s["commit"] = "c2"
    s["sampler"].calls = []
    assert s["run"]("--from", s["store"]("a").dir, name="b") == 0
    st = s["store"]("b")
    # everything but the commit matches: the generation lock is recomputed with the source commit, the verifier lock
    # at the source verification's commit
    assert not s["sampler"].calls
    assert st.read_lock()["derived_from"]["counts"]["arith"] == {"reuse": 3, "regrade": 0, "rerun": 0}
    assert st.read_verification_meta("arith")["reused_results"] == 3


def _none_changed(a, b, names, **kw):
    return {n: {"changed": False, "generation_relevant": False, "dataset": [], "generation": [], "verification": [],
                "unknown": []} for n in names}


def test_mixed_commit_trials_classified_per_generation_commit(env, monkeypatch):
    """A job resumed across commits holds trials of two commits: each is classified with its own generation_commit
    (the generation_lock recomputed with it, provenance from it), not with the job's latest commit."""
    s = env
    monkeypatch.setattr(provenance, "is_ancestor", lambda a, b, **kw: True)
    monkeypatch.setattr(provenance, "changed_datasets", _none_changed)
    s["commit"] = "c1"
    s["sampler"].fail = {"capital": KeyboardInterrupt()}
    with pytest.raises(KeyboardInterrupt):
        s["run"](name="a")
    s["commit"], s["sampler"].fail = "c2", {}
    assert s["run"](name="a") == 0  # resumed in place at c2
    src = s["store"]("a")
    assert {t.task_name: t.generation_commit for t in src.read_trials("arith", 1)} == {
        "2+2?": "c1", "3+3?": "c1", "capital of France?": "c2"}

    # c3: the generation side changed since c1, not since c2
    def changed(a, b, names, **kw):
        out = _none_changed(a, b, names)
        if a == "c1":
            for n in names:
                out[n].update(changed=True, generation_relevant=True, generation=["src/simple_evals_mm/agent.py"])
        return out

    monkeypatch.setattr(provenance, "changed_datasets", changed)
    s["commit"], s["sampler"].calls = "c3", []
    assert s["run"]("--from", src.dir, name="b") == 0
    st = s["store"]("b")
    assert sorted(m[-1].text for m in s["sampler"].calls) == ["2+2?", "3+3?"]
    assert _reused(st) == {"2+2?": None, "3+3?": None, "capital of France?": "reuse"}
    by = {t.task_name: t for t in st.read_trials("arith", 1)}
    assert by["capital of France?"].generation_commit == "c2" and by["2+2?"].generation_commit == "c3"


def test_generation_commit_of_trials_written_before_it_was_recorded(env, monkeypatch):
    """Trials without generation_commit: a copy resolves through its source job, else the job's first commit."""
    s = env
    monkeypatch.setattr(derive, "plan", functools.partial(derive.plan, changed_datasets=_none_changed))
    s["commit"] = "c1"
    assert s["run"](name="a") == 0
    s["commit"] = "c2"
    assert s["run"]("--from", s["store"]("a").dir, name="b") == 0
    for name in ("a", "b"):  # strip the field, as in a job written before it existed
        path = s["store"](name).trials_path("arith", 1)
        with open(path) as f:
            rows = [json.loads(line) for line in f]
        with open(path, "w") as f:
            f.write("".join(json.dumps({k: v for k, v in r.items() if k != "generation_commit"}) + "\n" for r in rows))
    b = s["store"]("b")
    lock = b.read_lock()
    assert lock["code"]["commit"] == "c2"
    assert {derive.generation_commit(t, lock) for t in b.read_trials("arith", 1)} == {"c1"}  # copies of a's trials
    a = s["store"]("a")
    assert {derive.generation_commit(t, a.read_lock()) for t in a.read_trials("arith", 1)} == {"c1"}


# ---------------------------------------------------------------- --reuse-unchanged
DS_FILE = "src/simple_evals_mm/tasks/arith.py"


def _changed(gen=(), unknown=()):
    """changed_datasets stand-in: the dataset's own module changed between any two commits (plus `gen` / `unknown`)."""
    def changed(a, b, names, **kw):
        return {n: {"changed": True, "generation_relevant": True, "dataset": [DS_FILE], "generation": list(gen),
                    "verification": [], "unknown": list(unknown)} for n in names}
    return changed


@pytest.fixture
def pic(env, tmp_path, monkeypatch):
    """Arith with one image per task (file_fields); s["v2"] edits the data: {task id: {"q" / "image" / "answer"}}."""
    s = env
    imgs = {q: png(tmp_path / f"{i}.png", c) for i, (q, c) in enumerate(zip(Arith.questions, ("red", "blue", "green")))}
    s["v2"] = {}

    def load(self):
        out = []
        for q in self.questions:
            e = s["v2"].get(q, {})
            out.append(Task(id=q, data={"q": e.get("q", q), "image": e.get("image", imgs[q])},
                            answer=e.get("answer", self.truth[q])))
        return out

    monkeypatch.setattr(Arith, "file_fields", ("image",))
    monkeypatch.setattr(Arith, "load", load)
    monkeypatch.setattr(datalock, "entry", lambda name: {"revision": Arith.revision, **datalock.digest(
        Arith().load(), Arith.file_fields)})
    monkeypatch.setattr(Arith, "prompt", lambda self, task: [user(Text(task.data["q"]), Image(task.data["image"]))])
    s["sampler"].reply = lambda q: ANSWERS.get(q.split(" (")[0], "x")
    # the API format and model of the config, as a real sampler reports them (the golden request bodies are per format)
    monkeypatch.setattr(SettingsSampler, "config", lambda self: {
        "fake": True, "api_format": "openai_chat_completions", "model": "fake", "sampling": dict(self.spec.sampling)})

    def plan_with(changed=None, show=None):
        monkeypatch.setattr(derive, "plan", functools.partial(_PLAN, changed_datasets=changed or _changed(),
                                                              show=show or (lambda c, p: None)))

    s["plan_with"] = plan_with
    s["commit"] = "c1"
    assert s["run"](name="a") == 0
    s["commit"], s["sampler"].calls = "c2", []
    plan_with()
    return s


_PLAN = derive.plan


def _dry(s, *extra, name="b"):
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = s["run"]("--from", s["store"]("a").dir, *extra, "--dry-run", "--json", name=name)
    assert rc == 0
    return json.loads(buf.getvalue())["from"]


def test_reuse_unchanged_regenerates_only_the_changed_prompt(pic):
    """v2 changes one task's prompt and another task's answer only: without the flag the dataset change reruns every
    trial; with it only the task whose request changed is generated, the others are copied and verified anew."""
    s = pic
    s["v2"] = {"3+3?": {"q": "3+3? (a number)"}, "2+2?": {"answer": "four"}}
    assert _dry(s)["datasets"]["arith"]["counts"] == {"reuse": 0, "regrade": 0, "rerun": 3}
    plan = _dry(s, "--reuse-unchanged")["datasets"]["arith"]
    assert plan["counts"] == {"reuse": 0, "regrade": 2, "rerun": 1} and plan["rerun_tasks"] == {"3+3?": [1]}
    assert plan["reasons"][f"regrade: {derive.REQUEST_UNCHANGED}"] == 1
    assert plan["reasons"][f"regrade: {derive.ANSWER_ONLY}"] == 1

    assert s["run"]("--from", s["store"]("a").dir, "--reuse-unchanged", name="b") == 0
    assert [m[-1].text for m in s["sampler"].calls] == ["3+3? (a number)"]
    st, src = s["store"]("b"), s["store"]("a")
    by = {t.task_name: t for t in st.read_trials("arith", 1)}
    src_by = {t.task_name: t for t in src.read_trials("arith", 1)}
    r = by["capital of France?"].reused_from
    assert r["decision"] == "regrade" and r["reason"] == derive.REQUEST_UNCHANGED and r["generation_commit"] == "c1"
    assert r["job_id"] == src.read_lock()["job_id"] and r["trial_id"] == src_by["capital of France?"].id
    # the copy keeps its generation: timestamps, usage, generation commit
    c, o = by["capital of France?"], src_by["capital of France?"]
    assert (c.started_at, c.finished_at, c.usage, c.generation_commit) == (o.started_at, o.finished_at, o.usage, "c1")
    assert by["3+3?"].reused_from is None and by["3+3?"].generation_commit == "c2"
    lock = st.read_lock()
    assert lock["derived_from"]["reuse_unchanged"] is True
    assert lock["derived_from"]["counts"]["arith"] == {"reuse": 0, "regrade": 2, "rerun": 1}
    assert lock["sessions"][0]["runtime"]["reuse_unchanged"] is True
    # every trial verified by the new verifier (none copied from the source verification)
    meta = st.read_verification_meta("arith")
    assert "reused_results" not in meta and list(meta["answer_only_changes"]["tasks"]) == ["2+2?"]
    _, res = st.read_verification("arith")
    assert {g.task_id: g.reward for g in res[1]} == {"2+2?": 0.0, "3+3?": 0.0, "capital of France?": 1.0}
    assert st.check() == []
    summ = runner.summarize_job(st)["arith"]
    assert summ["reused_trials"] == 2


def test_reuse_unchanged_image_change_regenerates(pic, tmp_path):
    s = pic
    s["v2"] = {"capital of France?": {"image": png(tmp_path / "new.png", "black")}}
    plan = _dry(s, "--reuse-unchanged")["datasets"]["arith"]
    assert plan["rerun_tasks"] == {"capital of France?": [1]} and plan["counts"]["regrade"] == 2
    # the same bytes under another path are the same image
    same = tmp_path / "copy.png"
    same.write_bytes((tmp_path / "0.png").read_bytes())
    s["v2"] = {"2+2?": {"image": str(same)}}
    assert _dry(s, "--reuse-unchanged")["datasets"]["arith"]["rerun_tasks"] == {}


def test_reuse_unchanged_refuses_another_setting(pic, capsys):
    s = pic
    fr = _dry(s, "--reuse-unchanged", "--temperature", "0.3")
    assert fr["error"].startswith("--reuse-unchanged: the setting differs") and "datasets" not in fr
    assert any("sampling.temperature" in p for p in fr["problems"])
    capsys.readouterr()
    assert s["run"]("--from", s["store"]("a").dir, "--reuse-unchanged", "--temperature", "0.3", name="b") == 2
    assert "--reuse-unchanged: the setting differs" in capsys.readouterr().err and not s["sampler"].calls
    assert s["run"]("--reuse-unchanged", name="c") == 2  # needs --from


GOLDEN = {"chat: fake": {"body": {"model": "fake", "messages": []}}, "chat: other": {"body": {"model": "o"}}}


def _show(golden_old, golden_new, attrs_old="", attrs_new=""):
    def show(commit, path):
        if path == derive.SAMPLERS_GOLDEN:
            g = golden_old if commit == "c1" else golden_new
            return json.dumps(g) if g is not None else None
        return attrs_old if commit == "c1" else attrs_new
    return show


@pytest.mark.parametrize("gen,show,expect", [
    (["src/simple_evals_mm/dataset.py", "src/simple_evals_mm/sources.py"], None, "regrade"),
    (["src/simple_evals_mm/agent.py"], None, "rerun"),
    (["src/simple_evals_mm/samplers/openai_chat.py"], None, "rerun"),  # no golden request bodies
    (["src/simple_evals_mm/samplers/openai_chat.py"], _show(GOLDEN, GOLDEN), "regrade"),
    (["src/simple_evals_mm/samplers/openai_chat.py"], _show(GOLDEN, {**GOLDEN, "chat: other": {"body": {}}}), "rerun"),
    (["src/simple_evals_mm/samplers/openai_chat.py"], _show({"chat: other": GOLDEN["chat: other"]}, GOLDEN), "rerun"),
    (["src/simple_evals_mm/errors.py"], None, "regrade"),
    ([], _show(None, None, "class A:\n    send_history = True\n", "class A:\n    send_history = False\n"), "rerun"),
    ([], _show(None, None, "class A:\n    x = 1\n", "class A:\n    x = 2\n"), "regrade"),
])
def test_reuse_unchanged_framework_files(pic, monkeypatch, gen, show, expect):
    """Changed framework files are judged by what covers them: the message side by the rendered request, the sampler
    code by the golden request bodies of the API format (this model's own body must exist at both commits), the error
    policy for trials that did not fail; the agent (or an unknown file) and a changed send_history rerun."""
    s = pic
    s["plan_with"](_changed(gen), show)
    plan = _dry(s, "--reuse-unchanged")["datasets"]["arith"]
    assert plan["counts"][expect] == 3, plan["reasons"]


def test_reuse_unchanged_failed_trial_reruns_after_an_error_policy_change(env, tmp_path, monkeypatch):
    from simple_evals_mm import errors

    s = env
    s["sampler"].fail = {"capital": errors.SamplerError("content filter", errors.REFUSED)}
    assert s["run"](name="a") == 0
    s["sampler"].fail, s["commit"] = {}, "c2"
    monkeypatch.setattr(derive, "plan", functools.partial(_PLAN, changed_datasets=_changed(
        ["src/simple_evals_mm/errors.py"]), show=lambda c, p: None))
    plan = _dry(s, "--reuse-unchanged")["datasets"]["arith"]
    assert plan["rerun_tasks"] == {"capital of France?": [1]}
    assert any("the error policy changed and the trial failed (refused)" in r for r in plan["reasons"])
    monkeypatch.setattr(derive, "plan", functools.partial(_PLAN, changed_datasets=_changed(
        unknown=["src/simple_evals_mm/newmod.py"]), show=lambda c, p: None))
    assert _dry(s, "--reuse-unchanged")["datasets"]["arith"]["counts"]["rerun"] == 3


def test_reuse_unchanged_job_compares_with_a_job_generated_at_the_new_commit(pic):
    """The derived job holds copies generated at c1 and new trials at c2: `sem jobs compare` against a job generated
    entirely at c2 finds the same tasks and the same prompts (the file change is a note)."""
    from simple_evals_mm import compare

    s = pic
    s["v2"] = {"3+3?": {"q": "3+3? (a number)"}}
    assert s["run"]("--from", s["store"]("a").dir, "--reuse-unchanged", name="b") == 0
    assert s["run"](name="c") == 0
    rep = compare.compare([s["store"]("b").dir, s["store"]("c").dir], changed=_changed())
    d = rep["datasets"]["arith"]
    assert d["status"] == "ok", d["notes"]
    assert any("prompts sent are identical" in n for n in d["notes"])


def test_copied_trials_cost_counted_in_their_source_job(env):
    """A copy keeps its usage, but its cost was spent by the source job: the derived job's model cost covers the trials
    it generated, the copies' cost is reported apart (reused_cost_usd)."""
    from simple_evals_mm import errors
    from simple_evals_mm.models import Response

    s = env
    s["sampler"].reply = lambda q: Response(text=ANSWERS[q], input_tokens=3, output_tokens=1, finish_reason="stop",
                                            cost_usd=0.25)
    s["sampler"].fail = {"capital": errors.SamplerError("503 overloaded")}
    assert s["run"]("-r", "0", name="a") == 0
    s["sampler"].fail = {}
    assert s["run"]("--from", s["store"]("a").dir, name="b") == 0
    a, b = runner.summarize_job(s["store"]("a"))["arith"], runner.summarize_job(s["store"]("b"))["arith"]
    assert a["model_cost_usd"] == 0.5 and a["reused_trials"] == 0
    assert (b["model_cost_usd"], b["reused_trials"], b["reused_cost_usd"]) == (0.25, 2, 0.5)


def test_reuse_unchanged_dry_run_without_a_server(pic, monkeypatch):
    """No endpoint to resolve the settings against (a served model whose server is not up): the dry run plans with the
    source's sampler config and server manifest, and says so."""
    s = pic
    s["v2"] = {"3+3?": {"q": "3+3? (a number)"}}

    def down(self):
        raise ConnectionError("no server")

    monkeypatch.setattr(SettingsSampler, "prepare", down, raising=False)
    fr = _dry(s, "--reuse-unchanged")
    assert "stand in" in fr["note"] and fr["datasets"]["arith"]["rerun_tasks"] == {"3+3?": [1]}


def test_sampler_diff_compares_the_config_as_stored():
    """lock.json holds JSON (a tuple of the live config is a list there): not a difference."""
    ctx = derive.Context(datasets={}, tasks={}, checksums={}, sampler_config={"efforts": ("low", "high")},
                         server_digest=None, commit=None, verifier_locks={}, judge_config=None, n_attempts=1)
    assert derive._sampler_diff({"sampler": {"config": {"efforts": ["low", "high"]}}}, ctx) == []
    assert derive._sampler_diff({"sampler": {"config": {"efforts": ["low"]}}}, ctx) == ["efforts"]
