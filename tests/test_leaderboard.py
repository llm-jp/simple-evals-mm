"""`sem site build`: v0.5 jobs -> site/data.js (metrics from the rows, provenance, refusal rules, the page's keys)."""

import json
import os
import re
import subprocess
from typing import ClassVar

import pytest

from simple_evals_mm import checks, errors, leaderboard
from simple_evals_mm import dataset as dataset_mod
from simple_evals_mm.models import Response, user
from simple_evals_mm.samplers import registry
from tests.fakes import ANSWERS, Arith

SITE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "site")
SLUG = "openrouter/fake/model"
ENDPOINT = {"provider_name": "FakeCloud", "tag": "fakecloud/bf16", "quantization": "bf16", "context_length": 32768,
            "max_completion_tokens": 8192, "canonical_slug": "fake/model-20261101", "price_per_mtok": {"prompt": 1.0, "completion": 2.0}}


class Arith2(Arith):
    name = "arith2"
    questions: ClassVar = ["2+2?", "capital of France?"]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def lb(job_env, tmp_path, monkeypatch):
    """job_env + a git checkout with an origin (one pushed and one local-only commit), start checks that record the
    RECORD check and Python, an OpenRouter-like fake model with a pinned endpoint, and a spec writer."""
    s = job_env
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(repo, "config", k, v)
    (repo / "a.txt").write_text("a")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "pushed")
    _git(repo, "push", "-q", "origin", "HEAD")
    pushed = _git(repo, "rev-parse", "HEAD")
    (repo / "b.txt").write_text("b")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "local only")
    s.update(repo=str(repo), pushed=pushed, local=_git(repo, "rev-parse", "HEAD"), commit=pushed)
    monkeypatch.setattr(checks, "start_checks", lambda allow_dirty=False, **kw: {
        "version": "0.5.0", "editable": False, "commit": s["commit"], "dirty": False,
        "python": {"version": "3.13.1 (main)", "platform": "linux", "implementation": "CPython"},
        "lock_check": {"ok": True, "lock_sha256": "l", "mismatches": []},
        "record_check": {"checked": 10, "ok": True, "mismatches": [], "not_installed": []}})
    monkeypatch.setitem(dataset_mod.DATASETS, "arith2", Arith2)
    monkeypatch.setitem(registry.PRESETS, SLUG, {})
    monkeypatch.setitem(registry.PRESETS, "openrouter/fake/alias", {"alias": True})
    smp = s["sampler"]
    smp.reply = lambda q: Response(text=ANSWERS[q], input_tokens=5, output_tokens=10, cost_usd=0.001,
                                   finish_reason="length" if q == "cut" else "stop", model="fake/model-20261101",
                                   provider="FakeCloud")
    smp.config = lambda: {"api_format": "openai_chat_completions", "provider": "openrouter", "model": "fake/model",
                          "preset": SLUG, "base_url": "https://openrouter.ai/api/v1", "endpoint": dict(ENDPOINT),
                          "settings": {"temperature": {"value": 0.6, "source": "preset:fake"},
                                       "top_k": {"value": None, "source": "provider default (not reported)"},
                                       "max_output_tokens": {"value": 8192, "source": "openrouter:endpoint max_completion_tokens"}}}

    def run(name, *extra, model=SLUG, datasets="arith"):
        return s["sem"]("run", "-m", model, "-d", datasets, "--job-name", name, "-o", s["jobs"], "-n", "1", *extra)

    def spec(settings, tasks=("arith",), path=None, **row):
        doc = {"jobs_dir": s["jobs"], "site": {"name": "t", "code_url": "https://example.com/r"},
               "categories": ["Text"],
               "tasks": {t: {"label": t.upper(), "category": "Text", "lang": "en", "grading": "exact"} for t in tasks},
               "benchmarks": [{"key": "Overall", "label": "Overall", "overall": True}],
               "models": [{"key": "m", "name": "Model", "dev": "Dev", "type": "open", "params": {"active": "7", "total": "7"}, **row,
                           "settings": settings}]}
        p = path or str(tmp_path / "leaderboard.yaml")
        with open(p, "w") as f:
            json.dump(doc, f)  # JSON is YAML
        return p

    def build(p, references=""):  # "" = no model cards (the checkout's references hold real models only)
        return leaderboard.build(p, repo=s["repo"], today="2026-11-02", references=references)

    s.update(run_lb=run, spec=spec, build=build)
    return s


def _refused(report, dataset="arith"):
    return [r for x in report["refused"] if x["dataset"] in (dataset, "*") for r in x["reasons"]]


def _edit_json(path, fn):
    with open(path) as f:
        d = json.load(f)
    fn(d)
    with open(path, "w") as f:
        json.dump(d, f)


def test_clean_job_metrics_and_provenance(lb, monkeypatch):
    s = lb
    monkeypatch.setattr(Arith, "questions", ["2+2?", "3+3?", "capital of France?", "cut"])
    assert s["run_lb"]("j", "-k", "2", "-r", "0") == 0
    data, report = s["build"](s["spec"]([{"label": "low", "job": "j"}]))
    assert report["refused"] == [] and report["shown"] == 1
    row = data["models"][0]
    assert row["maxLabel"] == "low" and "low" not in row and row["model"] == SLUG
    lvl = row["max"]
    c = lvl["tasks"]["arith"]
    # per attempt: 2+2 right, 3+3 wrong, Paris right, cut = 0 (budget_exhausted) -> 2 / 4
    assert c["score"] == pytest.approx(50.0) and c["std"] == pytest.approx(0.0) and c["n_repeats"] == 2
    assert c["causes"] == {"budget_exhausted": 2} and c["zeroed"] == 2 and c["excluded"] == 0
    assert c["causes_per_attempt"] == [{"budget_exhausted": 1}] * 2
    assert c["categories"] == {"math": pytest.approx(50.0), "other": pytest.approx(50.0)}
    assert c["cost"] == pytest.approx(0.001)  # every trial answered and paid
    assert c["tok"] == pytest.approx(0.010)  # 10 output tokens per answered trial, in K
    assert lvl["benchmarks"]["Overall"]["score"] == pytest.approx(50.0)
    st = s["store"]("j")
    lock = st.read_lock()
    p = c["prov"]
    assert p["job_id"] == lock["job_id"] and p["revision"] == "test-rev" and p["data_lock"] == "ok"
    assert p["tasks_sha256"] == lock["datasets"]["arith"]["tasks_sha256"] and p["n_tasks"] == 4 and p["n_attempts"] == 2
    assert p["verification_id"] == st.current_verification_id("arith") and p["verifier_lock"]
    assert p["identity"]["provider"] == ["FakeCloud"] and p["identity"]["changes"] == 0
    j = lvl["jobs"][lock["job_id"]]
    assert j["job"] == "j" and j["commit"] == s["pushed"] and j["version"] == "0.5.0" and j["python"] == "3.13.1"
    assert j["model"] == SLUG and j["model_identity"] == "pinned" and j["sessions"] == 1
    assert j["endpoint"] == {k: ENDPOINT[k] for k in ("provider_name", "tag", "quantization", "context_length", "max_completion_tokens")}
    assert j["base_url_host"] == "openrouter.ai" and j["settings"]["temperature"] == {"value": 0.6, "source": "preset:fake"}
    assert j["served_identity"] == {"canonical_slug": "fake/model-20261101"} and "--job-name j" in j["command"]
    assert lvl["provider"] == "FakeCloud" and lvl["quantization"] == "bf16" and lvl["alias"] is False
    assert data["tasks"][0]["n"] == 4 and data["site"]["version"] == "0.5.0" and data["site"]["n_runs"] == 2
    assert data["causes"]["zeroed"] == ["budget_exhausted", "refused", "context_overflow", "request_rejected"]


