from __future__ import annotations

import json
from pathlib import Path

from conftest import ROOT

from brepair.config import load_config
from brepair.dataset.selection import dev_fix_ok
from brepair.env.workspace import Workspace
from brepair.imports import ImportPaths, normalize, rebuild_imports, to_patch
from brepair.imports.byam import iter_records, load_record
from brepair.store import RunPaths, save_status, write_json
from brepair.store.runmeta import write_run_meta

ORIG = "package a;\n\nclass A {\n    void f() { old(); }\n}\n"
NEW = "package a;\n\nclass A {\n    void f() { neu(); }\n}"  # Byam responses drop the final newline


def _byam_tree(root: Path, sid: str = "s" * 40, outcome: str = "BUILD_SUCCESS", fenced: bool = False) -> Path:
    res = root / "results" / "results_baseline" / "gpt-4o-mini"
    d = res / sid / "patches" / "patch1"
    (d / "files").mkdir(parents=True)
    (d / "files" / "prefix_Files.txt").write_text("/proj/mod/src/main/java/a/A.java\n")
    (d / "responses").mkdir()
    (d / "original").mkdir()
    (d / "original" / "A.java").write_text(ORIG)
    if fenced:
        (d / "responses" / "A.java_model_response.txt").write_text(f"```java\n{NEW}\n```\n")
    else:
        (d / "responses" / "A.java_model_response.txt").write_text("```java\nignored\n```")
        (d / "responses" / "A.java_response.txt").write_text(NEW)
    write_json(res / "result_repair_gpt-4o-mini.json", {
        sid: {"originalFailureCategory": "COMPILATION_FAILURE",
              "attempts": [{"index": 1, "failureCategory": outcome, "successful": outcome == "BUILD_SUCCESS"}]},
        "t" * 40: {"attempts": [{"index": 1, "failureCategory": "COMPILATION_FAILURE"}]}})
    return d


def test_byam_record_paths_and_responses(tmp_path):
    _byam_tree(tmp_path)
    recs = list(iter_records(tmp_path, ["BUILD_SUCCESS", "TEST_FAILURE"]))
    assert len(recs) == 1  # the COMPILATION_FAILURE record is not imported
    r = recs[0]
    assert (r.model, r.prompt, r.paper_outcome) == ("gpt-4o-mini", "baseline", "BUILD_SUCCESS")
    assert r.files == {"mod/src/main/java/a/A.java": NEW}  # leading project dir stripped
    assert r.originals == {"mod/src/main/java/a/A.java": ORIG}
    assert not r.problems


def test_byam_fenced_response_fallback(tmp_path):
    d = _byam_tree(tmp_path, fenced=True)
    r = load_record(d, "s" * 40, "m", "p", "TEST_FAILURE")
    assert r.files["mod/src/main/java/a/A.java"] == NEW


def test_normalize_keeps_original_conventions():
    assert normalize("a\nb", "x\n") == "a\nb\n"
    assert normalize("a\nb", "x\r\ny\r\n") == "a\r\nb\r\n"
    assert normalize("a\nb", None) == "a\nb"


def test_to_patch_diffs_and_resets(tmp_path):
    d = _byam_tree(tmp_path / "byam")
    proj = tmp_path / "ws"
    (proj / "mod/src/main/java/a").mkdir(parents=True)
    (proj / "mod/src/main/java/a/A.java").write_text(ORIG)
    ws = Workspace(proj)
    ws.init_baseline()
    r = load_record(d, "s" * 40, "m", "p", "BUILD_SUCCESS")
    patch, checks = to_patch(ws, r)
    assert "-    void f() { old(); }" in patch and "+    void f() { neu(); }" in patch
    assert "No newline" not in patch  # final newline restored
    assert checks == {"missing_targets": [], "paper_original_matches_breaking": True}
    assert ws.changed_files() == []  # workspace reset for the next record
    (proj / "mod/src/main/java/a/A.java").write_text("different base\n")
    ws.init_baseline()
    _, checks = to_patch(ws, r)
    assert checks["paper_original_matches_breaking"] is False


