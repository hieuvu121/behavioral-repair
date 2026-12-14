"""Run folder layout, atomic IO, per-sample status, budget and summaries."""

from __future__ import annotations

import csv
import json
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _default(o: Any) -> Any:
    if isinstance(o, BaseModel):
        return o.model_dump(mode="json")
    if isinstance(o, Path):
        return str(o)
    raise TypeError(f"not serializable: {type(o)}")


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def write_json(path: Path, obj: Any) -> None:
    write_text_atomic(path, json.dumps(obj, indent=2, default=_default, ensure_ascii=False) + "\n")


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text())


_append_lock = threading.Lock()


def append_jsonl(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, default=_default, ensure_ascii=False)
    with _append_lock, open(path, "a") as f:
        f.write(line + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


class SamplePaths:
    def __init__(self, root: Path):
        self.root = root

    def __getattr__(self, name: str) -> Path:  # convenient named sub-paths
        mapping = {
            "status": "status.json",
            "sample": "sample.json",
            "verify": "verify",
            "transcript": "llm_transcript.jsonl",
            "iterations": "iterations",
            "repair_patch": "repair.patch",
            "eval": "eval",
            "outcome": "outcome.json",
            "analysis": "analysis",
            "workspace": "workspace",
            "libs": "libs",
            "timing": "timing.json",
        }
        if name in mapping:
            return self.root / mapping[name]
        raise AttributeError(name)

    def iteration(self, i: int) -> Path:
        return self.root / "iterations" / f"{i:02d}"


class RunPaths:
    def __init__(self, results_root: Path, run_id: str):
        self.root = results_root / run_id
        self.run_json = self.root / "run.json"
        self.budget = self.root / "budget.json"
        self.selection = self.root / "selection.json"
        self.summary_jsonl = self.root / "summary.jsonl"
        self.summary_csv = self.root / "summary.csv"
        self.labels = self.root / "labels.jsonl"
        self.report = self.root / "report"
        self.log = self.root / "run.log"

    def sample(self, sample_id: str) -> SamplePaths:
        return SamplePaths(self.root / sample_id)


# ---------------------------------------------------------------- status / resume

STAGES = ["verified", "repaired", "evaluated", "analyzed"]


class Status(BaseModel):
    stage: str | None = None  # last completed stage
    state: str = "pending"  # pending | done | error | not_run
    reason: str | None = None
    config_hash: str | None = None
    updated: str | None = None
    history: list[dict] = []


def load_status(sp: SamplePaths) -> Status:
    data = read_json(sp.status)
    return Status.model_validate(data) if data else Status()


def save_status(sp: SamplePaths, stage: str | None, state: str, reason: str | None, config_hash: str | None) -> Status:
    st = load_status(sp)
    st.history.append({"stage": stage, "state": state, "reason": reason, "at": now_iso()})
    st.stage, st.state, st.reason, st.config_hash, st.updated = stage, state, reason, config_hash, now_iso()
    write_json(sp.status, st)
    return st


def stage_done(sp: SamplePaths, stage: str, config_hash: str | None) -> bool:
    st = load_status(sp)
    if st.stage is None or st.state != "done":
        return False
    if config_hash is not None and st.config_hash not in (None, config_hash):
        return False
    return STAGES.index(st.stage) >= STAGES.index(stage)


# ---------------------------------------------------------------- summary

SUMMARY_FIELDS = [
    "run_id", "llm_provider", "llm_model", "sample_id", "project", "dependency", "from_version", "to_version", "update_type", "has_dev_fix",
    "env_check", "state", "reason", "outcome", "invalid_rules", "test_change", "change_scope", "flaky_tests", "iterations", "stop_reason",
    "tests_total", "tests_failed", "files_changed", "lines_added", "lines_removed",
    "coverage_status", "changed_code_lines", "changed_lines_covered", "changed_methods", "changed_methods_covered",
    "input_tokens", "output_tokens", "cost_usd", "llm_calls", "rate_limit_retries", "rejected_tool_calls",
    "time_verify_s", "time_repair_s", "time_evaluate_s", "behavior_label", "error_types",
    "dev_fix_matches", "dev_fix_flags",
]


def dev_fix_summary(view_path: Path) -> dict:
    """Method-level developer-fix comparison from an analysis view (None when there is no dev fix or no analysis)."""
    m = (((read_json(view_path, {}) or {}).get("dev_fix") or {}).get("methods")) or {}
    if not m or "error" in m:
        return {"dev_fix_matches": None, "dev_fix_flags": [m["error"]] if "error" in m else None}
    return {"dev_fix_matches": m.get("matches_dev_fix"), "dev_fix_flags": m.get("flags")}


def rebuild_summary(rp: RunPaths) -> list[dict]:
    """Rebuild summary.jsonl / summary.csv from per-sample outcome.json (never corrupted by crashes)."""
    rows = []
    selection = read_json(rp.selection, {}) or {}
    ids = selection.get("accepted", [])
    run_llm = (read_json(rp.run_json, {}) or {}).get("llm") or {}  # fallback for error rows without repair.json
    labels = {}
    for rec in read_jsonl(rp.labels):
        labels[rec["sample_id"]] = rec
    for sid in ids:
        sp = rp.sample(sid)
        row = read_json(sp.outcome) or {}
        st = load_status(sp)
        sample = read_json(sp.sample) or {}
        dep = sample.get("dependency", {})
        base = {
            "run_id": rp.root.name, "sample_id": sid, "project": sample.get("project"),
            "dependency": f"{dep.get('group_id')}:{dep.get('artifact_id')}" if dep else None,
            "from_version": dep.get("previous_version"), "to_version": dep.get("new_version"),
            "update_type": dep.get("update_type"), "has_dev_fix": bool(sample.get("dev_fix_path")),
            "env_check": (read_json(sp.verify / "verify.json", {}) or {}).get("env_check"),
            "state": st.state, "reason": st.reason,
        }
        base.update({k: v for k, v in row.items() if k in SUMMARY_FIELDS and k not in base})
        for k in ("llm_provider", "llm_model"):
            if base.get(k) is None:
                base[k] = run_llm.get(k)
        base.update(dev_fix_summary(sp.analysis / "view.json"))
        lab = labels.get(sid)
        if lab:
            base["behavior_label"] = lab.get("label")
            base["error_types"] = lab.get("error_types")
        rows.append({k: base.get(k) for k in SUMMARY_FIELDS})
    write_text_atomic(rp.summary_jsonl, "".join(json.dumps(r, default=_default) + "\n" for r in rows))
    rp.summary_csv.parent.mkdir(parents=True, exist_ok=True)
    with open(rp.summary_csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: (json.dumps(v) if isinstance(v, list | dict) else v) for k, v in r.items()})
    return rows