def test_row_combines_two_jobs_and_marks_alias(lb):
    s = lb
    assert s["run_lb"]("a", datasets="arith") == 0
    assert s["run_lb"]("b", datasets="arith2", model="openrouter/fake/alias") == 0
    data, report = s["build"](s["spec"]([{"label": "low", "job": "a", "datasets": {"arith2": "b"}}], tasks=("arith", "arith2")))
    assert report["refused"] == []
    lvl = data["models"][0]["max"]
    ja, jb = s["store"]("a").read_lock()["job_id"], s["store"]("b").read_lock()["job_id"]
    assert set(lvl["jobs"]) == {ja, jb}
    assert lvl["tasks"]["arith"]["prov"]["job_id"] == ja and lvl["tasks"]["arith2"]["prov"]["job_id"] == jb
    assert lvl["tasks"]["arith2"]["score"] == pytest.approx(100.0)
    assert lvl["alias"] is True and lvl["jobs"][jb]["model_identity"] == "alias"
    assert lvl["benchmarks"]["Overall"]["score"] == pytest.approx((100 * 2 / 3 + 100) / 2)
    assert data["models"][0]["model"] is None  # two models: the spec gives none, the jobs disagree


def _clean(lb, *extra, name="j"):
    assert lb["run_lb"](name, *extra) == 0
    return lb["store"](name)


REFUSALS = {
    "dirty": (lambda st, lb: _edit_json(os.path.join(st.dir, "lock.json"), lambda d: d["code"].update(dirty=True)),
              "dirty job"),
    "lock check": (lambda st, lb: _edit_json(os.path.join(st.dir, "lock.json"),
                                             lambda d: d["code"]["lock_check"].update(ok=False)), "uv.lock check failed"),
    "record check": (lambda st, lb: _edit_json(os.path.join(st.dir, "lock.json"),
                                               lambda d: d["code"]["record_check"].update(ok=False)), "RECORD check failed"),
    "data mismatch": (lambda st, lb: _edit_json(os.path.join(st.dir, "lock.json"),
                                                lambda d: d["datasets"]["arith"].update(data_lock="mismatch")),
                      "data differs from datasets.lock"),
    "data none": (lambda st, lb: _edit_json(os.path.join(st.dir, "lock.json"),
                                            lambda d: d["datasets"]["arith"].update(data_lock="none")),
                  "no datasets.lock entry"),
    "verification dirty": (lambda st, lb: _edit_json(os.path.join(st.verifier_dir("arith"), st.current_verification_id("arith"), "meta.json"),
                                                     lambda d: d.update(dirty=True)), "--allow-dirty"),
    "task change": (lambda st, lb: _edit_json(os.path.join(st.verifier_dir("arith"), st.current_verification_id("arith"), "meta.json"),
                                              lambda d: d.update(task_changes=["2+2?"])), "--allow-task-change"),
    "trials edited": (lambda st, lb: _replace(st.trials_path("arith", 1), '"4"', '"5"'), "job check: arith/trials_a1.jsonl: sha256 differs"),
}


def _replace(path, a, b):
    with open(path) as f:
        text = f.read()
    with open(path, "w") as f:
        f.write(text.replace(a, b, 1))


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_refusals_from_job_files(lb, case):
    st = _clean(lb)
    edit, reason = REFUSALS[case]
    edit(st, lb)
    data, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert data["models"] == [] and any(reason in r for r in _refused(report)), report


def test_answer_only_regrade_is_accepted(lb, monkeypatch):
    """An upstream answer fix regraded without --allow-task-change (the requests are identical) is shown, with the
    data it verified against; a task change whose request differs still needs --allow-task-change, which is refused."""
    st = _clean(lb)
    gen = st.read_lock()["datasets"]["arith"]
    monkeypatch.setattr(Arith, "truth", {**Arith.truth, "3+3?": "7"})
    assert lb["sem"]("job", "regrade", st.dir) == 0
    data, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert report["refused"] == [], report
    c = data["models"][0]["max"]["tasks"]["arith"]
    assert c["score"] == pytest.approx(100.0) and c["prov"]["answer_only_changes"] == ["3+3?"]
    assert c["prov"]["tasks_sha256"] == st.read_verification_meta("arith")["answer_only_changes"]["tasks_sha256"]
    assert c["prov"]["tasks_sha256"] != gen["tasks_sha256"] and c["prov"]["data_lock"] == "ok"

    _edit_json(os.path.join(st.verifier_dir("arith"), st.current_verification_id("arith"), "meta.json"),
               lambda d: d["answer_only_changes"].update(data_lock="mismatch"))
    data, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert any("data differs from datasets.lock" in r for r in _refused(report))

    monkeypatch.setattr(Arith, "prompt", lambda self, task: [user(task.id + " ")])  # what the model is sent changes
    monkeypatch.setattr(Arith, "truth", {**Arith.truth, "3+3?": "8"})
    assert lb["sem"]("job", "regrade", st.dir) == 2
    assert lb["sem"]("job", "regrade", st.dir, "--allow-task-change") == 0
    data, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert any("--allow-task-change" in r for r in _refused(report))


