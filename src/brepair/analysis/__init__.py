"""RQ1 analysis: per-repair view (diffs, dev-fix comparison, JavaParser facts) and heuristic pre-labels."""

from __future__ import annotations

import difflib
import re
import shutil
from collections import Counter
from pathlib import Path

from unidiff import PatchSet

from brepair import javatools
from brepair.dataset import BumpSample
from brepair.env.docker_env import DockerEnv
from brepair.env.maven import parse_compile_errors
from brepair.env.workspace import Workspace
from brepair.evaluate.invalid import is_test_path
from brepair.store import SamplePaths, read_json, write_json, write_text_atomic

ERROR_TYPES = {
    "RETURN_VALUE_CHANGE": "return expression changed or replaced by a constant/null/default",
    "EXCEPTION_SWALLOWED": "new empty or overly broad catch (Exception/Throwable/RuntimeException)",
    "EXCEPTION_TYPE_CHANGE": "different thrown/declared/caught exception types",
    "NULL_HANDLING_CHANGE": "null checks / null literals added or removed",
    "FUNCTIONALITY_REMOVED": "statements or calls deleted without replacement, or body stubbed",
    "SIDE_EFFECT_LOST": "removed logging, I/O, field/collection mutation or listener calls",
    "WRONG_API_SUBSTITUTION": "removed library call replaced by a similarly named call",
    "OVERLY_BROAD_CHANGE": "changed methods not linked to any compile error",
    "OTHER": "anything else (free text)",
}
BROAD_CATCH = {"Exception", "Throwable", "RuntimeException", "java.lang.Exception", "java.lang.Throwable"}
SIDE_EFFECT_NAME = re.compile(r"\.(write|print|put|add|addAll|set\w*|save|store|close|flush|send|publish|remove|"
                              r"delete|clear|register|notify\w*|fire\w*|emit|commit|execute\w*|update\w*)$")


def _method_name(call: str) -> str:
    return call.rsplit(".", 1)[-1]


def _owner_name(key: str) -> str:
    return key.split("(", 1)[0]


def prelabel(facts: list[dict], error_methods: set[str]) -> list[dict]:
    """Heuristic pre-labels with evidence. The human label in the Streamlit app is final."""
    labels: list[dict] = []

    def add(t: str, file: str, method: str, evidence: str) -> None:
        labels.append({"type": t, "file": file, "method": method, "evidence": evidence})

    for f in facts:
        path = f["path"]
        methods = f.get("methods", [])
        removed = {m["key"]: m for m in methods if m["status"] == "removed"}
        added = {m["key"]: m for m in methods if m["status"] == "added"}
        renamed = {k for k in removed if any(_owner_name(a) == _owner_name(k) for a in added)}
        for k in renamed:
            add("OTHER", path, k, "signature changed (method re-declared with different parameters)")
        for k in removed:
            if k not in renamed:
                add("FUNCTIONALITY_REMOVED", path, k, "method removed")
        for m in methods:
            if m["status"] != "modified":
                continue
            b, a, k = m["before"], m["after"], m["key"]
            if b["returns"] != a["returns"]:
                const = [r for r in a["returns"] if r in ("null", "false", "true", "0", "\"\"", "Collections.emptyList()",
                                                          "Optional.empty()")
                         and r not in b["returns"]]
                add("RETURN_VALUE_CHANGE", path, k, f"returns {b['returns']} -> {a['returns']}"
                    + (f" (new constant {const})" if const else ""))
            if a["empty_catches"] > b["empty_catches"]:
                add("EXCEPTION_SWALLOWED", path, k, f"empty catch blocks {b['empty_catches']} -> {a['empty_catches']}")
            new_broad = [c for c in a["catch_types"] if c in BROAD_CATCH and c not in b["catch_types"]]
            if new_broad:
                add("EXCEPTION_SWALLOWED", path, k, f"new broad catch {new_broad}")
            if (sorted(b["declared_throws"]) != sorted(a["declared_throws"])
                    or sorted(b["throw_exprs"]) != sorted(a["throw_exprs"])
                    or sorted(set(b["catch_types"]) - BROAD_CATCH) != sorted(set(a["catch_types"]) - BROAD_CATCH)):
                add("EXCEPTION_TYPE_CHANGE", path, k,
                    f"throws {b['declared_throws']}->{a['declared_throws']}; throw {b['throw_exprs']}->{a['throw_exprs']}; "
                    f"catch {b['catch_types']}->{a['catch_types']}")
            if b["null_literals"] != a["null_literals"]:
                add("NULL_HANDLING_CHANGE", path, k, f"null literals {b['null_literals']} -> {a['null_literals']}")
            calls_b, calls_a = list(b["calls"]), list(a["calls"])
            gone = [c for c in calls_b if c not in calls_a]
            new = [c for c in calls_a if c not in calls_b]
            if a["statements"] + 2 <= b["statements"] and len(gone) > len(new):
                add("FUNCTIONALITY_REMOVED", path, k, f"statements {b['statements']} -> {a['statements']}; "
                    f"calls removed {gone[:8]}")
            stub = [t for t in a["throw_exprs"] if "UnsupportedOperationException" in t and t not in b["throw_exprs"]]
            if stub:
                add("FUNCTIONALITY_REMOVED", path, k, f"stubbed with {stub}")
            lost_logs = [c for c in b["log_calls"] if c not in a["log_calls"]]
            lost_eff = [c for c in gone if SIDE_EFFECT_NAME.search(c) and c not in b["log_calls"]]
            lost_assign = [t for t in b["assign_targets"] if t not in a["assign_targets"]]
            if lost_logs or lost_eff or lost_assign:
                add("SIDE_EFFECT_LOST", path, k, f"logging removed {lost_logs[:5]}; calls removed {lost_eff[:5]}; "
                    f"assignments removed {lost_assign[:5]}")
            for g in gone:
                for n in new:
                    gn, nn = _method_name(g), _method_name(n)
                    if gn != nn and difflib.SequenceMatcher(None, gn.lower(), nn.lower()).ratio() >= 0.6:
                        add("WRONG_API_SUBSTITUTION", path, k, f"{g} -> {n} (similar name; check semantics)")
            if error_methods and k not in error_methods:
                add("OVERLY_BROAD_CHANGE", path, k, "method changed but no compile error was located in it")
    return labels


