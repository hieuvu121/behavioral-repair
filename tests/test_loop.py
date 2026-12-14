"""Repair loop with a scripted fake LLM and a fake container (no Docker, no cost)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from conftest import ROOT

from brepair.config import Config
from brepair.dataset import BumpSample, DependencyUpdate
from brepair.env import BuildResult
from brepair.env.docker_env import ExecResult
from brepair.env.maven import parse_log
from brepair.env.surefire import TestReport
from brepair.env.workspace import Workspace
from brepair.llm import Conversation, LLMResponse, ToolCall, ToolCallRejected
from brepair.repair import run_loop
from brepair.store import RunPaths

BROKEN = "class A {\n  int f() { return Old.x(); }\n}\n"


class FakeEnv:
    class cfg:  # noqa: N801
        timeouts_s = {"tool": 10}

    def exec(self, container, cmd, timeout_s, **kw):
        return ExecResult(0, "", 0.0, False)

    def put_file(self, *a, **kw):
        pass


class FakePC:
    """Compiles iff the workspace no longer references Old; records what the build saw."""

    def __init__(self, ws: Workspace):
        self.ws = ws
        self.env = FakeEnv()
        self.container = object()
        self.workdir = "/proj"
        self.compiles = 0

    def sync(self, ws):
        pass

    def compile(self, log_path: Path) -> BuildResult:
        self.compiles += 1
        src = (self.ws.root / "src/main/java/A.java").read_text()
        if "Old." in src:
            log = "[ERROR] /proj/src/main/java/A.java:[2,20] cannot find symbol\n[ERROR] COMPILATION ERROR"
            return BuildResult("compile", False, 1, 1.0, False, None, parse_log(log, 1))
        return BuildResult("compile", True, 0, 1.0, False, None, parse_log("[INFO] BUILD SUCCESS", 0))

    def test(self, log_path: Path, dest: Path) -> BuildResult:
        return BuildResult("test", True, 0, 1.0, False, None, parse_log("[INFO] BUILD SUCCESS", 0), TestReport(total=4))


class FakeLLM:
    """Scripted responses; keeps the real Conversation so message formats are exercised."""

    def __init__(self, script, provider="anthropic"):
        self.script = list(script)
        self.provider = provider
        self.seen = []

    def new_conversation(self, system, user):
        return Conversation(self.provider, system, user)

    def step(self, conv, tools, transcript, tag=""):
        self.seen.append((tag, conv.to_json()))
        name, args = self.script.pop(0)
        if name == "REJECT":  # provider rejects the model's tool call server-side (Groq tool_use_failed)
            raise ToolCallRejected(args)
        calls = [ToolCall(f"call{len(self.seen)}", name, json.dumps(args))] if name else []
        if self.provider == "anthropic":
            content = [{"type": "tool_use", "id": c.id, "name": c.name, "input": json.loads(c.arguments)} for c in calls]
            conv.messages.append({"role": "assistant", "content": content or [{"type": "text", "text": "thinking"}]})
        else:
            msg = {"role": "assistant", "content": ""}
            if calls:
                msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name,
                                                                                     "arguments": c.arguments}}
                                     for c in calls]
            conv.messages.append(msg)
        return LLMResponse(None, calls, "tool_use" if calls else "end_turn", 100, 20, 0, 0.001)


def cfg() -> Config:
    data = yaml.safe_load((ROOT / "config" / "phase2.yaml").read_text())
    data["repair"]["max_iterations"] = 3
    return Config.model_validate(data)


def sample() -> BumpSample:
    return BumpSample(sample_id="abc", project="p", organisation="o", url="u", failure_category="COMPILATION_FAILURE",
                      java_version="11", pre_image="x-pre", breaking_image="x-breaking",
                      dependency=DependencyUpdate(group_id="g", artifact_id="a", previous_version="1",
                                                  new_version="2", update_type="major"))


def setup(tmp_path):
    root = tmp_path / "ws"
    (root / "src/main/java").mkdir(parents=True)
    (root / "src/main/java/A.java").write_text(BROKEN)
    ws = Workspace(root)
    ws.init_baseline()
    sp = RunPaths(tmp_path / "results", "r").sample("abc")
    sp.root.mkdir(parents=True)
    return ws, sp


LOG = "[ERROR] /proj/src/main/java/A.java:[2,20] cannot find symbol\n[ERROR] COMPILATION ERROR\n"


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_loop_reaches_plausible_after_feedback(tmp_path, provider):
    ws, sp = setup(tmp_path)
    pc = FakePC(ws)
    llm = FakeLLM(provider=provider, script=[
        ("read_file", {"path": "src/main/java/A.java"}),
        ("submit_patch", {"edits": [{"path": "src/main/java/A.java", "search": "nope", "replace": "x"}],
                          "rationale": "bad search"}),
        ("submit_patch", {"edits": [{"path": "src/main/java/A.java", "search": "Old.x()", "replace": "New.x()"}],
                          "rationale": "use New"}),
    ])
    res = run_loop(cfg(), sample(), ws, pc, llm, sp, LOG)
    assert res.stop_reason == "all_feedback_passed" and res.iterations == 2
    assert pc.compiles == 1  # failed apply -> no build
    fb1 = (sp.iteration(1) / "feedback.md").read_text()
    assert "found 0 times" in fb1 and "NOT applied" in fb1
    assert "New.x()" in (sp.iteration(2) / "patch.diff").read_text()
    # the feedback of iteration 1 is returned to the model as the submit_patch tool result
    last = llm.seen[-1][1][-1]
    if provider == "anthropic":
        assert last["role"] == "user" and last["content"][-1]["type"] == "tool_result"
        assert "Results of iteration 1" in last["content"][-1]["content"]
    else:
        assert last["role"] == "tool" and "Results of iteration 1" in last["content"]
    assert res.llm_calls == 3


def test_loop_tells_agent_to_submit_at_cap(tmp_path):
    ws, sp = setup(tmp_path)
    pc = FakePC(ws)
    c = cfg()
    c.repair.max_iterations = 1
    c.repair.max_tool_calls_per_iteration = 2
    llm = FakeLLM([
        ("list_dir", {}),
        ("search", {"pattern": "Old"}),
        ("submit_patch", {"edits": [], "rationale": "give up"}),
    ])
    res = run_loop(c, sample(), ws, pc, llm, sp, LOG)
    assert res.stop_reason == "max_iterations"
    # no forced tool_choice (rejected by Claude Opus 5.5): the cap is communicated as text with the tool results
    msg = llm.seen[-1][1][-1]
    assert msg["content"][-1]["type"] == "text" and "tool-call limit" in msg["content"][-1]["text"]
    assert "No edits were submitted" in (sp.iteration(1) / "feedback.md").read_text()


def test_loop_ends_iteration_without_patch_after_hard_cap(tmp_path):
    ws, sp = setup(tmp_path)
    pc = FakePC(ws)
    c = cfg()
    c.repair.max_iterations = 1
    c.repair.max_tool_calls_per_iteration = 1
    llm = FakeLLM([("list_dir", {})] * 4)
    res = run_loop(c, sample(), ws, pc, llm, sp, LOG)
    assert res.llm_calls == 4 and res.stop_reason == "max_iterations"
    edits = json.loads((sp.iteration(1) / "edits.json").read_text())
    assert edits["submitted"] is False


def test_loop_recovers_from_provider_rejected_tool_call(tmp_path):
    ws, sp = setup(tmp_path)
    pc = FakePC(ws)
    llm = FakeLLM(provider="openai", script=[
        ("REJECT", "parameters for tool search did not match schema: missing properties: 'pattern'"),
        ("submit_patch", {"edits": [{"path": "src/main/java/A.java", "search": "Old.x()", "replace": "New.x()"}],
                          "rationale": "use New"}),
    ])
    res = run_loop(cfg(), sample(), ws, pc, llm, sp, LOG)
    assert res.stop_reason == "all_feedback_passed"
    assert res.rejected_tool_calls == 1 and res.llm_calls == 2
    told = llm.seen[1][1][-1]
    assert told["role"] == "user" and "rejected by the API" in told["content"] and "'pattern'" in told["content"]
    assert llm.seen[1][0].endswith(".rej1")


def test_loop_gives_up_after_repeated_rejections(tmp_path):
    from brepair.repair import MAX_REJECTED_IN_A_ROW
    ws, sp = setup(tmp_path)
    llm = FakeLLM(provider="openai", script=[("REJECT", "bad")] * (MAX_REJECTED_IN_A_ROW + 1))
    with pytest.raises(ToolCallRejected):
        run_loop(cfg(), sample(), ws, FakePC(ws), llm, sp, LOG)


def test_api_retries_are_counted(tmp_path, monkeypatch):
    from brepair.llm import BaseLLM
    from brepair.store.budget import BudgetTracker

    class E(Exception):
        def __init__(self, wait=None):
            self.response = type("R", (), {"headers": {"retry-after": wait} if wait else {}})()

    class RateLimitError(E):
        pass

    class InternalServerError(E):
        pass

    class APIConnectionError(E):
        pass

    sdk = type("SDK", (), {"RateLimitError": RateLimitError, "InternalServerError": InternalServerError,
                           "APIConnectionError": APIConnectionError})
    waits = []
    monkeypatch.setattr("brepair.llm.time.sleep", waits.append)
    c = cfg()
    llm = BaseLLM(c.llm, BudgetTracker(tmp_path / "b.json", 1, 10**9))
    errs = [RateLimitError("7"), InternalServerError(), RateLimitError()]

    def fn():
        if errs:
            raise errs.pop(0)
        return "ok"

    t = tmp_path / "t.jsonl"
    assert llm._call(fn, sdk, t, "x") == ("ok", 3, 2)
    assert waits == [7.0, 4.0, 8.0]  # retry-after honoured, else exponential backoff
    assert len(t.read_text().splitlines()) == 3  # every retry logged
    c.llm.max_retries = 1
    errs[:] = [RateLimitError(), RateLimitError()]
    from brepair.llm import ProviderLimitExceeded
    with pytest.raises(ProviderLimitExceeded):  # exhausted per-minute retries -> provider error, run stops
        BaseLLM(c.llm, BudgetTracker(tmp_path / "b2.json", 1, 10**9))._call(fn, sdk, t, "x")