def test_refusal_commit_not_pushed_or_unknown(lb):
    lb["commit"] = lb["local"]
    _clean(lb, name="local")
    lb["commit"] = "0" * 40
    _clean(lb, name="unknown")
    _, report = lb["build"](lb["spec"]([{"label": "a", "job": "local"}, {"label": "b", "job": "unknown"}]))
    reasons = {x["setting"]: " ".join(x["reasons"]) for x in report["refused"]}
    assert "is not on origin (not pushed)" in reasons["a"] and "not verified" in reasons["b"]
    _, report = leaderboard.build(lb["spec"]([{"label": "a", "job": "local"}]), repo="/nonexistent")
    assert "not verified" in " ".join(_refused(report))


def test_refusal_incomplete_attempts(lb):
    lb["sampler"].fail = {"capital": KeyboardInterrupt()}
    with pytest.raises(KeyboardInterrupt):
        lb["run_lb"]("j")
    _, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    reasons = " ".join(_refused(report))
    assert "attempts incomplete (0 of 1 complete)" in reasons and "no current verification" in reasons


def test_refusal_no_and_stale_verification(lb, monkeypatch):
    monkeypatch.setattr(Arith, "questions", ["2+2?", "flaky"])
    lb["sampler"].fail = {"flaky": errors.SamplerError("503 overloaded")}
    st = _clean(lb, "--generate-only", "-r", "0")
    _, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert any("no current verification" in r for r in _refused(report))
    assert lb["sem"]("job", "regrade", st.dir) == 0
    _, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert _refused(report) == ["excluded trials (retry before publishing): provider_failed=1"]  # publish gate
    lb["sampler"].fail = {}
    assert lb["sem"]("job", "resume", "-p", st.dir, "-f", "provider_failed") == 0  # generate-only: not re-verified
    _, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert any("is stale: a1 trials changed" in r for r in _refused(report))


def test_refusal_served_without_manifest_selection_and_spec(lb):
    assert lb["run"](name="served") == 0  # sglang/fake, no --server manifest
    _clean(lb, "-l", "2", name="subset")
    _clean(lb, name="ok")
    p = lb["spec"]([{"label": "a", "job": "served"}, {"label": "b", "job": "subset"}], model=SLUG)
    _, report = lb["build"](p)
    reasons = {x["setting"]: " ".join(x["reasons"]) for x in report["refused"]}
    assert "served model (sglang) without a server manifest" in reasons["a"] and "is not the row's model" in reasons["a"]
    assert "task selection {'n_tasks': 2}" in reasons["b"]
    _, report = lb["build"](lb["spec"]([{"label": "a", "job": "ok", "effort": "high"},
                                        {"label": "b", "datasets": {"arith": "missing"}}]))
    reasons = {x["setting"]: " ".join(x["reasons"]) for x in report["refused"]}
    assert "job effort None is not the setting's effort high" in reasons["a"] and "not found" in reasons["b"]


def test_superseded_by_is_checked_and_carried_to_the_page(lb):
    """A model's `superseded_by` (a newer version; the Leaderboard pages hide the older one by default) must name
    another model row, and reaches data.js."""
    _clean(lb)
    p = lb["spec"]([{"label": "a", "job": "j"}])
    with open(p) as f:
        doc = json.load(f)
    doc["models"].append({**doc["models"][0], "key": "m2", "name": "Model 2"})
    doc["models"][0]["superseded_by"] = "m2"
    with open(p, "w") as f:
        json.dump(doc, f)
    data, _ = lb["build"](p)
    rows = {m["key"]: m for m in data["models"]}
    assert rows["m"]["superseded_by"] == "m2" and "superseded_by" not in rows["m2"]
    for bad in ("nope", "m"):
        doc["models"][0]["superseded_by"] = bad
        with open(p, "w") as f:
            json.dump(doc, f)
        with pytest.raises(leaderboard.SpecError, match="superseded_by must name another model key"):
            leaderboard.load_spec(p)


def test_flagship_is_checked_and_carried_to_the_page(lb):
    """`flagship: true` (the SEM-ECI time charts' default points) must be a bool, and reaches data.js."""
    _clean(lb)
    p = lb["spec"]([{"label": "a", "job": "j"}])
    with open(p) as f:
        doc = json.load(f)
    doc["models"].append({**doc["models"][0], "key": "m2", "name": "Model 2"})
    doc["models"][0]["flagship"] = True
    with open(p, "w") as f:
        json.dump(doc, f)
    data, _ = lb["build"](p)
    rows = {m["key"]: m for m in data["models"]}
    assert rows["m"]["flagship"] is True and "flagship" not in rows["m2"]
    doc["models"][0]["flagship"] = "yes"
    with open(p, "w") as f:
        json.dump(doc, f)
    with pytest.raises(leaderboard.SpecError, match="flagship must be true or false"):
        leaderboard.load_spec(p)


def test_allow_refs_accepts_a_recorded_ref(lb):
    st = _clean(lb)
    _edit_json(os.path.join(st.dir, "lock.json"), lambda d: d["datasets"]["arith"].update(data_lock="none"))
    _edit_json(os.path.join(st.dir, "config.json"), lambda d: d.update(datasets=["arith@v2"]))
    view = leaderboard.JobView(st.dir, leaderboard.GitCheck(lb["repo"]))
    assert any("no datasets.lock entry for ref @v2" in r for r in leaderboard.dataset_reasons(view, "arith"))
    assert leaderboard.dataset_reasons(view, "arith", allow_ref="v2") == []


def test_exclude_refuses_a_dataset_of_the_job_with_the_reason(lb):
    """A setting's `exclude` leaves out a dataset its job holds: refused with the spec's reason, not shown."""
    _clean(lb)
    data, report = lb["build"](lb["spec"]([{"label": "a", "job": "j", "exclude": {"arith": "an older task set"}}]))
    assert _refused(report) == ["excluded by the leaderboard spec: an older task set"]
    assert data["models"] == [] or "arith" not in data["models"][0]["max"]["tasks"]
    with pytest.raises(leaderboard.SpecError, match="excluded datasets not in `tasks`"):
        leaderboard.load_spec(lb["spec"]([{"label": "a", "job": "j", "exclude": {"other": "x"}}]))