def test_dev_fix_filter():
    ok = {"applied": True, "build_ok": True, "tests_passed": True, "tests_executed": 340}
    assert dev_fix_ok(ok)
    assert not dev_fix_ok(ok | {"tests_passed": False})
    assert not dev_fix_ok(ok | {"build_ok": False})
    assert not dev_fix_ok(ok | {"tests_executed": 0})
    assert not dev_fix_ok({"applied": False})


def test_import_config_without_llm(tmp_path):
    cfg = load_config(ROOT / "config" / "rq1-byam-logback.yaml")
    assert cfg.llm is None and cfg.imports.source == "byam"
    assert cfg.result_hash()
    cfg.results_root = tmp_path
    rp = RunPaths(tmp_path, cfg.run_id)
    rp.root.mkdir(parents=True)
    write_run_meta(cfg, rp, "test")
    meta = json.loads(rp.run_json.read_text())
    assert meta["llm"]["llm_model"] is None and meta["imports"]["source"] == "byam"


def test_imports_table_flags_disagreement(tmp_path):
    rp = RunPaths(tmp_path, "imp")
    sid = "s" * 40
    write_json(rp.selection, {"accepted": [sid]})
    sp = rp.sample(sid)
    write_json(sp.sample, {"project": "p", "dependency": {"group_id": "g", "artifact_id": "a",
                                                          "previous_version": "1", "new_version": "2"}})
    write_json(sp.verify / "verify.json", {"env_check": "environment_unverified"})

    def rec(model, paper):
        return {"source": "byam", "paper": "Byam", "model": model, "prompt": "baseline", "paper_outcome": paper}

    cases = {  # patch_id: (records, our outcome, our build outcome, change scope, flaky)
        "aaa": ([rec("m1", "BUILD_SUCCESS"), rec("m2", "BUILD_SUCCESS")], "plausible", "plausible", "main_only", False),
        "bbb": ([rec("m3", "BUILD_SUCCESS")], "invalid", "plausible", "main_and_test", False),  # weakened test
        "ccc": ([rec("m4", "BUILD_SUCCESS")], "test_fail", "test_fail", "main_only", False),  # disagrees
        "ddd": ([rec("m5", "TEST_FAILURE")], "test_fail", "test_fail", "main_only", False),
        "eee": ([rec("m6", "BUILD_SUCCESS")], "plausible", "plausible", "test_only", False),  # adapted test only
        "fff": ([rec("m7", "BUILD_SUCCESS")], "plausible", "plausible", "main_only", True),  # A15: flaky apart
    }
    for pid, (records, out, build, scope, flaky) in cases.items():
        ip = ImportPaths(sp.root / "imports" / pid)
        write_json(ip.root / "repair.json", {"records": records})
        write_json(ip.outcome, {"outcome": out, "build_outcome": build, "invalid_rules": [], "change_scope": scope,
                                "flaky_tests": flaky})
        save_status(ip, "analyzed", "done", None, "h")
    rows = rebuild_imports(rp)
    assert len(rows) == 7
    read = lambda name: [json.loads(x) for x in (rp.root / f"{name}.jsonl").read_text().splitlines()]  # noqa: E731
    assert [r["model"] for r in read("test_only_passing")] == ["m6"]
    assert [r["model"] for r in read("rq1_flaky")] == ["m7"]
    assert [r["model"] for r in rows if r["differs_from_paper"]] == ["m4"]
    cand = [json.loads(x) for x in (rp.root / "rq1_candidates.jsonl").read_text().splitlines()]
    assert sorted(r["model"] for r in cand) == ["m1", "m2"]
    rq2 = [json.loads(x) for x in (rp.root / "rq2_test_failures.jsonl").read_text().splitlines()]
    assert sorted(r["model"] for r in rq2) == ["m4", "m5"]
    inv = [json.loads(x) for x in (rp.root / "passing_but_invalid.jsonl").read_text().splitlines()]
    assert [r["model"] for r in inv] == ["m3"]
    assert all(r["env_check"] == "environment_unverified" for r in rows)


