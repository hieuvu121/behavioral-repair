"""Agentic repair loop (plain Python): explore -> submit_patch -> compile -> test -> feedback, up to max_iterations."""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from brepair.config import Config
from brepair.dataset import BumpSample, api_diff
from brepair.env import ProjectContainer
from brepair.env.docker_env import DockerEnv
from brepair.env.m2 import supplement_for
from brepair.env.maven import parse_compile_errors
from brepair.env.workspace import Edit, Workspace
from brepair.evaluate.invalid import is_test_path
from brepair.llm import BaseLLM, ToolCallRejected
from brepair.repair.feedback import IterationContext, build_sources, render_compile_errors, render_feedback
from brepair.repair.tools import TOOL_SCHEMAS, RepairTools
from brepair.store import SamplePaths, read_json, write_json, write_text_atomic

PROMPTS = Path(__file__).parent / "prompts"
NUDGE = "Use the tools to inspect the code; finish this iteration by calling submit_patch."
SUBMIT_NOW = ("You have reached the tool-call limit for this iteration. Call submit_patch now with your best patch "
              "(you will get build and test feedback and can refine it in the next iteration).")


@dataclass
class LoopResult:
    iterations: int = 0
    stop_reason: str = ""
    all_passed: bool = False
    iteration_records: list[dict] = field(default_factory=list)
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    api_retries: int = 0
    rate_limit_retries: int = 0
    rejected_tool_calls: int = 0  # tool calls the provider rejected server-side (Groq tool_use_failed)


def _layout(ws: Workspace) -> str:
    out = []
    for p in sorted(ws.root.rglob("*")):
        rel = p.relative_to(ws.root)
        if ".git" in rel.parts or len(rel.parts) > 3:
            continue
        if p.is_dir():
            out.append(str(rel) + "/")
        elif len(rel.parts) <= 1:
            out.append(str(rel))
    return "\n".join(out[:120])


def _api_diff_text(bump_root: Path, sid: str, max_items: int = 25) -> str:
    d = api_diff(bump_root, sid)
    if not d:
        return ""
    elems = d.get("allPotentialBreakingElements") or []
    if not elems:
        return ""
    lines = ["## Library elements involved in the errors (from BUMP's API-diff analysis)"]
    lines += [f"- `{e}`" for e in list(elems)[:max_items]]
    return "\n".join(lines) + "\n\n"


def initial_prompt(cfg: Config, s: BumpSample, ws: Workspace, workdir: str, breaking_log: str,
                   tools: RepairTools) -> str:
    errs = parse_compile_errors(breaking_log)
    errors = render_compile_errors(errs, ws, workdir, cfg.repair.feedback_max_chars) if errs else \
        "(no javac errors could be parsed; see Maven output)\n" + "\n".join(
            x for x in breaking_log.splitlines() if x.startswith("[ERROR]"))[:3000]
    tmpl = (PROMPTS / f"{cfg.repair.prompt_version}_task.md").read_text()
    d = s.dependency
    return tmpl.format(
        project=s.project, java_version=s.java_version, group_id=d.group_id, artifact_id=d.artifact_id,
        previous_version=d.previous_version, new_version=d.new_version, update_type=d.update_type,
        old_jars=", ".join(j.name for j in tools.jars("old")) or "none",
        new_jars=", ".join(j.name for j in tools.jars("new")) or "none",
        compile_errors=errors, api_diff=_api_diff_text(cfg.bump_root, s.sample_id), layout=_layout(ws),
    )


def test_edit_policy(prompt_version: str) -> str:
    """A10 (revised 2026-12-14): the agent's test edits are kept in the build and judged by the A29 rule. Prompt v1
    predates the decision and tells the model its test edits are ignored, so v1 runs keep the old restore policy."""
    return "restore" if prompt_version == "v1" else "keep"


