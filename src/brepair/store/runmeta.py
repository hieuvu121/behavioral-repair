"""run.json: config, code version, prompt hashes, environment."""

from __future__ import annotations

import hashlib
import platform
import subprocess
import sys
from importlib import metadata
from pathlib import Path

from brepair import __version__
from brepair.config import NO_LLM_TAG, Config, prompt_hash
from brepair.store import RunPaths, now_iso, read_json, write_json

ROOT = Path(__file__).resolve().parents[3]


def _git(*args: str) -> str | None:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return None


def source_hash() -> str:
    """Hash of the framework source, recorded alongside the git commit (covers uncommitted changes)."""
    h = hashlib.sha256()
    for p in sorted((ROOT / "src").rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(str(p.relative_to(ROOT)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _import_meta(cfg: Config) -> dict | None:
    if not cfg.imports:
        return None
    p = cfg.imports.path if cfg.imports.path.is_absolute() else ROOT / cfg.imports.path
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=p, capture_output=True, text=True,
                                check=True).stdout.strip()
    except Exception:
        commit = None
    return {"source": cfg.imports.source, "path": str(cfg.imports.path), "commit": commit}


class RunModelMismatch(RuntimeError):
    pass


IDENTITY_KEYS = ("llm_provider", "llm_base_url", "llm_model")


def write_run_meta(cfg: Config, rp: RunPaths, step: str) -> None:
    meta = read_json(rp.run_json, {}) or {}
    tag = cfg.llm.tag() if cfg.llm else dict(NO_LLM_TAG)
    old = meta.get("llm")
    if old and any(old.get(k) != tag[k] for k in IDENTITY_KEYS):
        raise RunModelMismatch(
            f"run '{cfg.run_id}' was created with {old.get('llm_provider')}:{old.get('llm_model')} "
            f"({old.get('llm_base_url')}); config now says {tag['llm_provider']}:{tag['llm_model']} "
            f"({tag['llm_base_url']}). Use a new run_id so results from different models are never mixed.")
    pkgs = {}
    for name in ["openai", "docker", "pydantic", "typer", "junitparser", "unidiff"]:
        try:
            pkgs[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            pkgs[name] = None
    meta.setdefault("created", now_iso())
    meta.update({
        "run_id": cfg.run_id,
        "framework_version": __version__,
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain")),
        "source_hash": source_hash(),
        "config": cfg.model_dump(mode="json"),
        "config_result_hash": cfg.result_hash(),
        "prompt_hash": prompt_hash(cfg.repair.prompt_version),
        "seed": cfg.seed,
        "llm": tag,
        "llm_temperature": cfg.llm.temperature if cfg.llm else None,
        "llm_seed": cfg.llm.seed if cfg.llm else None,
        "imports": _import_meta(cfg),
        "python": sys.version.split()[0],
        "packages": pkgs,
        "host": {"machine": platform.machine(), "system": platform.platform()},
        "updated": now_iso(),
    })
    meta.setdefault("steps", []).append({"step": step, "at": now_iso(), "source_hash": meta["source_hash"]})
    write_json(rp.run_json, meta)
