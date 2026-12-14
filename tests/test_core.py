from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from conftest import ROOT

from brepair.config import Config, load_config
from brepair.dataset import candidate_order, filter_samples, load_bump
from brepair.env import BuildResult
from brepair.env.maven import parse_compile_errors, parse_log
from brepair.env.surefire import TestCaseResult, TestReport, parse_reports
from brepair.env.workspace import Edit, Workspace
from brepair.evaluate import Outcome, classify
from brepair.evaluate.invalid import InvalidReport, Violation
from brepair.repair.feedback import (
    CompileFeedback,
    IterationContext,
    TestFeedback,
    build_sources,
    render_feedback,
)
from brepair.store import RunPaths, save_status, stage_done
from brepair.store.budget import BudgetExceeded, BudgetTracker

BREAKING_LOG = """[INFO] --- compiler:3.10.1:compile (default-compile) @ p ---
[ERROR] COMPILATION ERROR :
[ERROR] /proj/src/main/java/a/B.java:[12,16] cannot find symbol
  symbol:   class Foo
  location: package org.example
[ERROR] /proj/src/main/java/a/B.java:[12,16] cannot find symbol
  symbol:   class Foo
  location: package org.example
[ERROR] /proj/src/main/java/a/C.java:[3,1] class file has wrong version 61.0, should be 55.0
[INFO] BUILD FAILURE
"""

TEST_LOG = """[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s - in a.BTest
[INFO] Tests run: 2, Failures: 1, Errors: 0, Skipped: 1, Time elapsed: 0.1 s - in a.CTest
[ERROR] Tests run: 5, Failures: 1, Errors: 0, Skipped: 1
[INFO] BUILD FAILURE
[ERROR] There are test failures.
"""


def test_configs_load():
    for name in ["pilot.yaml", "phase2.yaml"]:
        cfg = load_config(ROOT / "config" / name)
        assert cfg.selection.pre_passes_required == 2
        assert cfg.budget.max_usd <= 10
        assert cfg.llm.model in cfg.llm.pricing


def test_config_requires_pricing():
    data = yaml.safe_load((ROOT / "config" / "pilot.yaml").read_text())
    data["llm"]["model"] = "unknown-model"
    with pytest.raises(ValueError):
        Config.model_validate(data)


def test_result_hash_ignores_run_id():
    data = yaml.safe_load((ROOT / "config" / "pilot.yaml").read_text())
    a = Config.model_validate(data)
    data["run_id"] = "other"
    b = Config.model_validate(data)
    data["repair"]["feedback"] = ["compile", "test", "snapshot"]
    c = Config.model_validate(data)
    assert a.result_hash() == b.result_hash() != c.result_hash()


@pytest.mark.skipif(not (ROOT / "external/bump/data/benchmark").exists(), reason="BUMP not cloned")
def test_bump_loader_and_deterministic_order():
    samples = load_bump(ROOT / "external/bump")
    assert len(samples) == 571
    cf = filter_samples(samples, ["COMPILATION_FAILURE"], None, [])
    assert len(cf) == 235
    o1 = [s.sample_id for s in candidate_order(cf, 42, True)]
    o2 = [s.sample_id for s in candidate_order(cf, 42, True)]
    o3 = [s.sample_id for s in candidate_order(cf, 7, True)]
    assert o1 == o2 and o1 != o3
    n_fix = sum(1 for s in cf if s.dev_fix_path)
    assert n_fix == 10
    assert all(s.dev_fix_path for s in candidate_order(cf, 42, True)[:n_fix])


def test_parse_compile_errors_dedup_and_details():
    errs = parse_compile_errors(BREAKING_LOG)
    assert len(errs) == 2
    assert errs[0].details == ["symbol:   class Foo", "location: package org.example"]
    info = parse_log(BREAKING_LOG, 1)
    assert info.compile_failed and not info.build_success
    assert info.jdk_mismatch and "wrong version" in info.jdk_mismatch


def test_parse_log_test_totals():
    info = parse_log(TEST_LOG, 1)
    assert info.tests_run == 5 and info.test_failures == 1 and info.tests_skipped == 1
    assert info.test_failure_reported and not info.compile_failed