def test_change_scope():
    from brepair.evaluate import change_scope
    assert change_scope(["src/main/java/A.java"]) == "main_only"
    assert change_scope(["src/main/java/A.java", "src/test/java/ATest.java"]) == "main_and_test"
    assert change_scope(["src/test/java/ATest.java"]) == "test_only"
    assert change_scope(["pom.xml"]) == "other_only"


def test_dev_fix_method_comparison():
    from brepair.analysis import compare_methods_with_dev_fix

    def facts(path, methods):
        return [{"path": path, "imports_added": [], "methods": methods}]

    def m(key, before_calls, after_calls, status="modified"):
        return {"key": key, "status": status, "before": {"calls": before_calls}, "after": {"calls": after_calls}}
    dev = facts("A.java", [m("A#run()", ["g.build", "x.go"], ["g.build", "req.get", "x.go"])])
    same = facts("A.java", [m("A#run()", ["g.build", "x.go"], ["g.build", "r.get", "x.go"])])
    r = compare_methods_with_dev_fix(same, dev)
    assert r["matches_dev_fix"] and r["same_api_replacement"] and r["flags"] == []
    other = facts("A.java", [m("A#run()", ["g.build", "x.go"], ["g.make", "x.go"]),
                             m("A#helper()", [], ["y.z"], status="added")])
    r = compare_methods_with_dev_fix(other, dev)
    assert not r["matches_dev_fix"]
    assert set(r["flags"]) == {"extra_methods", "different_api_replacement"}
    assert r["extra_in_repair"] == ["A.java::A#helper()"]
    r = compare_methods_with_dev_fix([], dev)
    assert r["flags"] == ["missing_methods"] and r["missing_in_repair"] == ["A.java::A#run()"]


def test_test_edit_policy_follows_prompt_version():
    from brepair.repair import test_edit_policy
    assert test_edit_policy("v1") == "restore" and test_edit_policy("v2") == "keep"


def test_render_view_md_with_api_replacement():
    from brepair.analysis import render_view_md
    view = {"project": "p", "sample_id": "abcdef123456",
            "dependency": {"group_id": "g", "artifact_id": "a", "previous_version": "1",
                           "new_version": "2", "update_type": "MAJOR"},
            "outcome": "plausible", "iterations": 0, "tests_total": 3, "flaky_tests": [],
            "invalid_rules": [], "error_methods": [], "rationales": [], "prelabels": [],
            "dev_fix": {"file_overlap": 1.0, "added_lines_jaccard": 0.5, "removed_lines_jaccard": 1.0,
                        "identical": False,
                        "methods": {"matches_dev_fix": False, "flags": ["different_api_replacement"],
                                    "same_methods": ["A#m()"], "missing_in_repair": [],
                                    "extra_in_repair": [],
                                    "api_replacement": {"A#m()": {
                                        "repair": {"added": ["x", "y"], "removed": []},
                                        "dev_fix": {"added": ["x"], "removed": []}, "same": False}}}}}
    md = render_view_md(view, "diff", "dev diff")
    assert "API change in `A#m()`" in md and "## Heuristic pre-labels" in md


def test_dev_fix_import_only_match():
    from brepair.analysis import compare_methods_with_dev_fix
    dev = [{"path": "A.java", "imports_added": ["x.cj.T"], "methods": []}]
    assert compare_methods_with_dev_fix([{"path": "A.java", "imports_added": ["x.cj.T"], "methods": []}], dev)[
        "matches_dev_fix"]
    r = compare_methods_with_dev_fix([{"path": "A.java", "imports_added": ["java.sql.T"], "methods": []}], dev)
    assert not r["matches_dev_fix"] and r["flags"] == ["different_imports"]