def test_allow_excluded_shows_a_cell_with_excluded_trials_and_the_reason(lb, monkeypatch):
    """A setting's `allow_excluded` waives the publish gate for one dataset: the cell is shown and carries the reason;
    without it the cell is refused. A key whose dataset has no excluded trial is reported."""
    monkeypatch.setattr(Arith, "questions", ["2+2?", "flaky"])
    lb["sampler"].fail = {"flaky": errors.SamplerError("503 overloaded")}
    _clean(lb, "-r", "0")
    _, report = lb["build"](lb["spec"]([{"label": "a", "job": "j"}]))
    assert _refused(report) == ["excluded trials (retry before publishing): provider_failed=1"]
    data, report = lb["build"](lb["spec"]([{"label": "a", "job": "j", "allow_excluded": {"arith": "1 of 2: negligible"}}]))
    assert _refused(report) == []
    cell = data["models"][0]["max"]["tasks"]["arith"]
    assert cell["excluded"] == 1 and cell["excluded_note"] == "1 of 2: negligible"
    assert any("shown with 1 excluded trial(s)" in w for w in report["warnings"])
    lb["sampler"].fail = {}
    _clean(lb, name="ok")
    data, report = lb["build"](lb["spec"]([{"label": "a", "job": "ok", "allow_excluded": {"arith": "x"}}]))
    assert "excluded_note" not in data["models"][0]["max"]["tasks"]["arith"]
    assert any("allow_excluded but no excluded trial" in w for w in report["warnings"])
    with pytest.raises(leaderboard.SpecError, match="allow_excluded datasets not in `tasks`"):
        leaderboard.load_spec(lb["spec"]([{"label": "a", "job": "j", "allow_excluded": {"other": "x"}}]))


def test_notes_put_a_note_on_a_shown_cell(lb):
    """A setting's `notes` puts the text on the shown cell (the page marks it with §); the score is unchanged."""
    _clean(lb, name="ok")
    data, report = lb["build"](lb["spec"]([{"label": "a", "job": "ok"}]))
    plain = data["models"][0]["max"]["tasks"]["arith"]
    assert "note" not in plain
    data, report = lb["build"](lb["spec"]([{"label": "a", "job": "ok", "notes": {"arith": "public problems"}}]))
    cell = data["models"][0]["max"]["tasks"]["arith"]
    assert cell["note"] == "public problems" and cell["score"] == plain["score"] and _refused(report) == []
    with pytest.raises(leaderboard.SpecError, match="notes datasets not in `tasks`"):
        leaderboard.load_spec(lb["spec"]([{"label": "a", "job": "ok", "notes": {"other": "x"}}]))
    with pytest.raises(leaderboard.SpecError, match="`notes` maps datasets to the note"):
        leaderboard.load_spec(lb["spec"]([{"label": "a", "job": "ok", "notes": {"arith": ""}}]))


def test_results_leave_out_a_spec_excluded_dataset(lb, tmp_path):
    """`sem site results` (Explore, SEM-ECI's matrices) leaves out what the spec's `exclude` keeps off the page."""
    from simple_evals_mm import results

    _clean(lb)
    out = tmp_path / "res"
    results.build(lb["spec"]([{"label": "a", "job": "j", "exclude": {"arith": "not evaluated"}}]), str(out))
    index = json.loads((out / "index.json").read_text())
    assert index["settings"][0]["datasets"] == [] and not (out / "matrix" / "arith.json").exists()


def test_cli_build_writes_loadable_data_js(lb, tmp_path, capsys):
    _clean(lb)
    out = tmp_path / "site" / "data.js"
    p = lb["spec"]([{"label": "low", "job": "j"}, {"label": "high", "job": "missing"}])
    assert lb["sem"]("site", "build", p, "-o", str(out), "--repo", lb["repo"]) == 0
    assert "1 refused" in capsys.readouterr().out
    assert lb["sem"]("site", "build", p, "-o", str(out), "--repo", lb["repo"], "--strict") == 1
    text = out.read_text()
    assert text.startswith("window.LB = ") and text.rstrip().endswith(";")
    data = json.loads(text[len("window.LB = "):].rstrip().rstrip(";"))
    assert data["models"][0]["max"]["tasks"]["arith"]["score"] == pytest.approx(100 * 2 / 3)


# ---------------------------------------------------------------- the keys site/index.html reads
def _reads(text: str, var: str) -> set[str]:
    return set(re.findall(rf"(?<![\w.]){re.escape(var)}\.([A-Za-z_]\w*)", text))


JS_BUILTINS = {"length", "map", "filter", "slice", "toFixed", "join", "some", "every", "reduce", "find", "includes",
               "startsWith", "localeCompare", "toLocaleString", "replace", "flatMap", "sort", "forEach", "split",
               "style", "textContent"}  # DOM nodes that share a name (t = a <text> element in the chart)


def test_data_js_has_the_keys_the_page_reads(lb):
    """Every `D.x`, `SITE.x`, model `m.x`, level `lvl.x`, task / cell `t.x`, picked value `d.x`, job `j.x`, cell
    `c.x` and provenance `p.x` (inside settingsHTML) that site/index.html reads exists in the built data."""
    assert lb["run_lb"]("a", "-k", "2") == 0
    assert lb["run_lb"]("b", "-k", "2") == 0
    refs = os.path.join(lb["jobs"], "model_cards.yaml")
    with open(refs, "w") as f:
        json.dump({"format": "sem-model-cards/1", "models": {"fake": {
            "slugs": [SLUG], "source": "https://example.com/card", "scores": {"arith": {"value": 50.0}}}}}, f)
    data, report = lb["build"](lb["spec"]([{"label": "low", "job": "a"}, {"label": "high", "job": "b"}]), references=refs)
    assert not report["refused"]
    par = data["models"][0]["max"]["tasks"]["arith"]["parity"]  # the highest setting only
    assert par["card"] == 50.0 and par["result"] in ("✓", "⚠") and par["source"] == "https://example.com/card"
    assert "parity" not in data["models"][0]["low"]["tasks"]["arith"]
    with open(os.path.join(SITE, "index.html"), encoding="utf-8") as f:
        html = f.read()
    script = html[html.index("const D = window.LB;"):]
    panel = script[script.index("function settingsHTML"):script.index("// the model card's value for a cell")]
    row, lvl = data["models"][0], data["models"][0]["max"]
    cell = lvl["tasks"]["arith"]
    job = next(iter(lvl["jobs"].values()))
    optional = {"jammeval_paper", "jammeval_url", "jammeval_note"}  # spec texts the page falls back from

    def check(var, have, text=script, extra=()):
        missing = _reads(text, var) - set(have) - JS_BUILTINS - set(extra)
        assert not missing, f"index.html reads {var}.{sorted(missing)}, not in data.js"

    check("D", data, extra=optional)
    check("SITE", data["site"])
    check("m", row, extra={"note", "mid"})  # optional: a spec field (a line in the details); the levels between (3+)
    check("lvl", lvl)
    # a text-only subset cell only (test_subset_column_is_marked_and_left_out_of_aggregates); a cell shown with excluded
    # trials (test_allow_excluded_shows_a_cell_with_excluded_trials_and_the_reason); a cell note
    # (test_notes_put_a_note_on_a_shown_cell)
    cell_optional = {"subset", "excluded_note", "note"}
    check("t", set(data["tasks"][0]) | set(cell) | cell_optional | {"jammeval", "paper", "dataset", "description"})
    check("d", set(cell) | cell_optional)
    check("j", job, text=panel)
    check("c", cell, text=panel)
    check("p", cell["prov"], text=panel)
    with open(os.path.join(SITE, "parity", "index.html"), encoding="utf-8") as f:  # the Parity page
        parity_page = f.read()
    parity_js = script[script.index("function parityTitle"):script.index("function renderTable")] \
        + parity_page[parity_page.index("// Parity with model cards"):]
    optional_p = {"diff", "tol", "reason", "submetric", "ours", "card_name", "note", "link"}  # absent when not applicable
    check("p", set(cell["parity"]) | optional_p, text=parity_js)
    check("ep", job["endpoint"], text=panel)
    assert {"zeroed", "excluded"} <= set(data["causes"])