def test_offline_detection():
    log = "[ERROR] Failed to execute goal: Cannot access central in offline mode and the artifact x has not been downloaded from it before."
    assert parse_log(log, 1).offline_problem


def test_surefire_parse(tmp_path: Path):
    (tmp_path / "TEST-a.BTest.xml").write_text(
        '<?xml version="1.0"?><testsuite name="a.BTest" tests="3" failures="1" errors="1" skipped="0">'
        '<testcase classname="a.BTest" name="ok" time="0.1"/>'
        '<testcase classname="a.BTest" name="bad" time="0.1"><failure type="AssertionError" message="exp 1">trace</failure></testcase>'
        '<testcase classname="a.BTest" name="err" time="0.1"><error type="NPE" message="boom">at a.B.f(B.java:3)</error></testcase>'
        '</testsuite>')
    rep = parse_reports(tmp_path)
    assert (rep.total, rep.failures, rep.errors) == (3, 1, 1)
    assert {c.name for c in rep.failed} == {"bad", "err"}


def _ws(tmp_path: Path) -> Workspace:
    (tmp_path / "src/main/java").mkdir(parents=True)
    (tmp_path / "src/main/java/A.java").write_text("class A {\n  int f() { return 1; }\n}\n")
    ws = Workspace(tmp_path)
    ws.init_baseline()
    return ws


def test_workspace_edits_atomic_and_diff(tmp_path: Path):
    ws = _ws(tmp_path)
    bad = ws.apply_edits([Edit("src/main/java/A.java", "return 1;", "return 2;"),
                          Edit("src/main/java/A.java", "does not exist", "x")])
    assert not bad.ok
    assert "return 1;" in (tmp_path / "src/main/java/A.java").read_text()  # nothing applied
    good = ws.apply_edits([Edit("src/main/java/A.java", "return 1;", "return 2;"),
                           Edit("src/main/java/New.java", "", "class New {}\n")])
    assert good.ok
    d = ws.diff()
    assert "+  int f() { return 2; }" in d and "New.java" in d
    assert set(ws.changed_files()) == {"src/main/java/A.java", "src/main/java/New.java"}
    with pytest.raises(ValueError):
        ws.resolve("../outside.txt")
    clone = ws.clone_to(tmp_path.parent / (tmp_path.name + "_clone"))
    clone.apply_patch(d)
    assert clone.diff() == d



def test_workspace_relative_root(tmp_path: Path, monkeypatch):
    """Regression: results_dir is relative in the configs; apply_edits crashed on relative_to()."""
    _ws(tmp_path)
    monkeypatch.chdir(tmp_path.parent)
    ws = Workspace(Path(tmp_path.name))
    res = ws.apply_edits([Edit("src/main/java/A.java", "return 1;", "return 2;")])
    assert res.ok and res.files == ["src/main/java/A.java"]
    assert ws.changed_files() == ["src/main/java/A.java"]

def _build(ok: bool, step="compile", report=None, timed_out=False) -> BuildResult:
    info = parse_log("[INFO] BUILD SUCCESS" if ok else "[ERROR] COMPILATION ERROR", 0 if ok else 1)
    return BuildResult(step, ok, 0 if ok else 1, 1.0, timed_out, None, info, report)


def test_classify():
    clean = InvalidReport()
    passing = _build(True, "test", TestReport(total=3))
    failing = _build(False, "test", TestReport(total=3, failures=1, cases=[TestCaseResult("a", "b", "failure")]))
    assert classify(clean, _build(False), [])[0] == Outcome.COMPILE_FAIL
    assert classify(clean, _build(True), [passing])[0] == Outcome.PLAUSIBLE
    assert classify(clean, _build(True), [failing, failing])[0] == Outcome.TEST_FAIL
    out, extra = classify(clean, _build(True), [failing, passing])
    assert out == Outcome.PLAUSIBLE and extra["flaky_tests"]
    cheat = InvalidReport([Violation("TEST_WEAKENED", "x", "y")])
    assert classify(cheat, _build(True), [passing])[0] == Outcome.INVALID
    assert classify(clean, _build(False, timed_out=True), [])[0] == Outcome.ERROR