def build_and_feedback(pc: ProjectContainer, ws: Workspace, it_dir: Path, sources, i: int, max_chars: int,
                       apply_ok: bool, policy: str = "keep") -> tuple[list, dict]:
    """Sync workspace, compile, test, collect feedback. With policy "restore" the original tests are put back inside
    the container first (old A10); with "keep" the agent's test edits are built as written (revised A10)."""
    comp = test = None
    ignored: list[str] = []
    if apply_ok:
        pc.sync(ws)
        ignored = [f for f in ws.changed_files() if is_test_path(f)] if policy == "restore" else []
        for rel in ignored:  # tests are fixed: put the baseline version (or nothing) into the container
            base = ws.baseline_text(rel)
            target = f"{pc.workdir}/{rel}"
            if base is None:
                pc.env.exec(pc.container, f"rm -f '{target}'", 60)
            else:
                pc.env.put_file(pc.container, base.encode(), str(Path(target).parent), Path(target).name)
        comp = pc.compile(it_dir / "compile.log")
        if comp.ok:
            test = pc.test(it_dir / "test.log", it_dir / "surefire")
    ictx = IterationContext(i, ws, pc.workdir, comp, test, ignored, max_chars)
    items = [src.collect(ictx) for src in sources]
    meta = {"compile": comp.to_dict() if comp else None, "test": test.to_dict() if test else None,
            "ignored_test_edits": ignored}
    return items, meta


MAX_REJECTED_IN_A_ROW = 3
TOOL_REJECTED = ("Your previous tool call was rejected by the API and was NOT executed: {error}\n"
                 "Call the tool again with arguments that match its schema.")


def run_loop(cfg: Config, s: BumpSample, ws: Workspace, pc: ProjectContainer, llm: BaseLLM, sp: SamplePaths,
             breaking_log: str) -> LoopResult:
    tools = RepairTools(ws, pc, sp.libs, cfg.repair.tool_output_max_chars)
    tools.install_libs()
    sources = build_sources(cfg.repair.feedback)
    system = (PROMPTS / f"{cfg.repair.prompt_version}_system.md").read_text()
    user = initial_prompt(cfg, s, ws, pc.workdir, breaking_log, tools)
    write_text_atomic(sp.root / "initial_prompt.md", user)
    conv = llm.new_conversation(system, user)
    res = LoopResult()
    cap = cfg.repair.max_tool_calls_per_iteration
    hard_cap = cap + 3  # after the cap the agent is told to submit; after hard_cap the iteration ends without a patch

    def ask(tag: str):
        for attempt in range(MAX_REJECTED_IN_A_ROW + 1):
            try:
                r = llm.step(conv, TOOL_SCHEMAS, sp.transcript, tag=tag if attempt == 0 else f"{tag}.rej{attempt}")
                break
            except ToolCallRejected as e:
                res.llm_calls += 1
                res.rejected_tool_calls += 1
                if attempt == MAX_REJECTED_IN_A_ROW:
                    raise
                conv.add_user_text(TOOL_REJECTED.format(error=e.message))
        res.api_retries += r.retries
        res.rate_limit_retries += r.rate_limit_retries
        res.llm_calls += 1
        res.input_tokens += r.input_tokens
        res.output_tokens += r.output_tokens
        res.cost_usd += r.cost_usd
        return r

    for i in range(1, cfg.repair.max_iterations + 1):
        it_dir = sp.iteration(i)
        it_dir.mkdir(parents=True, exist_ok=True)
        t0 = time.time()
        submit_id: str | None = None
        args: dict = {"edits": [], "rationale": "(no patch submitted)"}
        pending: list[tuple[str, str, bool]] = []  # tool results waiting to be sent with the feedback
        tool_log = []
        steps = 0
        while True:
            r = ask(f"iter{i}.step{steps}")
            steps += 1
            truncated = r.finish_reason in ("max_tokens", "length")
            if not r.tool_calls:
                if steps >= hard_cap:
                    break
                conv.add_user_text(SUBMIT_NOW if steps >= cap else NUDGE)
                continue
            results: list[tuple[str, str, bool]] = []
            for tc in r.tool_calls:
                if truncated:
                    results.append((tc.id, "ERROR: your output was cut off (max_tokens) before this call was complete; "
                                           "repeat it with a smaller input.", True))
                    continue
                if tc.name == "submit_patch" and submit_id is None:
                    try:
                        args = json.loads(tc.arguments or "{}")
                    except json.JSONDecodeError as e:
                        args = {"edits": [], "rationale": f"(invalid JSON arguments: {e})"}
                    submit_id = tc.id
                    continue
                if tc.name == "submit_patch":
                    results.append((tc.id, "ERROR: only one submit_patch per iteration; this call was ignored.", True))
                    continue
                out = tools.call(tc.name, tc.arguments)
                tool_log.append({"tool": tc.name, "arguments": tc.arguments, "output_chars": len(out)})
                results.append((tc.id, out, out.startswith("ERROR")))
            if submit_id is not None or steps >= hard_cap:
                pending = results
                break
            conv.add_tool_results(results, SUBMIT_NOW if steps >= cap else None)

        edits_raw = args.get("edits") or []
        edits = [Edit(str(e.get("path", "")), str(e.get("search", "")), str(e.get("replace", "")))
                 for e in edits_raw if isinstance(e, dict)]
        write_json(it_dir / "edits.json", {"rationale": args.get("rationale"), "edits": edits_raw,
                                           "tool_calls": tool_log, "llm_steps": steps,
                                           "submitted": submit_id is not None})
        if not edits:
            apply_msgs = ["No edits were submitted."]
            apply_ok = False
        else:
            apply = ws.apply_edits(edits)
            apply_msgs = apply.messages
            apply_ok = apply.ok
        items, meta = build_and_feedback(pc, ws, it_dir, sources, i, cfg.repair.feedback_max_chars, apply_ok,
                                         test_edit_policy(cfg.repair.prompt_version))
        if not apply_ok:
            apply_msgs = apply_msgs + ["The patch was NOT applied (all edits of an iteration are applied or none)."]
        text = render_feedback(i, apply_msgs, items, meta["ignored_test_edits"])
        write_text_atomic(it_dir / "feedback.md", text)
        write_json(it_dir / "feedback.json", {"items": [i_.__dict__ for i_ in items], "apply_ok": apply_ok,
                                              "apply_messages": apply_msgs, **meta})
        write_text_atomic(it_dir / "patch.diff", ws.diff())
        passed = apply_ok and all(x.passed for x in items)
        rec = {"iteration": i, "apply_ok": apply_ok, "passed": passed, "seconds": round(time.time() - t0, 1),
               "feedback": {x.source: x.passed for x in items}, "llm_steps": steps}
        write_json(it_dir / "timing.json", rec)
        res.iteration_records.append(rec)
        res.iterations = i
        # feedback goes back as the submit_patch tool result (or as text if no patch was submitted)
        if submit_id is not None:
            conv.add_tool_results(pending + [(submit_id, text, False)])
        else:
            conv.add_tool_results(pending, text)
        logger.info(f"  iteration {i}: apply_ok={apply_ok} feedback={rec['feedback']} ({rec['seconds']} s)")
        if passed:
            res.stop_reason, res.all_passed = "all_feedback_passed", True
            break
    else:
        res.stop_reason = "max_iterations"
    write_json(sp.root / "conversation.json", {"system": system, "messages": conv.to_json()})
    return res