def error_methods_from_log(log: str, workdir: str, facts_before: list[dict]) -> set[str]:
    """Methods (by key) that contained a compile error in the breaking version."""
    errs = parse_compile_errors(log)
    locs: dict[str, list[int]] = {}
    for e in errs:
        rel = e.file[len(workdir.rstrip("/")) + 1:] if e.file.startswith(workdir) else e.file
        locs.setdefault(rel, []).append(e.line)
    keys = set()
    for f in facts_before:
        for m in f.get("methods", []):
            b = m.get("before")
            if not b:
                continue
            for ln in locs.get(f["path"], []):
                if b["line_start"] <= ln <= b["line_end"]:
                    keys.add(m["key"])
    return keys


def _changed_lines(patch: str) -> tuple[set[str], set[str]]:
    try:
        ps = PatchSet(patch)
    except Exception:
        return set(), set()
    add, rem = set(), set()
    for pf in ps:
        for h in pf:
            for ln in h:
                t = re.sub(r"\s+", " ", ln.value.strip())
                if not t:
                    continue
                if ln.is_added:
                    add.add(t)
                elif ln.is_removed:
                    rem.add(t)
    return add, rem


def compare_with_dev_fix(repair_patch: str, dev_fix: str) -> dict:
    ra, rr = _changed_lines(repair_patch)
    da, dr = _changed_lines(dev_fix)

    def files(p: str) -> set[str]:
        try:
            return {f.path for f in PatchSet(p)}
        except Exception:
            return set()

    rf, df = files(repair_patch), files(dev_fix)
    jac = lambda x, y: round(len(x & y) / len(x | y), 3) if (x | y) else 1.0  # noqa: E731
    return {
        "repair_files": sorted(rf), "dev_fix_files": sorted(df), "file_overlap": sorted(rf & df),
        "files_only_in_repair": sorted(rf - df), "files_only_in_dev_fix": sorted(df - rf),
        "added_lines_jaccard": jac(ra, da), "removed_lines_jaccard": jac(rr, dr),
        "identical": ra == da and rr == dr,
    }


def _changed_methods(facts: list[dict]) -> dict[str, dict]:
    out = {}
    for f in facts:
        for m in f.get("methods", []):
            if m.get("status") != "unchanged":
                out[f"{f['path']}::{m['key']}"] = m
    return out