def test_served_job_needs_a_matching_manifest_digest():
    from simple_evals_mm.serving import manifest as server_mf

    mf = {"format": server_mf.FORMAT, "engine": {"name": "sglang", "version": "0.5.23", "patches": [{"name": "p"}]}}
    lock = {"code": {"commit": "c", "lock_check": {"ok": True}, "record_check": {"ok": True}},
            "sampler": {"provider": "sglang"}, "server": {"digest": server_mf.digest(mf), "manifest": mf}}
    ok = leaderboard.GitCheck(None)
    ok.cache["c"] = None
    assert leaderboard.job_reasons({}, lock, ok) == []
    lock["server"]["manifest"] = {**mf, "engine": {**mf["engine"], "version": "0.5.24"}}
    assert leaderboard.job_reasons({}, lock, ok) == ["server manifest digest does not match the recorded manifest"]


def test_committed_spec_loads(tmp_path):
    spec = leaderboard.load_spec(os.path.join(SITE, "leaderboard.yaml"))
    assert spec["models"] and all(len(m["settings"]) >= 1 for m in spec["models"])
    data, report = leaderboard.build(os.path.join(SITE, "leaderboard.yaml"), jobs_dir=str(tmp_path), repo="/nonexistent")
    assert data["models"] == [] and report["refused"]
    assert all("not found" in r["reasons"][0] or r["reasons"][0].startswith("excluded by the leaderboard spec")
               for r in report["refused"])
    assert [t["key"] for t in data["tasks"]] == list(spec["tasks"])


def test_publish_gate_refuses_excluded_trials_until_retried(lb, monkeypatch):
    """A transient failure (excluded from the mean) keeps the dataset off the page; after `sem job resume -f` it is
    shown, with every task counted."""
    monkeypatch.setattr(Arith, "questions", ["2+2?", "flaky"])
    lb["sampler"].fail = {"flaky": errors.SamplerError("503 overloaded")}
    st = _clean(lb, "-r", "0")
    _, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert _refused(report) == ["excluded trials (retry before publishing): provider_failed=1"]
    lb["sampler"].fail = {}
    assert lb["sem"]("job", "resume", "-p", st.dir, "-f", "provider_failed") == 0
    data, report = lb["build"](lb["spec"]([{"label": "low", "job": "j"}]))
    assert report["refused"] == [] and data["models"][0]["max"]["tasks"]["arith"]["excluded"] == 0


def test_cost_estimate_for_a_model_without_billed_cost(lb):
    s = lb
    smp = s["sampler"]
    base = smp.reply

    def unbilled(q):  # self-served: nothing billed
        r = base(q)
        r.cost_usd = None
        return r

    smp.reply = unbilled
    assert s["run_lb"]("j") == 0
    est = {"source": "OpenRouter fake/model", "date": "2026-11-12", "prompt": 2.0, "completion": 10.0}
    data, _ = s["build"](s["spec"]([{"label": "low", "job": "j"}], cost_estimate=est))
    lvl = data["models"][0]["max"]
    c = lvl["tasks"]["arith"]
    # 5 input and 10 output tokens per trial: (5 * 2 + 10 * 10) / 1e6
    assert c["cost_est"] is True and c["cost"] == pytest.approx(110 / 1e6)
    assert lvl["cost_estimate"] == est
    data, _ = s["build"](s["spec"]([{"label": "low", "job": "j"}]))  # no estimate: no cost
    assert data["models"][0]["max"]["tasks"]["arith"]["cost"] is None


def test_parity_markdown_lists_cells_and_explains_the_others():
    data = {"updated": "2026-11-14", "tasks": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}],
            "models": [{"name": "M", "maxLabel": "max", "max": {"tasks": {
                "a": {"score": 80.0, "parity": {"card": 81.0, "result": "✓"}},
                "b": {"score": 50.0, "parity": {"card": 60.0, "result": "⚠", "note": "cause unknown"}}}}}]}
    md = leaderboard.parity_markdown(data)
    assert "**1 of 2**" in md and "| A | 80.0 / 81.0 ✓ |" in md and "| B | 50.0 / 60.0 ⚠ |" in md
    assert "- **M (max), B** ⚠: cause unknown" in md


