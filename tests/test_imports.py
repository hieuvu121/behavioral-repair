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

    cases = {  # patch_id: (records, our outcome, our build outcome)
        "aaa": ([rec("m1", "BUILD_SUCCESS"), rec("m2", "BUILD_SUCCESS")], "plausible", "plausible"),
        "bbb": ([rec("m3", "BUILD_SUCCESS")], "invalid", "plausible"),  # e.g. test edits
        "ccc": ([rec("m4", "BUILD_SUCCESS")], "test_fail", "test_fail"),  # disagrees with the paper
        "ddd": ([rec("m5", "TEST_FAILURE")], "test_fail", "test_fail"),
    }
    for pid, (records, out, build) in cases.items():
        ip = ImportPaths(sp.root / "imports" / pid)
        write_json(ip.root / "repair.json", {"records": records})
        write_json(ip.outcome, {"outcome": out, "build_outcome": build, "invalid_rules": []})
        save_status(ip, "analyzed", "done", None, "h")
    rows = rebuild_imports(rp)
    assert len(rows) == 5
    assert [r["model"] for r in rows if r["differs_from_paper"]] == ["m4"]
    cand = [json.loads(x) for x in (rp.root / "rq1_candidates.jsonl").read_text().splitlines()]
    assert sorted(r["model"] for r in cand) == ["m1", "m2"]
    rq2 = [json.loads(x) for x in (rp.root / "rq2_test_failures.jsonl").read_text().splitlines()]
    assert sorted(r["model"] for r in rq2) == ["m4", "m5"]
    inv = [json.loads(x) for x in (rp.root / "passing_but_invalid.jsonl").read_text().splitlines()]
    assert [r["model"] for r in inv] == ["m3"]
    assert all(r["env_check"] == "environment_unverified" for r in rows)