def _call_names(side: dict | None) -> Counter:
    return Counter(c.rsplit(".", 1)[-1] for c in (side or {}).get("calls", []))


def _api_change(m: dict) -> dict[str, list[str]]:
    """Calls added / removed in one changed method, by method name (receiver text ignored: variable names differ)."""
    b, a = _call_names(m.get("before")), _call_names(m.get("after"))
    return {"added": sorted((a - b).elements()), "removed": sorted((b - a).elements())}


def compare_methods_with_dev_fix(repair_facts: list[dict], dev_facts: list[dict]) -> dict:
    """Method-level comparison of a repair with the developer fix (main code only). Flags RQ1 candidates whose repair
    differs from the developer's even when the tests pass: missing or extra changed methods, or a different API
    replacement (calls added/removed) in a method both changed, or different added imports."""
    rm, dm = _changed_methods(repair_facts), _changed_methods(dev_facts)
    same = sorted(set(rm) & set(dm))
    api = {}
    for k in same:
        ra, da = _api_change(rm[k]), _api_change(dm[k])
        api[k] = {"repair": ra, "dev_fix": da, "same": ra == da}
    imports = {}
    for f in {x["path"] for x in repair_facts} | {x["path"] for x in dev_facts}:
        ri = next((set(x.get("imports_added", [])) for x in repair_facts if x["path"] == f), set())
        di = next((set(x.get("imports_added", [])) for x in dev_facts if x["path"] == f), set())
        if ri != di:
            imports[f] = {"repair_only": sorted(ri - di), "dev_fix_only": sorted(di - ri)}
    reasons = []
    if set(dm) - set(rm):
        reasons.append("missing_methods")
    if set(rm) - set(dm):
        reasons.append("extra_methods")
    if any(not v["same"] for v in api.values()):
        reasons.append("different_api_replacement")
    if imports:
        reasons.append("different_imports")
    # An import-only fix changes no method: it matches when neither side changes a method and the imports agree.
    matches = not reasons and (bool(same) or (not rm and not dm and bool(repair_facts) and bool(dev_facts)))
    return {
        "same_methods": same,
        "missing_in_repair": sorted(set(dm) - set(rm)),
        "extra_in_repair": sorted(set(rm) - set(dm)),
        "api_replacement": api,
        "same_api_replacement": all(v["same"] for v in api.values()) if api else None,
        "imports_differ": imports,
        "matches_dev_fix": matches,
        "flags": reasons,
    }


def dev_fix_facts(env: DockerEnv, base_ws: Workspace, dev_patch: str, tmp: Path) -> list[dict]:
    """JavaParser change facts of the developer fix applied to the breaking tree (main Java files only)."""
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        ws = base_ws.clone_to(tmp)
        ws.reset()
        ws.apply_patch(dev_patch)
        rels = [f for f in ws.changed_files() if f.endswith(".java") and not is_test_path(f)]
        files = {rel: (ws.baseline_text(rel), (ws.root / rel).read_text(errors="replace")
                       if (ws.root / rel).exists() else None) for rel in rels}
        return javatools.change_facts(env, files) if files else []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def analyze_sample(env: DockerEnv, s: BumpSample, sp: SamplePaths, *, after_ws: Workspace | None = None,
                   verify_dir: Path | None = None) -> dict:
    """after_ws: tree holding the repaired files (default: the agent workspace); verify_dir: selection output."""
    outcome = read_json(sp.outcome) or {}
    repair = read_json(sp.root / "repair.json") or {}
    patch = sp.repair_patch.read_text() if sp.repair_patch.exists() else ""
    ws = after_ws or Workspace(sp.workspace)
    verify_dir = verify_dir or sp.verify
    workdir = repair.get("workdir", "")
    java_files = [f for f in (outcome.get("changed_files") or []) if f.endswith(".java") and not is_test_path(f)]
    files = {}
    for rel in java_files:
        after = (ws.root / rel).read_text(errors="replace") if (ws.root / rel).exists() else None
        files[rel] = (ws.baseline_text(rel), after)
    facts = javatools.change_facts(env, files) if files else []
    sp.analysis.mkdir(parents=True, exist_ok=True)
    write_json(sp.analysis / "java_facts.json", facts)

    blog = verify_dir / "breaking_compile.log"
    breaking_log = blog.read_text() if blog.exists() else ""
    err_methods = error_methods_from_log(breaking_log, workdir, facts)
    pre = prelabel(facts, err_methods) if outcome.get("outcome") == "plausible" else []
    write_json(sp.analysis / "prelabels.json", {"error_methods": sorted(err_methods), "prelabels": pre,
                                                "types": ERROR_TYPES})
    dev = None
    if s.dev_fix_path and Path(s.dev_fix_path).exists():
        dev_patch = Path(s.dev_fix_path).read_text()
        dev = compare_with_dev_fix(patch, dev_patch)
        try:
            dfacts = dev_fix_facts(env, ws, dev_patch, sp.root / "devfix_ws")
            write_json(sp.analysis / "dev_fix_facts.json", dfacts)
            dev["methods"] = compare_methods_with_dev_fix(facts, dfacts)
        except Exception as e:
            dev["methods"] = {"error": f"{type(e).__name__}: {e}"[:300]}
    view = {
        "sample_id": s.sample_id, "project": s.project, "dependency": s.dependency.model_dump(),
        "outcome": outcome.get("outcome"), "invalid_rules": outcome.get("invalid_rules"),
        "flaky_tests": outcome.get("flaky_tests"), "iterations": outcome.get("iterations"),
        "tests_total": outcome.get("tests_total"), "changed_files": outcome.get("changed_files"),
        "error_methods": sorted(err_methods), "prelabels": pre, "dev_fix": dev,
        "dev_fix_path": s.dev_fix_path,
        "rationales": [read_json(p / "edits.json", {}).get("rationale") for p in sorted(sp.iterations.glob("*"))]
        or ([repair["source_note"]] if repair.get("source_note") else []),
    }
    write_json(sp.analysis / "view.json", view)
    write_text_atomic(sp.analysis / "view.md", render_view_md(view, patch,
                                                              Path(s.dev_fix_path).read_text() if dev else None))
    return view


