"""CLI: one command per step. Every step is resumable and records failures with a reason."""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

import typer
from dotenv import load_dotenv
from loguru import logger

from brepair.config import Config, load_config
from brepair.dataset import BumpSample
from brepair.store import (
    RunPaths,
    load_status,
    read_json,
    rebuild_summary,
    save_status,
    stage_done,
    write_json,
)
from brepair.store.budget import BudgetExceeded, BudgetTracker
from brepair.store.runmeta import ROOT, write_run_meta

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Behavioral-repair research framework (BUMP).")

CONFIG_OPT = typer.Option(Path("config/pilot.yaml"), "--config", "-c", help="YAML config")


def _setup(config: Path, step: str) -> tuple[Config, RunPaths]:
    load_dotenv(ROOT / ".env")
    cfg = load_config(config)
    rp = RunPaths(cfg.results_root, cfg.run_id)
    rp.root.mkdir(parents=True, exist_ok=True)
    logger.remove()
    logger.add(sys.stderr, level="INFO", format="<green>{time:HH:mm:ss}</green> {level: <7} {message}")
    logger.add(rp.log, level="DEBUG")
    write_run_meta(cfg, rp, step)
    return cfg, rp


def _env(cfg: Config):
    from brepair.env.docker_env import DockerEnv
    return DockerEnv(cfg.env, cfg.cache_root)


def _accepted(rp: RunPaths) -> list[str]:
    sel = read_json(rp.selection)
    if not sel:
        raise typer.BadParameter("no selection yet: run `brepair select` first")
    return sel["accepted"]


def _sample(rp: RunPaths, sid: str) -> BumpSample:
    return BumpSample.model_validate(read_json(rp.sample(sid).sample))


def _record_error(rp: RunPaths, sid: str, stage_before: str | None, reason: str, cfg_hash: str) -> None:
    sp = rp.sample(sid)
    save_status(sp, stage_before, "error", reason, cfg_hash)
    out = read_json(sp.outcome) or {}
    out.update({"sample_id": sid, "outcome": "error", "error": reason})
    write_json(sp.outcome, out)


@app.command()
def select(config: Path = CONFIG_OPT) -> None:
    """Select and verify samples (pre passes twice with tests, breaking fails to compile)."""
    cfg, rp = _setup(config, "select")
    from brepair.dataset.selection import select as do_select
    sel = do_select(cfg, _env(cfg), rp)
    typer.echo(f"accepted {len(sel['accepted'])}/{cfg.selection.n}: {sel['accepted']}")
    typer.echo(f"rejected by reason: {sel['rejected_by_reason']}")


