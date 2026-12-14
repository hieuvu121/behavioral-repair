"""Import path (A27): evaluate repairs published by other papers in our environment. No LLM calls.

Per accepted sample: one baseline workspace exported from the breaking image; every published repair is written
onto it and diffed (-> plain patch); identical patches are evaluated once (dedupe) and linked to all their records.
Each unique patch gets the normal evaluate (outcome class, invalid-repair checks, coverage) and analyze steps,
built exactly as published (tests are not restored, test edits are still flagged invalid). Our build result is
compared with the paper's own outcome and every disagreement is flagged.
"""

from __future__ import annotations

import csv
import hashlib
import json
import shutil
import traceback
from pathlib import Path

from loguru import logger

from brepair.config import NO_LLM_TAG, Config
from brepair.dataset import BumpSample
from brepair.env import ProjectContainer
from brepair.env.docker_env import DockerEnv
from brepair.env.m2 import supplement_for
from brepair.env.workspace import Workspace
from brepair.imports import byam
from brepair.store import (
    RunPaths,
    SamplePaths,
    dev_fix_summary,
    load_status,
    read_json,
    read_jsonl,
    save_status,
    write_json,
    write_text_atomic,
)

# paper outcome -> the build outcome we expect when our environment agrees with the paper
EXPECTED_BUILD = {"BUILD_SUCCESS": "plausible", "TEST_FAILURE": "test_fail"}

IMPORT_FIELDS = [
    "run_id", "sample_id", "project", "dependency", "from_version", "to_version", "env_check",
    "source", "paper", "model", "prompt", "paper_outcome",
    "patch_id", "n_records_same_patch", "state", "reason",
    "outcome", "build_outcome", "expected_build_outcome", "differs_from_paper", "invalid_rules", "invalid_warnings",
    "test_change", "change_scope", "dev_fix_matches", "dev_fix_flags",
    "flaky_tests", "tests_total", "tests_failed", "failed_tests",
    "coverage_status", "changed_code_lines", "changed_lines_covered", "changed_methods", "changed_methods_covered",
    "files_changed", "lines_added", "lines_removed", "changed_files",
    "paper_original_matches_breaking", "problems", "time_evaluate_s", "patch_path",
]


class ImportPaths(SamplePaths):
    """Per unique imported patch: <run>/<sample>/imports/<patch_id>/ (same file names as an agent repair)."""


def normalize(new: str, old: str | None) -> str:
    """Match the original file's line endings and final newline (Byam's responses drop the last newline)."""
    text = new.replace("\r\n", "\n")
    if old is not None and old.endswith("\n") and not text.endswith("\n"):
        text += "\n"
    if old is not None and "\r\n" in old:
        text = text.replace("\n", "\r\n")
    return text