def test_feedback_rendering_is_deterministic(tmp_path: Path):
    ws = _ws(tmp_path)
    log = "[ERROR] /proj/src/main/java/A.java:[2,14] incompatible types\n[ERROR] COMPILATION ERROR"
    comp = BuildResult("compile", False, 1, 1.0, False, None, parse_log(log, 1))
    ictx = IterationContext(1, ws, "/proj", comp, None)
    items = [s.collect(ictx) for s in build_sources(["compile", "test", "snapshot"])]
    assert [i.passed for i in items] == [False, False, True]
    assert ">    2 |   int f() { return 1; }" in items[0].text
    t1 = render_feedback(1, [], items, [])
    t2 = render_feedback(1, [], [s.collect(ictx) for s in build_sources(["compile", "test", "snapshot"])], [])
    assert t1 == t2 and "Please fix" in t1
    assert isinstance(build_sources(["compile"])[0], CompileFeedback)
    assert isinstance(build_sources(["test"])[0], TestFeedback)
    with pytest.raises(ValueError):
        build_sources(["nope"])


def test_budget_cap(tmp_path: Path):
    b = BudgetTracker(tmp_path / "budget.json", max_usd=1.0, max_tokens=1000)
    b.check(0.5, 100)
    b.add(0.9, 100, 50)
    with pytest.raises(BudgetExceeded):
        b.check(0.2, 10)
    again = BudgetTracker(tmp_path / "budget.json", max_usd=1.0, max_tokens=1000)
    assert again.usd == pytest.approx(0.9) and json.loads((tmp_path / "budget.json").read_text())["calls"] == 1


def test_resume_status(tmp_path: Path):
    rp = RunPaths(tmp_path, "r")
    sp = rp.sample("abc")
    assert not stage_done(sp, "repaired", "h1")
    save_status(sp, "repaired", "done", None, "h1")
    assert stage_done(sp, "repaired", "h1")
    assert stage_done(sp, "verified", "h1")
    assert not stage_done(sp, "evaluated", "h1")
    assert not stage_done(sp, "repaired", "h2")  # config changed -> not reused
    save_status(sp, "repaired", "error", "boom", "h1")
    assert not stage_done(sp, "repaired", "h1")


def test_anthropic_cost_and_tool_conversion(tmp_path: Path):
    from brepair.llm import BaseLLM, to_anthropic_tools
    from brepair.repair.tools import TOOL_SCHEMAS
    cfg = load_config(ROOT / "config" / "phase2.yaml")
    cfg.llm.provider, cfg.llm.model = "anthropic", "claude-opus-5-5"  # test the Claude cost path regardless of the configured model
    llm = BaseLLM(cfg.llm, BudgetTracker(tmp_path / "b.json", 1, 10**9))
    p = cfg.llm.pricing[cfg.llm.model]
    c = llm.cost(1_000_000, 1_000_000, cache_read=1_000_000, cache_write=1_000_000)
    assert c == pytest.approx(p.input_per_1m + p.output_per_1m + p.cached_input_per_1m + p.cache_write_per_1m)
    tools = to_anthropic_tools(TOOL_SCHEMAS)
    assert [t["name"] for t in tools] == [t["function"]["name"] for t in TOOL_SCHEMAS]
    assert all(t["input_schema"]["type"] == "object" for t in tools)


def test_run_refuses_other_model(tmp_path: Path):
    """A run directory is bound to one provider/model so results are never mixed (A12)."""
    from brepair.store.runmeta import RunModelMismatch, write_run_meta
    cfg = load_config(ROOT / "config" / "phase2.yaml")
    rp = RunPaths(tmp_path, cfg.run_id)
    rp.root.mkdir(parents=True)
    write_run_meta(cfg, rp, "select")
    write_run_meta(cfg, rp, "repair")  # same model: fine
    assert json.loads(rp.run_json.read_text())["llm"]["llm_model"] == cfg.llm.model
    other = cfg.model_copy(deep=True)
    other.llm.model = "claude-opus-5-5"
    with pytest.raises(RunModelMismatch):
        write_run_meta(other, rp, "repair")
    effort = cfg.model_copy(deep=True)
    effort.llm.reasoning_effort = "high"  # not part of identity; covered by the config result hash instead
    write_run_meta(effort, rp, "repair")