@app.command()
def repair(config: Path = CONFIG_OPT, sample: list[str] = typer.Option(None, "--sample"),
           force: bool = typer.Option(False, "--force"), retry_errors: bool = typer.Option(False, "--retry-errors")) -> None:
    """Run the repair agent on selected samples (skips finished ones)."""
    cfg, rp = _setup(config, "repair")
    from brepair.llm import LLMClient, ProviderStop
    from brepair.repair import repair_sample
    env = _env(cfg)
    if cfg.llm is None:
        raise typer.BadParameter("this config has no `llm` section (import run?): use `brepair import-repairs`")
    budget = BudgetTracker(rp.budget, cfg.budget.max_usd, cfg.budget.max_tokens)
    llm = LLMClient(cfg.llm, budget)
    h = cfg.result_hash()
    ids = sample or _accepted(rp)
    for n, sid in enumerate(ids):
        sp = rp.sample(sid)
        st = load_status(sp)
        if not force and stage_done(sp, "repaired", h):
            logger.info(f"[{sid[:10]}] repair cached, skipping")
            continue
        if st.state == "error" and not (retry_errors or force):
            logger.info(f"[{sid[:10]}] previous error ({st.reason}); use --retry-errors")
            continue
        if st.config_hash and st.config_hash != h and not force and st.stage in ("repaired", "evaluated", "analyzed"):
            raise typer.BadParameter(f"{sid}: finished with a different config hash; use --force or a new run_id")
        s = _sample(rp, sid)
        logger.info(f"[{sid[:10]}] repairing {s.project} ({s.dependency.artifact_id} "
                    f"{s.dependency.previous_version}->{s.dependency.new_version})")
        try:
            rec = repair_sample(cfg, env, llm, s, sp)
            save_status(sp, "repaired", "done", None, h)
            logger.info(f"[{sid[:10]}] repair done: {rec['stop_reason']} after {rec['iterations']} iteration(s), "
                        f"${rec['cost_usd']:.4f}")
        except ProviderStop as e:  # daily limit / model unavailable / other model served: stop, never substitute
            _record_error(rp, sid, "verified", f"provider_error: {type(e).__name__}: {e}"[:500], h)
            (sp.root / "error_traceback.txt").write_text(traceback.format_exc())
            for rest in ids[n + 1:]:
                if not stage_done(rp.sample(rest), "repaired", h):
                    save_status(rp.sample(rest), "verified", "not_run", f"provider_error: {type(e).__name__}", h)
            logger.error(f"provider stopped the run: {e}")
            break
        except BudgetExceeded as e:
            _record_error(rp, sid, "verified", f"budget_exceeded: {e}", h)
            for rest in ids[n + 1:]:
                if not stage_done(rp.sample(rest), "repaired", h):
                    save_status(rp.sample(rest), "verified", "not_run", "budget_exceeded", h)
            logger.error(f"budget exhausted: {e}")
            break
        except Exception as e:
            logger.exception(f"[{sid[:10]}] repair failed")
            _record_error(rp, sid, "verified", f"{type(e).__name__}: {e}"[:500], h)
            (sp.root / "error_traceback.txt").write_text(traceback.format_exc())
    rebuild_summary(rp)
    typer.echo(f"budget used: ${budget.usd:.4f} of ${cfg.budget.max_usd}; tokens {budget.tokens}")


@app.command()
def evaluate(config: Path = CONFIG_OPT, sample: list[str] = typer.Option(None, "--sample"),
             force: bool = typer.Option(False, "--force")) -> None:
    """Re-build each final repair in a fresh container, detect invalid repairs, classify the outcome."""
    cfg, rp = _setup(config, "evaluate")
    from brepair.evaluate import evaluate_sample
    env = _env(cfg)
    h = cfg.result_hash()
    for sid in sample or _accepted(rp):
        sp = rp.sample(sid)
        if not force and stage_done(sp, "evaluated", h):
            logger.info(f"[{sid[:10]}] evaluation cached, skipping")
            continue
        if not stage_done(sp, "repaired", h):
            logger.warning(f"[{sid[:10]}] not repaired yet (status: {load_status(sp).state}), skipping")
            continue
        s = _sample(rp, sid)
        try:
            rec = evaluate_sample(cfg, env, s, sp)
            save_status(sp, "evaluated", "done", None, h)
            logger.info(f"[{sid[:10]}] outcome: {rec['outcome']} invalid={rec['invalid_rules']} "
                        f"tests={rec['tests_total']} failed={rec['tests_failed']}")
        except Exception as e:
            logger.exception(f"[{sid[:10]}] evaluation failed")
            _record_error(rp, sid, "repaired", f"evaluate: {type(e).__name__}: {e}"[:500], h)
            (sp.root / "error_traceback.txt").write_text(traceback.format_exc())
            continue
        if not cfg.env.keep_images:  # sample finished: free disk
            env.remove_image(s.breaking_image)
    rebuild_summary(rp)