def _same(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    norm = lambda x: "\n".join(line.rstrip() for line in x.replace("\r\n", "\n").strip().splitlines())  # noqa: E731
    return norm(a) == norm(b)


def to_patch(ws: Workspace, rep: byam.ExternalRepair) -> tuple[str, dict]:
    """Write the repair's files onto the clean baseline, diff, reset. Returns (patch, checks)."""
    checks: dict = {"missing_targets": [], "paper_original_matches_breaking": None}
    matches = []
    try:
        for rel, text in rep.files.items():
            base = ws.baseline_text(rel)
            if base is None:
                checks["missing_targets"].append(rel)
            if rel in rep.originals:
                matches.append(_same(rep.originals[rel], base))
            p = ws.resolve(rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(normalize(text, base))
        patch = ws.diff()
    finally:
        ws.reset()
    if matches:
        checks["paper_original_matches_breaking"] = all(matches)
    return patch, checks


def baseline(cfg: Config, env: DockerEnv, s: BumpSample, sp: SamplePaths) -> tuple[Workspace, str]:
    info = env.ensure_image(s.breaking_image)
    ws = Workspace(sp.workspace)
    if not ws.has_baseline:
        with ProjectContainer(env, s.breaking_image, info["workdir"],
                              m2_supplement=supplement_for(cfg, s.sample_id)) as pc:
            ws = pc.export_project(sp.workspace)
            ws.init_baseline()
    return ws, info["workdir"]


def records_for(cfg: Config, sid: str) -> list[byam.ExternalRepair]:
    ic = cfg.imports
    return list(byam.iter_records(_abs(ic.path), ic.outcomes, ic.prompts, ic.models, {sid}))


def _abs(p: Path) -> Path:
    from brepair.store.runmeta import ROOT
    return p if p.is_absolute() else ROOT / p


def import_sample(cfg: Config, env: DockerEnv, s: BumpSample, sp: SamplePaths, config_hash: str,
                  force: bool = False) -> list[dict]:
    from brepair.analysis import analyze_sample
    from brepair.evaluate import evaluate_sample

    recs = records_for(cfg, s.sample_id)
    if not recs:
        logger.info(f"[{s.sample_id[:10]}] no published repairs with outcome in {cfg.imports.outcomes}")
        write_json(sp.root / "imports.json", {"records": 0, "patches": []})
        return []
    env.protected.add(s.breaking_image)
    try:
        ws, workdir = baseline(cfg, env, s, sp)
        groups: dict[str, dict] = {}
        for r in recs:
            patch, checks = to_patch(ws, r)
            sha = hashlib.sha256(patch.encode()).hexdigest()
            gid = sha[:12] if cfg.imports.dedupe else f"{sha[:12]}_{r.key}"
            g = groups.setdefault(gid, {"patch": patch, "sha": sha, "records": []})
            g["records"].append(r.meta() | checks)
        logger.info(f"[{s.sample_id[:10]}] {len(recs)} published repair(s) -> {len(groups)} unique patch(es)")
        write_json(sp.root / "imports.json", {"records": len(recs), "patches": [
            {"patch_id": gid, "sha256": g["sha"], "records": [x["prompt"] + "/" + x["model"] for x in g["records"]]}
            for gid, g in groups.items()]})
        done = []
        for n, (gid, g) in enumerate(groups.items(), 1):
            ip = ImportPaths(sp.root / "imports" / gid)
            st = load_status(ip)
            if not force and st.state == "done" and st.stage == "analyzed" and st.config_hash == config_hash:
                logger.info(f"  [{n}/{len(groups)}] {gid} cached")
                continue
            write_text_atomic(ip.repair_patch, g["patch"])
            first = g["records"][0]
            write_json(ip.root / "repair.json", {
                **NO_LLM_TAG, "imported": True, "source": first["source"], "paper": first["paper"],
                "records": g["records"], "patch_sha256": g["sha"], "workdir": workdir,
                "source_note": f"imported from {first['paper']}: {len(g['records'])} record(s) "
                               f"({', '.join(x['prompt'] + '/' + x['model'] for x in g['records'][:6])})",
            })
            if not g["patch"].strip():
                save_status(ip, None, "error", "empty patch (response identical to the breaking version)", config_hash)
                write_json(ip.outcome, {"sample_id": s.sample_id, "outcome": "error", "error": "empty_patch"})
                continue
            try:
                rec = evaluate_sample(cfg, env, s, ip, base_ws=ws, restore_tests=False,
                                      coverage_only_if_passed=cfg.imports.coverage_only_if_passed)
                save_status(ip, "evaluated", "done", None, config_hash)
                analyze_sample(env, s, ip, after_ws=Workspace(ip.eval / "workspace"), verify_dir=sp.verify)
                save_status(ip, "analyzed", "done", None, config_hash)
                logger.info(f"  [{n}/{len(groups)}] {gid}: outcome={rec['outcome']} build={rec['build_outcome']} "
                            f"invalid={rec['invalid_rules']} tests={rec['tests_total']} failed={rec['tests_failed']} "
                            f"paper={sorted({x['paper_outcome'] for x in g['records']})} ({rec['time_evaluate_s']} s)")
                done.append(rec)
            except Exception as e:
                logger.exception(f"  [{n}/{len(groups)}] {gid} failed")
                save_status(ip, None, "error", f"{type(e).__name__}: {e}"[:500], config_hash)
                (ip.root / "error_traceback.txt").write_text(traceback.format_exc())
            finally:
                if not cfg.imports.keep_workspaces and (ip.eval / "workspace").exists():
                    shutil.rmtree(ip.eval / "workspace")
        return done
    finally:
        env.protected.discard(s.breaking_image)
        if not cfg.env.keep_images:
            env.remove_image(s.breaking_image)


def rebuild_imports(rp: RunPaths) -> list[dict]:
    """One row per published record (duplicates point at the same evaluated patch)."""
    sel = read_json(rp.selection, {}) or {}
    rows = []
    for sid in sel.get("accepted", []):
        sp = rp.sample(sid)
        sample = read_json(sp.sample) or {}
        dep = sample.get("dependency", {})
        env_check = (read_json(sp.verify / "verify.json", {}) or {}).get("env_check")
        for d in sorted((sp.root / "imports").glob("*")) if (sp.root / "imports").exists() else []:
            ip = ImportPaths(d)
            rep = read_json(ip.root / "repair.json") or {}
            out = read_json(ip.outcome) or {}
            st = load_status(ip)
            for r in rep.get("records", []):
                exp = EXPECTED_BUILD.get(r["paper_outcome"])
                b = out.get("build_outcome")
                rows.append({
                    "run_id": rp.root.name, "sample_id": sid, "project": sample.get("project"),
                    "dependency": f"{dep.get('group_id')}:{dep.get('artifact_id')}",
                    "from_version": dep.get("previous_version"), "to_version": dep.get("new_version"),
                    "env_check": env_check, "source": r["source"], "paper": r["paper"], "model": r["model"],
                    "prompt": r["prompt"], "paper_outcome": r["paper_outcome"], "patch_id": d.name,
                    "n_records_same_patch": len(rep.get("records", [])), "state": st.state, "reason": st.reason,
                    "outcome": out.get("outcome"), "build_outcome": b, "expected_build_outcome": exp,
                    "differs_from_paper": (b != exp) if b and st.state == "done" else None,
                    "invalid_rules": out.get("invalid_rules"), "invalid_warnings": out.get("invalid_warnings"),
                    "test_change": out.get("test_change"), "change_scope": out.get("change_scope"),
                    **dev_fix_summary(ip.analysis / "view.json"),
                    "flaky_tests": out.get("flaky_tests"), "tests_total": out.get("tests_total"),
                    "tests_failed": out.get("tests_failed"), "failed_tests": out.get("failed_tests"),
                    **{k: out.get(k) for k in ("coverage_status", "changed_code_lines", "changed_lines_covered",
                                               "changed_methods", "changed_methods_covered", "files_changed",
                                               "lines_added", "lines_removed", "changed_files",
                                               "time_evaluate_s")},
                    "paper_original_matches_breaking": r.get("paper_original_matches_breaking"),
                    "problems": (r.get("problems") or []) + [f"missing target {m}" for m in r.get("missing_targets", [])],
                    "patch_path": str(ip.repair_patch),
                })
    _write_table(rp.root / "imports.jsonl", rp.root / "imports.csv", rows)
    for name, rs in split_lists(rows).items():
        _write_table(rp.root / f"{name}.jsonl", rp.root / f"{name}.csv", rs)
    return rows


MAIN_SCOPES = ("main_only", "main_and_test")


def split_lists(rows: list[dict]) -> dict[str, list[dict]]:
    """RQ1 = passing, valid, main code changed, not flaky (A15: plausible+flaky reported separately). Test-only
    repairs are only checked for weakening (A29) and kept apart."""
    passing = [r for r in rows if r["build_outcome"] == "plausible"]
    ok = [r for r in passing if r["outcome"] == "plausible"]
    return {
        "rq1_candidates": [r for r in ok if r.get("change_scope") in MAIN_SCOPES and not r.get("flaky_tests")],
        "rq1_flaky": [r for r in ok if r.get("change_scope") in MAIN_SCOPES and r.get("flaky_tests")],
        "test_only_passing": [r for r in passing if r.get("change_scope") == "test_only"],
        "passing_but_invalid": [r for r in passing if r["outcome"] == "invalid" and r.get("change_scope") != "test_only"],
        "rq2_test_failures": [r for r in rows if r["build_outcome"] == "test_fail"],
    }


def _write_table(jsonl: Path, csv_path: Path, rows: list[dict]) -> None:
    write_text_atomic(jsonl, "".join(json.dumps(r, default=str) + "\n" for r in rows))
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=IMPORT_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: (json.dumps(v) if isinstance(v, list | dict) else v) for k, v in r.items()})


def read_imports(rp: RunPaths) -> list[dict]:
    return read_jsonl(rp.root / "imports.jsonl")