def repair_sample(cfg: Config, env: DockerEnv, llm: BaseLLM, s: BumpSample, sp: SamplePaths) -> dict:
    """Run the agent on one verified sample. Returns the repair record (merged into outcome.json later)."""
    verify = read_json(sp.verify / "verify.json") or {}
    breaking_log = (sp.verify / "breaking_compile.log").read_text()
    info = env.ensure_image(s.breaking_image)
    env.protected.add(s.breaking_image)
    workdir = info["workdir"]
    if sp.workspace.exists():
        shutil.rmtree(sp.workspace)
    if sp.iterations.exists():
        shutil.rmtree(sp.iterations)
    if sp.transcript.exists():
        sp.transcript.unlink()
    t0 = time.time()
    with ProjectContainer(env, s.breaking_image, workdir, m2_supplement=supplement_for(cfg, s.sample_id)) as pc:
        ws = pc.export_project(sp.workspace)
        ws.init_baseline()
        loop = run_loop(cfg, s, ws, pc, llm, sp, breaking_log)
        patch = ws.diff()
    write_text_atomic(sp.repair_patch, patch)
    rec = {
        **cfg.llm.tag(),
        "iterations": loop.iterations, "stop_reason": loop.stop_reason, "loop_all_passed": loop.all_passed,
        "iteration_records": loop.iteration_records, "llm_calls": loop.llm_calls,
        "input_tokens": loop.input_tokens, "output_tokens": loop.output_tokens, "cost_usd": round(loop.cost_usd, 6),
        "api_retries": loop.api_retries, "rate_limit_retries": loop.rate_limit_retries,
        "rejected_tool_calls": loop.rejected_tool_calls,
        "time_repair_s": round(time.time() - t0, 1), "time_verify_s": verify.get("seconds"),
        "breaking_image": info, "workdir": workdir,
        "prompt_version": cfg.repair.prompt_version, "test_edit_policy": test_edit_policy(cfg.repair.prompt_version),
    }
    write_json(sp.root / "repair.json", rec)
    return rec