@app.command()
def analyze(config: Path = CONFIG_OPT, sample: list[str] = typer.Option(None, "--sample"),
            force: bool = typer.Option(False, "--force")) -> None:
    """Build RQ1 analysis views (diffs, dev-fix comparison, JavaParser facts, pre-labels)."""
    cfg, rp = _setup(config, "analyze")
    from brepair.analysis import analyze_sample
    env = _env(cfg)
    h = cfg.result_hash()
    for sid in sample or _accepted(rp):
        sp = rp.sample(sid)
        if not force and stage_done(sp, "analyzed", h):
            continue
        if not stage_done(sp, "evaluated", h):
            logger.warning(f"[{sid[:10]}] not evaluated yet, skipping")
            continue
        try:
            v = analyze_sample(env, _sample(rp, sid), sp)
            save_status(sp, "analyzed", "done", None, h)
            logger.info(f"[{sid[:10]}] analysis: {len(v['prelabels'])} pre-label(s) -> {sp.analysis / 'view.md'}")
        except Exception as e:
            logger.exception(f"[{sid[:10]}] analysis failed")
            save_status(sp, "evaluated", "done", f"analyze failed: {type(e).__name__}: {e}"[:300], h)
            (sp.root / "error_traceback.txt").write_text(traceback.format_exc())
    rebuild_summary(rp)


@app.command()
def run(config: Path = CONFIG_OPT) -> None:
    """select -> repair -> evaluate -> analyze."""
    select(config)
    repair(config, None, False, False)
    evaluate(config, None, False)
    analyze(config, None, False)


@app.command("import-repairs")
def import_repairs(config: Path = CONFIG_OPT, sample: list[str] = typer.Option(None, "--sample"),
                   force: bool = typer.Option(False, "--force")) -> None:
    """A27: evaluate + analyze repairs published by another paper (config `imports:`) on the selected samples.
    No LLM calls. Resumable per unique patch."""
    cfg, rp = _setup(config, "import-repairs")
    if cfg.imports is None:
        raise typer.BadParameter("config has no `imports:` section")
    from brepair.imports import import_sample, rebuild_imports
    env = _env(cfg)
    h = cfg.result_hash()
    for sid in sample or _accepted(rp):
        s = _sample(rp, sid)
        logger.info(f"[{sid[:10]}] importing {cfg.imports.source} repairs for {s.project} "
                    f"({s.dependency.artifact_id} {s.dependency.previous_version}->{s.dependency.new_version})")
        try:
            import_sample(cfg, env, s, rp.sample(sid), h, force)
        except Exception:
            logger.exception(f"[{sid[:10]}] import failed")
            (rp.sample(sid).root / "error_traceback.txt").write_text(traceback.format_exc())
        rebuild_imports(rp)
    rows = rebuild_imports(rp)
    _print_imports(rows)


@app.command("imports-list")
def imports_list(config: Path = CONFIG_OPT) -> None:
    """Print imported repairs: passing (RQ1 labeling), passing-but-invalid, test failures (RQ2), disagreements."""
    cfg, rp = _setup(config, "imports-list")
    from brepair.imports import rebuild_imports
    _print_imports(rebuild_imports(rp))


def _print_imports(rows: list[dict]) -> None:
    from collections import Counter

    def line(r: dict) -> str:
        return (f"  {r['sample_id'][:10]} {r['project']:<22} {r['to_version']:<10} {r['prompt']:<28} {r['model']:<26} "
                f"paper={r['paper_outcome']:<13} ours={r['outcome']}/{r['build_outcome']} "
                f"tests={r['tests_total']} failed={r['tests_failed']} invalid={r['invalid_rules'] or '-'} "
                f"tests_edit={r.get('test_change') or '-'} scope={r.get('change_scope') or '-'} "
                f"dev_fix_match={r.get('dev_fix_matches')} {r.get('dev_fix_flags') or ''} patch={r['patch_id']}")
    counts = Counter(f"{r['outcome']}/{r['build_outcome']}" for r in rows)
    typer.echo(f"{len(rows)} imported record(s); ours (outcome/build): {dict(counts)}")
    from brepair.imports import split_lists
    lists = split_lists(rows)
    groups = [("RQ1 labeling: PASS, valid, main code changed, not flaky", lambda r: r in lists["rq1_candidates"]),
              ("PASS but flaky (A15, reported apart from the RQ1 counts)", lambda r: r in lists["rq1_flaky"]),
              ("PASS, test-only repair (checked for weakening only; class in tests_edit)",
               lambda r: r in lists["test_only_passing"]),
              ("PASS but INVALID (weakened/unverified tests, build rules)", lambda r: r in lists["passing_but_invalid"]),
              ("TEST FAILURE in our environment -> RQ2 known behavior-changing", lambda r: r in lists["rq2_test_failures"]),
              ("our build result DIFFERS from the paper", lambda r: r["differs_from_paper"]),
              ("errors / not evaluated", lambda r: r["state"] != "done")]
    for title, pred in groups:
        sel = [r for r in rows if pred(r)]
        typer.echo(f"\n{title}: {len(sel)} record(s), {len({r['patch_id'] for r in sel})} unique patch(es)")
        for r in sel:
            typer.echo(line(r))