def test_column_comparability_and_reviewed_findings(monkeypatch):
    """Each column with jobs from more than one directory is checked with `sem jobs compare`; a finding the spec lists
    under comparability_reviewed no longer counts, an open one sets the status."""
    from simple_evals_mm import compare

    notes = {"a": ["? generation c1 -> c2: the golden request body changed for chat: X", "  generation note"],
             "b": ["✗ 1 of 2 tasks were sent different prompts (e.g. t)", "? something else"]}
    monkeypatch.setattr(compare, "_all_at_once", lambda names: None)
    monkeypatch.setattr(compare, "compare", lambda jobs, datasets, repo, changed: {
        "datasets": {datasets[0]: {"status": "x", "notes": notes[datasets[0]]}}})
    out = leaderboard.column_comparability({"a": ["j1", "j2"], "b": ["j1", "j3"], "c": ["j1"]},
                                  [{"match": "request body changed for chat: X", "note": "same meaning"}], ".")
    assert set(out) == {"a", "b"}  # one job: nothing to compare
    assert out["a"] == {"status": "ok", "notes": [], "reviewed": [notes["a"][0]]}
    assert out["b"]["status"] == "different" and out["b"]["notes"] == notes["b"]
    # a review scoped to one column (`dataset`) leaves the same finding open in the other columns
    notes["a"] = [notes["b"][0]]
    out = leaderboard.column_comparability({"a": ["j1", "j2"], "b": ["j1", "j3"]},
                                           [{"match": "tasks were sent different prompts", "dataset": "a", "note": "x"}],
                                           ".")
    assert out["a"]["status"] == "ok" and out["b"]["status"] == "different"


def test_corpus_level_datasets():
    """OmniDocBench scores an attempt as one corpus: its per-page rewards may be empty without blocking the site."""
    assert leaderboard.corpus_level("omnidocbench") and leaderboard.corpus_level("omnidocbench@" + "a" * 40)
    assert not leaderboard.corpus_level("gpqa") and not leaderboard.corpus_level("no_such_dataset")


def test_every_page_has_link_preview_tags(tmp_path):
    """Each content page of the site carries its own og: / twitter: tags with the shared image; stamp_assets versions
    the image URL on all of them (link previews cache by URL)."""
    import re
    import shutil

    from simple_evals_mm import leaderboard as lb

    site = os.path.join(os.path.dirname(__file__), "..", "site")
    for page in lb.OG_PAGES:
        with open(os.path.join(site, page), encoding="utf-8") as f:
            html = f.read()
        title = re.search(r"<title>(.*?)</title>", html).group(1)
        for tag in ('property="og:image"', 'property="og:title"', 'property="og:url"', 'name="twitter:card"'):
            assert tag in html, (page, tag)
        assert f'property="og:title" content="{title}"' in html, page
    out = tmp_path / "site"
    shutil.copytree(site, out, ignore=shutil.ignore_patterns("results", "data.js", "trends.js"))
    (out / "assets" / "og-image.png").write_bytes(b"new image")
    lb.stamp_assets(str(out))
    v = __import__("hashlib").sha256(b"new image").hexdigest()[:10]
    for page in lb.OG_PAGES:
        html = (out / page).read_text(encoding="utf-8")
        assert html.count(f"og-image.png?v={v}") == 2, page  # og:image and twitter:image


def test_stamp_assets_versions_every_local_script_and_style(tmp_path):
    """stamp_assets puts ?v=<content hash> on every local script / stylesheet of the stamped pages (subdirectory
    pages link them as ../name), and each stamped URL names an existing file."""
    import hashlib
    import re
    import shutil

    from simple_evals_mm import leaderboard as lb

    site = os.path.join(os.path.dirname(__file__), "..", "site")
    out = tmp_path / "site"
    shutil.copytree(site, out, ignore=shutil.ignore_patterns("results"))
    for name in ("data.js", "trends.js"):  # data files the build writes: any content will do
        (out / name).write_text(f"// {name}\n", encoding="utf-8")
    lb.stamp_assets(str(out))
    for page in lb.STAMPED:
        html = (out / page).read_text(encoding="utf-8")
        urls = re.findall(r'(?:src|href)="([^":#]+\.(?:js|css)(?:\?v=[0-9a-f]+)?)"', html)
        assert urls, page
        for u in urls:
            path, _, v = u.partition("?v=")
            f = (out / page).parent / path
            assert v, (page, u)
            assert v == hashlib.sha256(f.read_bytes()).hexdigest()[:10], (page, u)
    # idempotent
    before = {p: (out / p).read_text(encoding="utf-8") for p in lb.STAMPED}
    lb.stamp_assets(str(out))
    assert before == {p: (out / p).read_text(encoding="utf-8") for p in lb.STAMPED}


def test_subset_column_is_marked_and_left_out_of_aggregates(lb):
    """`subsets: {column: dataset}`: a text-only model's text-only version of a benchmark fills the column, marked,
    with no Overall, no parity, no task-set warning and no comparability column entry."""
    s = lb
    assert s["run_lb"]("t", datasets="arith2") == 0
    p = s["spec"]([{"label": "low", "job": "t", "subsets": {"arith": "arith2"}}], tasks=("arith",))
    data, report = s["build"](p)
    assert report["refused"] == [] and not [w for w in report["warnings"] if "task sets" in w]
    lvl = data["models"][0]["max"]
    cell = lvl["tasks"]["arith"]
    assert cell["subset"]["dataset"] == "arith2" and cell["score"] == pytest.approx(100.0)
    assert lvl["benchmarks"].get("Overall") is None  # a subset never counts in an aggregate
    assert leaderboard.setting_plan(leaderboard.load_spec(p), {"job": "t", "subsets": {"arith": "arith2"}}, s["jobs"],
                               os.path.dirname(p)) == {"arith": ("t", "arith2")}


# ---------------------------------------------------------------- SEM-ECI / Overall membership
def _spec_doc(tasks, **extra):
    return {"tasks": {k: {"label": k, **v} for k, v in tasks.items()}, **extra}


def test_eci_keys_are_checked(tmp_path):
    def load(tasks, **extra):
        p = tmp_path / "s.yaml"
        p.write_text(json.dumps(_spec_doc(tasks, **extra)))
        return leaderboard.load_spec(str(p))

    assert load({"gpqa": {}, "aime26": {"eci": False, "eci_reason": "r"}})
    with pytest.raises(leaderboard.SpecError, match="eci_reason"):
        load({"gpqa": {"eci": False}})
    with pytest.raises(leaderboard.SpecError, match="eci_reason"):
        load({"gpqa": {"overall": False}})
    with pytest.raises(leaderboard.SpecError, match="must be a bool"):
        load({"gpqa": {"eci": "no", "eci_reason": "r"}})
    with pytest.raises(leaderboard.SpecError, match="not causes counted as 0"):
        load({"gpqa": {"eci_missing": ["provider_failed"]}})  # excluded already: nothing to treat as missing
    assert load({"gpqa": {"eci_missing": ["context_overflow"], "eci_metric": "accuracy"}})
    with pytest.raises(leaderboard.SpecError, match="sem_eci"):
        load({"gpqa": {}}, sem_eci={"anchors": ["a"]})