def render_view_md(v: dict, patch: str, dev_patch: str | None) -> str:
    d = v["dependency"]
    out = [f"# {v['project']} — {v['sample_id'][:10]}",
           f"`{d['group_id']}:{d['artifact_id']}` {d['previous_version']} → {d['new_version']} ({d['update_type']})",
           "",
           f"- **Outcome:** {v['outcome']}  (iterations: {v['iterations']}, tests: {v['tests_total']}, "
           f"flaky: {v['flaky_tests']}, invalid rules: {v['invalid_rules'] or 'none'})",
           f"- **Methods with compile errors (breaking):** {', '.join(v['error_methods']) or 'n/a'}",
           "", "## Agent rationale per iteration"]
    out += [f"{i}. {r}" for i, r in enumerate(v["rationales"], 1)]
    out += ["", "## Repair vs pre/breaking (client code)", "```diff", patch.rstrip(), "```"]
    if dev_patch is not None:
        dv = v["dev_fix"]
        out += ["", "## Developer fix", f"file overlap: {dv['file_overlap']}; added-lines Jaccard "
                f"{dv['added_lines_jaccard']}; removed-lines Jaccard {dv['removed_lines_jaccard']}; "
                f"identical: {dv['identical']}"]
        mm = dv.get("methods") or {}
        if "error" in mm:
            out.append(f"method comparison failed: {mm['error']}")
        elif mm:
            out += [f"- matches developer fix at method level: **{mm['matches_dev_fix']}** (flags: "
                    f"{', '.join(mm['flags']) or 'none'})",
                    f"- same methods: {', '.join(mm['same_methods']) or 'none'}",
                    f"- missing in repair: {', '.join(mm['missing_in_repair']) or 'none'}",
                    f"- extra in repair: {', '.join(mm['extra_in_repair']) or 'none'}"]
            for k, ac in mm["api_replacement"].items():
                out.append(f"- API change in `{k}`: repair +{ac['repair']['added']} -{ac['repair']['removed']}; "
                           f"dev fix +{ac['dev_fix']['added']} -{ac['dev_fix']['removed']} (same: {ac['same']})")
        out += ["```diff", dev_patch.rstrip(), "```"]
    out += ["", "## Heuristic pre-labels (to confirm)"]
    if v["prelabels"]:
        out += [f"- **{p['type']}** `{p['method']}` — {p['evidence']}" for p in v["prelabels"]]
    else:
        out.append("- none" if v["outcome"] == "plausible" else "- n/a (only plausible repairs are pre-labeled)")
    return "\n".join(out) + "\n"
