"""Answer-only task changes (derive.request_change): the request rendered from the changed task, replayed against the
recorded trajectory, must equal the one sent (texts, images by content, assistant turns the dataset supplies, every
turn of a multi-turn task up to where the trial stopped)."""

from dataclasses import replace
from typing import ClassVar

from simple_evals_mm import derive, errors
from simple_evals_mm.dataset import Dataset
from simple_evals_mm.models import Image, Message, Task, Text, assistant, user
from tests.fakes import FakeSampler, png, trial


class Pic(Dataset):
    name = "pic"
    file_fields = ("image",)

    def prompt(self, task):
        return [user(Text(task.data["q"]), Image(task.data["image"]))]


class Chat(Dataset):
    """Two turns; the second shows `hint` (data the model sees) and never the answer."""

    name = "chat"

    def prompt(self, task):
        return [Message("system", [Text("be brief")]), user(task.data["q"]), assistant("ok"), user("go")]

    def next_turn(self, task, history):
        return [user("hint: " + task.data["hint"])] if sum(m.role == "assistant" for m in history) == 2 else None


def test_answer_change_keeps_the_request_and_an_image_change_does_not(tmp_path):
    ds, img = Pic(), png(tmp_path / "a.png")
    task = Task(id="t", data={"q": "what?", "image": img}, answer="A")
    t = derive.TrialResult("t", "t__a1", 1, "x", {}, trial(ds, task, FakeSampler("B"), tmp_path))
    assert derive.request_change(ds, replace(task, answer="B"), t) is None
    assert derive.request_change(ds, replace(task, data={**task.data, "q": "what!"}), t) is not None
    other = png(tmp_path / "b.png", color="blue")
    assert derive.request_change(ds, replace(task, data={**task.data, "image": other}), t) is not None
    same_bytes = tmp_path / "c.png"
    same_bytes.write_bytes((tmp_path / "a.png").read_bytes())  # another path, the same content: the same request
    assert derive.request_change(ds, replace(task, data={**task.data, "image": str(same_bytes)}), t) is None
    assert derive.request_change(ds, replace(task, answer="B"), t, agent="other") is not None


def test_multi_turn_replay(tmp_path):
    ds = Chat()
    task = Task(id="t", data={"q": "q?", "hint": "h1"}, answer="A")
    done = derive.TrialResult("t", "t__a1", 1, "x", {}, trial(ds, task, FakeSampler("ans"), tmp_path))
    assert len(done.trajectory.agent_steps) == 2
    assert derive.request_change(ds, replace(task, answer="Z"), done) is None
    assert derive.request_change(ds, replace(task, data={**task.data, "hint": "h2"}), done) is not None  # turn 2
    # a trial that failed at the second turn sent its messages but holds one answer: the replay stops there too
    failed = derive.TrialResult("t", "t__a1", 1, "x", {}, trial(
        ds, task, FakeSampler("ans", fail={"hint": errors.SamplerError("refused", cause="refused")}), tmp_path))
    assert len(failed.trajectory.agent_steps) == 1
    assert derive.request_change(ds, replace(task, answer="Z"), failed) is None
    assert derive.request_change(ds, replace(task, data={**task.data, "hint": "h2"}), failed) is not None


def test_a_turn_more_or_less_differs(tmp_path):
    class OneTurn(Chat):
        def next_turn(self, task, history):
            return None

    class ThreeTurns(Chat):
        def next_turn(self, task, history):
            return [user("more")] if sum(m.role == "assistant" for m in history) < 4 else None

    task = Task(id="t", data={"q": "q?", "hint": "h"}, answer="A")
    t = derive.TrialResult("t", "t__a1", 1, "x", {}, trial(Chat(), task, FakeSampler("ans"), tmp_path))
    assert derive.request_change(OneTurn(), task, t) is not None
    assert derive.request_change(ThreeTurns(), task, t) is not None


def test_roles_the_trajectory_does_not_record_exactly_are_not_compared(tmp_path):
    class Dev(Pic):
        roles: ClassVar = ["system"]

        def prompt(self, task):
            return [Message(self.roles[0], [Text("x")]), user(task.data["q"])]

    task = Task(id="t", data={"q": "q?"}, answer="A")
    t = derive.TrialResult("t", "t__a1", 1, "x", {}, trial(Dev(), task, FakeSampler("B"), tmp_path))
    assert derive.request_change(Dev(), task, t) is None
    Dev.roles = ["developer"]  # recorded as "system" too: system vs developer cannot be told apart
    assert "developer" in derive.request_change(Dev(), task, t)