@app.command()
def reclassify(config: Path = CONFIG_OPT, sample: list[str] = typer.Option(None, "--sample")) -> None:
    """Re-run the invalid-repair rules (e.g. after a rule change, A29) on every evaluated repair of the run, agent and
    imported, without rebuilding. Prints old -> new classification."""
    cfg, rp = _setup(config, "reclassify")
    from brepair.env.workspace import Workspace
    from brepair.evaluate import reclassify as reclass
    from brepair.imports import ImportPaths, rebuild_imports
    env = _env(cfg)
    any_imports = False
    for sid in sample or _accepted(rp):
        s, sp = _sample(rp, sid), rp.sample(sid)
        base = Workspace(sp.workspace)
        if not base.has_baseline:
            logger.warning(f"[{sid[:10]}] no baseline workspace; skipped")
            continue
        targets = [(sid[:10], sp)] if sp.outcome.exists() else []
        if (sp.root / "imports").is_dir():
            any_imports = True
            targets += [(f"{sid[:10]}/{d.name}", ImportPaths(d)) for d in sorted((sp.root / "imports").iterdir())
                        if d.is_dir()]
        for name, tp in targets:
            rec = reclass(env, s, tp, base)
            if rec:
                p = rec["previous_classification"]
                typer.echo(f"{name}: {p['outcome']} {p['invalid_rules'] or '-'} -> {rec['outcome']} "
                           f"{rec['invalid_rules'] or '-'} test_change={rec['test_change']} "
                           f"warnings={rec['invalid_warnings']}")
    if any_imports:
        rebuild_imports(rp)
    rebuild_summary(rp)


@app.command()
def summary(config: Path = CONFIG_OPT) -> None:
    """Rebuild summary.jsonl/csv and print it."""
    cfg, rp = _setup(config, "summary")
    rows = rebuild_summary(rp)
    for r in rows:
        typer.echo(f"{r['sample_id'][:10]} {r['project']:<30} state={r['state']:<8} outcome={r['outcome']} "
                   f"iters={r['iterations']} cost=${r['cost_usd']} reason={r['reason']}")
    b = read_json(rp.budget, {})
    typer.echo(f"budget: {b}")


@app.command()
def cleanup(config: Path = CONFIG_OPT, all_images: bool = typer.Option(False, "--all-images",
            help="remove every local BUMP image, not only finished samples' images")) -> None:
    """Remove leftover containers and BUMP images that are no longer needed."""
    cfg, rp = _setup(config, "cleanup")
    env = _env(cfg)
    n = env.cleanup_containers()
    keep = set()
    if not all_images and rp.selection.exists():
        for sid in _accepted(rp):
            if not stage_done(rp.sample(sid), "evaluated", None):
                keep.add(_sample(rp, sid).breaking_image)
    removed = [ref for ref in env.local_bump_images() if ref not in keep]
    for ref in removed:
        env.remove_image(ref)
    typer.echo(f"removed {n} container(s) and {len(removed)} image(s); kept {sorted(keep)}")


@app.command("javatools-build")
def javatools_build() -> None:
    """Build the JavaParser change-fact extractor jar (native JDK container)."""
    from brepair import javatools
    typer.echo(f"built {javatools.build()}")


if __name__ == "__main__":
    app()