def test_eci_status_rules_and_breadth_gate():
    spec = _spec_doc({"a": {}, "b": {}, "safety": {"eci": False, "eci_reason": "a safety measure"},
                      "side": {"overall": False, "eci_reason": "not in Overall"}},
                     sem_eci={"anchors": ["hi__max", "lo__x"], "min_settings": 3})
    every = {"hi__max", "lo__x", "m__low"}
    st = leaderboard.eci_status(spec, {"a": every, "b": {"hi__max", "m__low", "n__x"}, "safety": every, "side": every})
    assert st["a"] == {"eci": True, "overall": True, "reason": None}
    # b: three settings without the low anchor -> counts (the anchors only fix SEM-ECI's scale)
    assert st["b"] == {"eci": True, "overall": True, "reason": None}
    assert st["safety"] == {"eci": False, "overall": False, "reason": "a safety measure"}  # overall follows eci
    assert st["side"] == {"eci": True, "overall": False, "reason": "not in Overall"}
    # too few settings (even with both anchors): held back from both, with the reason; no gate without sem_eci
    held = leaderboard.eci_status(spec, {"a": {"hi__max", "lo__x"}})["a"]
    assert held["eci"] is False and held["overall"] is False and "run on 2 setting(s)" in held["reason"]
    assert leaderboard.eci_status(_spec_doc({"a": {}}), {})["a"]["eci"] is True


def test_eci_value_per_trial():
    from simple_evals_mm.models import VerifierResult
    from simple_evals_mm.tasks.aa_omniscience import AAOmniscience

    rule = leaderboard.eci_rule({"eci_missing": ["context_overflow"]})
    assert leaderboard.eci_value(VerifierResult("t", 1.0), rule, None) == 1.0
    assert leaderboard.eci_value(VerifierResult("t", 0.0, cause="context_overflow"), rule, None) is None
    assert leaderboard.eci_value(VerifierResult("t", 0.0, cause="refused"), rule, None) == 0.0
    assert leaderboard.eci_value(VerifierResult("t", None, cause="provider_failed"), rule, None) is None
    # a sub-score: a component of the dataset's metrics on the trial alone (AA-Omniscience: reward = accuracy,
    # component "index" = +1 / -1 / 0)
    ds = AAOmniscience()
    for grade, idx in (("CORRECT", 1.0), ("INCORRECT", -1.0), ("NOT_ATTEMPTED", 0.0)):
        r = VerifierResult("t", float(grade == "CORRECT"), details={"grade": grade})
        assert leaderboard.eci_value(r, leaderboard.eci_rule({"eci_metric": "index"}), ds) == idx
        assert leaderboard.eci_value(r, leaderboard.eci_rule({"eci_metric": "accuracy"}), ds) == r.reward


def test_overall_uses_the_counted_datasets_and_their_eci_score(lb, monkeypatch):
    s = lb
    monkeypatch.setattr(Arith, "questions", ["2+2?", "3+3?", "capital of France?", "cut"])
    assert s["run_lb"]("j", "-k", "2", "-r", "0", datasets="arith,arith2") == 0
    p = s["spec"]([{"label": "low", "job": "j"}], tasks=("arith", "arith2"))
    _edit_json(p, lambda d: d["tasks"]["arith"].update(eci_missing=["budget_exhausted"]))
    data, report = s["build"](p)
    assert report["refused"] == []
    c = data["models"][0]["max"]["tasks"]["arith"]
    # headline: the cut-off trial is 0 (2 of 4); SEM-ECI / Overall: missing (2 of 3)
    assert c["score"] == pytest.approx(50.0) and c["eci"]["score"] == pytest.approx(200 / 3)
    assert c["eci"]["missing"] == 2 and c["eci"]["std"] == pytest.approx(0.0)
    a2 = data["models"][0]["max"]["tasks"]["arith2"]["score"]
    ov = data["models"][0]["max"]["benchmarks"]["Overall"]["score"]
    assert ov == pytest.approx((200 / 3 + a2) / 2)
    assert data["benchmarks"][0]["tasks"] == ["arith", "arith2"]
    # arith2 out of SEM-ECI: out of Overall, with its reason on the task
    _edit_json(p, lambda d: d["tasks"]["arith2"].update(eci=False, eci_reason="a policy check"))
    data, _ = s["build"](p)
    assert data["benchmarks"][0]["tasks"] == ["arith"]
    assert data["models"][0]["max"]["benchmarks"]["Overall"]["score"] == pytest.approx(200 / 3)
    t2 = next(t for t in data["tasks"] if t["key"] == "arith2")
    assert (t2["eci"], t2["overall"], t2["eci_reason"]) == (False, False, "a policy check")
    # the breadth gate: one setting is not enough, so nothing counts and there is no Overall
    _edit_json(p, lambda d: d.update(sem_eci={"anchors": ["m__low", "m__low"], "min_settings": 2}))
    data, _ = s["build"](p)
    assert data["benchmarks"][0]["tasks"] == [] and "Overall" not in data["models"][0]["max"]["benchmarks"]
    assert "run on 1 setting(s)" in data["tasks"][0]["eci_reason"]


def test_results_write_the_eci_matrix_of_an_adjusted_dataset(lb, monkeypatch, tmp_path):
    from simple_evals_mm import results

    s = lb
    monkeypatch.setattr(Arith, "questions", ["2+2?", "3+3?", "cut"])
    assert s["run_lb"]("j", "-k", "2", "-r", "0") == 0
    p = s["spec"]([{"label": "low", "job": "j"}])
    out = tmp_path / "res"
    results.build(p, str(out))
    assert not (out / "eci").exists()  # nothing adjusted: the matrix is SEM-ECI's input
    _edit_json(p, lambda d: d["tasks"]["arith"].update(eci_missing=["budget_exhausted"]))
    results.build(p, str(out))
    mat = json.loads((out / "matrix" / "arith.json").read_text())
    eci = json.loads((out / "eci" / "arith.json").read_text())
    by = lambda m: {t: row[0][0] if row[0] else None for t, row in zip(m["tasks"], m["cells"], strict=True)}
    assert by(mat) == {"2+2?": 1.0, "3+3?": 0.0, "cut": 0.0}
    assert by(eci) == {"2+2?": 1.0, "3+3?": 0.0, "cut": None}  # the cut-off trials are missing, not 0
    rows = [r for f in (out / "trials" / "arith" / "s").iterdir() for r in json.loads(f.read_text())["rows"]]
    assert rows and all("e" not in r for r in rows)


