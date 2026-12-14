"""Final evaluation in a fresh container + outcome classification + invalid-repair detection."""

from __future__ import annotations

import shutil
import time
from enum import StrEnum

from unidiff import PatchSet

from brepair import javatools
from brepair.config import LLM_TAG_KEYS, Config
from brepair.dataset import BumpSample
from brepair.env import BuildResult, ProjectContainer, tests_passed
from brepair.env.coverage import run_coverage
from brepair.env.docker_env import DockerEnv
from brepair.env.m2 import supplement_for
from brepair.env.workspace import Workspace
from brepair.evaluate.invalid import InvalidReport, detect_invalid, is_test_path
from brepair.store import SamplePaths, read_json, write_json


class Outcome(StrEnum):
    COMPILE_FAIL = "compile_fail"
    TEST_FAIL = "test_fail"
    PLAUSIBLE = "plausible"
    INVALID = "invalid"
    ERROR = "error"


class BehaviorLabel(StrEnum):  # set by RQ1 analysis for plausible repairs only
    BEHAVIOR_PRESERVING = "behavior_preserving"
    BEHAVIOR_BREAKING = "behavior_breaking"
    UNCLEAR = "unclear"


def classify(invalid: InvalidReport, comp: BuildResult | None, tests: list[BuildResult]) -> tuple[Outcome, dict]:
    """invalid overrides everything; a test failure needs two failing runs (flakiness rerun, A6)."""
    extra: dict = {"flaky_tests": False}
    if invalid.invalid:
        return Outcome.INVALID, extra
    if comp is None:
        return Outcome.ERROR, extra | {"error": "no_build"}
    if comp.timed_out:
        return Outcome.ERROR, extra | {"error": "timeout:compile"}
    if not comp.ok:
        return Outcome.COMPILE_FAIL, extra
    if not tests:
        return Outcome.ERROR, extra | {"error": "tests_not_run"}
    results = [tests_passed(t) for t in tests]
    if results[0]:
        return Outcome.PLAUSIBLE, extra
    if len(results) > 1 and results[1]:
        # first run failed, rerun passed: not a deterministic failure; keep as plausible but flag for review
        return Outcome.PLAUSIBLE, extra | {"flaky_tests": True}
    return Outcome.TEST_FAIL, extra


def test_change_class(invalid: InvalidReport) -> str | None:
    """Summary of test edits (A29): weakened > unverified > adapted > None (no test file changed)."""
    rules = {v.rule for v in invalid.violations}
    for r, name in (("TEST_WEAKENED", "weakened"), ("TEST_UNVERIFIED", "unverified"), ("TEST_ADAPTED", "adapted")):
        if r in rules:
            return name
    return None


def change_scope(files: list[str]) -> str:
    """main_only / main_and_test / test_only / other_only / none. RQ1 studies repairs that change main code; test-only
    repairs are only checked for weakening (A29)."""
    test = [f for f in files if is_test_path(f)]
    main = [f for f in files if not is_test_path(f) and (f.endswith((".java", ".kt", ".groovy", ".scala"))
                                                         or "src/main/" in f)]
    if main and test:
        return "main_and_test"
    if main:
        return "main_only"
    if test:
        return "test_only"
    return "other_only" if files else "none"


def diff_stats(patch: str) -> dict:
    try:
        ps = PatchSet(patch)
    except Exception:
        return {"files_changed": None, "lines_added": None, "lines_removed": None, "change_scope": None}
    files = [p.path for p in ps]
    return {"files_changed": len(ps), "lines_added": ps.added, "lines_removed": ps.removed,
            "changed_files": files, "change_scope": change_scope(files)}