def test_three_settings_and_a_setting_left_out_of_sem_eci(lb, tmp_path):
    """A row with three settings: `low` / `max` keep the two-setting shape and `mid` lists the one between; a setting
    with `eci: false` is shown (with its Overall) but does not count toward the breadth gate."""
    for name in ("a", "b", "c"):
        assert lb["run_lb"](name) == 0
    p = lb["spec"]([{"label": "low", "job": "a"}, {"label": "medium", "job": "b", "eci": False},
                    {"label": "high", "job": "c"}])
    _edit_json(p, lambda d: d.update(sem_eci={"anchors": ["m__high", "m__low"], "min_settings": 3}))
    data, report = lb["build"](p)
    assert not report["refused"]
    row = data["models"][0]
    assert (row["lowLabel"], row["maxLabel"]) == ("low", "high") and [lv["label"] for lv in row["mid"]] == ["medium"]
    assert row["mid"][0]["eci"] is False and "eci" not in row["max"]
    assert leaderboard.row_levels(row) == [row["low"], row["mid"][0], row["max"]]
    # medium is not counted: arith has 2 of the 3 settings the gate needs, so it is held back (and Overall is empty)
    t = data["tasks"][0]
    assert t["eci"] is False and "run on 2 setting(s)" in t["eci_reason"]
    _edit_json(p, lambda d: d.update(sem_eci={"anchors": ["m__high", "m__low"], "min_settings": 2}))
    data, _ = lb["build"](p)
    assert data["tasks"][0]["eci"] is True
    assert all(lv["benchmarks"]["Overall"]["score"] is not None for lv in leaderboard.row_levels(data["models"][0]))
    assert leaderboard.no_eci_settings(leaderboard.load_spec(p)) == {"m__medium"}


def test_setting_labels_unique_and_eci_bool(lb):
    with pytest.raises(leaderboard.SpecError, match="unique"):
        leaderboard.load_spec(lb["spec"]([{"label": "low", "job": "a"}, {"label": "low", "job": "b"}]))
    with pytest.raises(leaderboard.SpecError, match="must be a bool"):
        leaderboard.load_spec(lb["spec"]([{"label": "low", "job": "a", "eci": "no"}]))


def test_every_open_weight_model_on_the_site_has_its_size():
    """The size bands (Configs presets, the Trends page's open-weight-by-size chart) read each open-weight model's total
    parameters (`params: {total, active}` in site/leaderboard.yaml, from its model card): every one has them."""
    import yaml

    spec = os.path.join(os.path.dirname(__file__), "..", "site", "leaderboard.yaml")
    with open(spec, encoding="utf-8") as f:
        models = yaml.safe_load(f)["models"]
    missing = [m["key"] for m in models if m.get("type") != "proprietary"
               and not (m.get("params") and float(m["params"]["total"]) > 0 and m["params"].get("active"))]
    assert not missing, f"open-weight models without params (total, active): {missing}"



def test_each_organisation_line_has_at_most_one_current_flagship():
    """The SEM-ECI time charts show the flagship releases by default (Flagship / All models): a flagship is the
    developer's top model of its line (developer x proprietary / open-weight, text-only models a line of their own) at
    its release. So a line has one flagship per release date (the latest is the current one; none when the line's top
    model is not evaluated), and an older flagship release that is superseded is superseded by a flagship."""
    import re

    import yaml

    root = os.path.join(os.path.dirname(__file__), "..", "site")
    with open(os.path.join(root, "leaderboard.yaml"), encoding="utf-8") as f:
        models = yaml.safe_load(f)["models"]
    by_key = {m["key"]: m for m in models}
    lines = {}
    for m in models:
        if m.get("flagship"):
            lines.setdefault((m["dev"], m.get("type") == "proprietary", bool(m.get("text_only"))), []).append(m)
    for line, ms in lines.items():
        dates = [m["released"] for m in ms]
        assert len(dates) == len(set(dates)), f"{line}: two flagships released on one date: {[m['key'] for m in ms]}"
    for m in models:
        if m.get("flagship") and m.get("superseded_by"):
            assert by_key[m["superseded_by"]].get("flagship"), f"{m['key']}: superseded by a model that is not a flagship"
    with open(os.path.join(root, "data.js"), encoding="utf-8") as f:
        page = json.loads(f.read().strip()[len("window.LB = "):-1])
    assert ({m["key"] for m in page["models"] if m.get("flagship")}
            == {m["key"] for m in models if m.get("flagship")}), "data.js is out of date: sem site build"
    with open(os.path.join(root, "index.html"), encoding="utf-8") as f:
        home = f.read()
    assert "const DEF_CFG = new Set(CHARTS.latestCfgs(D.models));" in home
    for name in ("index.html", os.path.join("trends", "index.html")):
        with open(os.path.join(root, name), encoding="utf-8") as f:
            seg = re.search(r'<div class="seg" id="t-front".*?</div>', f.read()).group(0)
        assert re.search(r'data-v="front" aria-pressed="true"[^>]*>Flagship<', seg), name
    for name in ("trends-view.js", os.path.join("trends", "index.html")):
        with open(os.path.join(root, name), encoding="utf-8") as f:
            assert "let flagOnly = !/(?:^|&)tf=all(?:&|$)/" in f.read(), name


def test_the_time_charts_state_the_gap_only():
    """The SEM-ECI time charts give the current gap and no delay: their lines start at the earliest model evaluated
    here, so a "how long after proprietary" figure would measure the coverage. They have no footnote (the subtitle
    says what the index is)."""
    root = os.path.join(os.path.dirname(__file__), "..", "site")
    for name in ("trends-view.js", os.path.join("trends", "index.html")):
        with open(os.path.join(root, name), encoding="utf-8") as f:
            src = f.read()
        assert "after proprietary did" not in src and "fmtLag" not in src, name
        assert 'getElementById("time-fn").textContent' not in src, name


def test_the_scatter_card_has_no_subtitle_or_frontier_legend():
    """The score-vs-cost / output-tokens card: a short title (the axis title gives the unit, per question), no
    subtitle and no legend entry for the Pareto frontier (the line is named in the chart)."""
    with open(os.path.join(os.path.dirname(__file__), "..", "site", "index.html"), encoding="utf-8") as f:
        src = f.read()
    assert 'id="chart-sub"' not in src and "Higher and further left is better" not in src
    assert "the best score at or below each" not in src
    assert '"Output tokens per question"' in src  # the axis title