def evaluate_sample(cfg: Config, env: DockerEnv, s: BumpSample, sp: SamplePaths, *,
                    base_ws: Workspace | None = None, restore_tests: bool | None = None,
                    coverage_only_if_passed: bool = False) -> dict:
    """restore_tests=False (imports, A27): build the repair exactly as published, so the build result can be compared
    with the paper's own outcome. Test edits are judged by the A29 rule either way (TEST_ADAPTED is recorded, not
    invalid; TEST_WEAKENED / TEST_UNVERIFIED are invalid)."""
    repair = read_json(sp.root / "repair.json") or {}
    if restore_tests is None:  # follow what the repair loop did (A10); records without the field predate the change
        restore_tests = repair.get("test_edit_policy", "restore") == "restore"
    patch = sp.repair_patch.read_text() if sp.repair_patch.exists() else ""
    base_ws = base_ws or Workspace(sp.workspace)
    ev_dir = sp.eval
    if ev_dir.exists():
        shutil.rmtree(ev_dir)
    ev_dir.mkdir(parents=True)
    t0 = time.time()

    # fresh tree = baseline + repair.patch, with test files restored to the original (A10)
    ews = base_ws.clone_to(ev_dir / "workspace")
    ews.apply_patch(patch)
    # invalid rules see the tree as the repair left it (before any restore), so test edits are judged (A29)
    invalid = check_invalid(env, patch, s, base_ws, ews)
    write_json(ev_dir / "invalid.json", invalid.to_dict())
    restored = ews.restore_from_baseline([f for f in ews.changed_files() if is_test_path(f)]) if restore_tests else []

    info = env.ensure_image(s.breaking_image)
    comp, tests, cov = None, [], {"status": "not_run (compile failed or disabled)"}
    with ProjectContainer(env, s.breaking_image, info["workdir"], m2_supplement=supplement_for(cfg, s.sample_id)) as pc:
        pc.sync(ews)
        comp = pc.compile(ev_dir / "compile.log")
        if comp.ok:
            t1 = pc.test(ev_dir / "test.log", ev_dir / "surefire")
            tests.append(t1)
            if not tests_passed(t1) and cfg.env.rerun_failed_tests:
                tests.append(pc.test(ev_dir / "test_rerun.log", ev_dir / "surefire_rerun"))
            if cfg.env.coverage and coverage_only_if_passed and not tests_passed(tests[0]):
                cov = {"status": "not_run (tests failed; imports measure coverage of passing repairs only)"}
            elif cfg.env.coverage:  # A25: separate instrumented run; never influences the outcome
                try:
                    cov = run_coverage(pc, patch, ev_dir / "coverage", cfg.cache_root, cfg.env.timeouts_s["test"])
                except Exception as e:
                    cov = {"status": f"error: {type(e).__name__}: {e}"[:300]}
    outcome, extra = classify(invalid, comp, tests)
    build_outcome, _ = classify(InvalidReport(), comp, tests)  # what the build alone says (ignores invalid rules)
    rep = tests[0].report if tests else None
    rec = {
        "sample_id": s.sample_id, "outcome": str(outcome), "build_outcome": str(build_outcome),
        "tests_restored_before_build": restore_tests, **extra,
        # model identity comes from repair.json (what produced the patch), not from the current config
        **{k: repair.get(k) for k in LLM_TAG_KEYS},
        "invalid_rules": invalid.rules, "invalid_warnings": sorted({v.rule for v in invalid.violations
                                                                   if v.severity == "warning"}),
        "test_change": test_change_class(invalid),
        "restored_test_files": restored,
        "coverage_status": cov.get("status"),
        **(cov.get("summary") or {}),
        "compile": comp.to_dict() if comp else None,
        "test_runs": [t.to_dict() for t in tests],
        "tests_total": rep.total if rep else None,
        "tests_failed": (rep.failures + rep.errors) if rep else None,
        "failed_tests": [f"{c.classname}.{c.name}" for c in rep.failed] if rep else [],
        "time_evaluate_s": round(time.time() - t0, 1),
        **diff_stats(patch),
        **{k: repair.get(k) for k in ("iterations", "stop_reason", "loop_all_passed", "llm_calls", "input_tokens",
                                       "output_tokens", "cost_usd", "time_repair_s", "time_verify_s",
                                       "api_retries", "rate_limit_retries", "rejected_tool_calls")},
    }
    write_json(sp.outcome, rec)
    return rec


def check_invalid(env: DockerEnv, patch: str, s: BumpSample, base_ws: Workspace, ews: Workspace) -> InvalidReport:
    return detect_invalid(patch, s.dependency, base_ws.baseline_text, lambda rel: _read(ews, rel),
                          test_facts=lambda files: javatools.test_facts(env, files))


def _read(ws: Workspace, rel: str) -> str | None:
    p = ws.root / rel
    return p.read_text(errors="replace") if p.is_file() else None


def reclassify(env: DockerEnv, s: BumpSample, sp: SamplePaths, base_ws: Workspace) -> dict | None:
    """Re-run only the invalid-repair rules on an evaluated repair (no rebuild) and update its outcome from the stored
    build result. Used when a rule changes (A29). The previous classification is kept in the record."""
    rec = read_json(sp.outcome)
    if not rec or not sp.repair_patch.exists():
        return None
    patch = sp.repair_patch.read_text()
    tmp = sp.root / "reclassify_ws"
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        ews = base_ws.clone_to(tmp)
        ews.apply_patch(patch)
        invalid = check_invalid(env, patch, s, base_ws, ews)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    write_json(sp.eval / "invalid.json", invalid.to_dict())
    build = rec.get("build_outcome")
    if build is None and rec.get("outcome") != Outcome.INVALID:
        build = rec.get("outcome")  # not invalid before, so the outcome was the build result
    prev = {"outcome": rec.get("outcome"), "invalid_rules": rec.get("invalid_rules"),
            "invalid_warnings": rec.get("invalid_warnings")}
    rec["previous_classification"] = rec.get("previous_classification") or prev
    rec["invalid_rules"] = invalid.rules
    rec["invalid_warnings"] = sorted({v.rule for v in invalid.violations if v.severity == "warning"})
    rec["test_change"] = test_change_class(invalid)
    rec.update({k: v for k, v in diff_stats(patch).items() if k == "change_scope"})
    rec["build_outcome"] = build
    if invalid.invalid:
        rec["outcome"] = str(Outcome.INVALID)
    elif build is not None:
        rec["outcome"] = build
    else:
        rec["outcome"] = str(Outcome.ERROR)
        rec["error"] = "reclassify: build result unknown (was invalid before build_outcome was recorded); re-evaluate"
    write_json(sp.outcome, rec)
    return rec
