"""Pluggable feedback sources. The rendered text is exactly what the agent sees (the RQ3 variable)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from brepair.env import BuildResult
from brepair.env.maven import CompileError
from brepair.env.workspace import Workspace


@dataclass
class IterationContext:
    iteration: int
    workspace: Workspace
    container_root: str
    compile: BuildResult | None
    test: BuildResult | None
    ignored_test_edits: list[str] = field(default_factory=list)
    max_chars: int = 6000


@dataclass
class FeedbackItem:
    source: str
    passed: bool
    text: str
    data: dict = field(default_factory=dict)


class FeedbackSource(Protocol):
    name: str

    def collect(self, ictx: IterationContext) -> FeedbackItem: ...


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 80] + f"\n... [truncated {len(text) - max_chars + 80} chars]"


def render_compile_errors(errors: list[CompileError], ws: Workspace, container_root: str, max_chars: int,
                          context: int = 2) -> str:
    """Deterministic rendering: grouped by file, with ±context source lines."""
    parts = []
    by_file: dict[str, list[CompileError]] = {}
    for e in errors:
        by_file.setdefault(ws.to_rel(e.file, container_root), []).append(e)
    for rel, errs in by_file.items():
        parts.append(f"### {rel}")
        try:
            lines = ws.resolve(rel).read_text(errors="replace").splitlines()
        except Exception:
            lines = []
        for e in errs:
            parts.append(f"- line {e.line}, col {e.col}: {e.message}")
            for d in e.details:
                parts.append(f"    {d}")
            if lines:
                lo, hi = max(1, e.line - context), min(len(lines), e.line + context)
                snippet = "\n".join(f"{'>' if i == e.line else ' '}{i:5d} | {lines[i - 1]}" for i in range(lo, hi + 1))
                parts.append("```java\n" + snippet + "\n```")
    return _truncate("\n".join(parts), max_chars)


class CompileFeedback:
    name = "compile"

    def collect(self, ictx: IterationContext) -> FeedbackItem:
        c = ictx.compile
        if c is None:
            return FeedbackItem(self.name, False, "The patch could not be applied, so nothing was compiled.")
        if c.ok:
            return FeedbackItem(self.name, True, "Compilation succeeded (main and test code).",
                                {"seconds": round(c.seconds, 1)})
        if c.timed_out:
            return FeedbackItem(self.name, False, "Compilation timed out.", {"timed_out": True})
        errs = c.info.compile_errors
        if errs:
            body = render_compile_errors(errs, ictx.workspace, ictx.container_root, ictx.max_chars)
            text = f"Compilation FAILED with {len(errs)} error(s):\n\n{body}"
        else:
            from brepair.env.maven import failure_tail
            text = "Compilation FAILED (no javac errors parsed). Maven errors:\n```\n" + _truncate(
                failure_tail(open(c.log_path).read()) if c.log_path else "", ictx.max_chars) + "\n```"
        return FeedbackItem(self.name, False, text, {"n_errors": len(errs)})


class TestFeedback:
    name = "test"

    def collect(self, ictx: IterationContext) -> FeedbackItem:
        t = ictx.test
        if t is None:
            return FeedbackItem(self.name, False, "Tests were not run because compilation failed.", {"run": False})
        rep = t.report
        total = rep.total if rep else (t.info.tests_run or 0)
        if t.timed_out:
            return FeedbackItem(self.name, False, "Test run timed out.", {"timed_out": True})
        failed = rep.failed if rep else []
        if t.ok and not failed:
            return FeedbackItem(self.name, True, f"All tests passed ({total} tests).", {"total": total})
        lines = [f"Tests FAILED: {len(failed)} of {total} failed or errored."]
        for c in failed[:15]:
            lines.append(f"\n- {c.classname}.{c.name} [{c.status}] {c.type or ''}: {(c.message or '').strip()[:500]}")
            if c.trace:
                frames = [x.strip() for x in c.trace.splitlines()[1:] if x.strip().startswith("at ")]
                keep = [f for f in frames if not f.startswith(("at org.junit", "at java.", "at jdk.", "at sun.",
                                                               "at org.apache.maven"))][:8]
                if keep:
                    lines.append("    " + "\n    ".join(keep))
        if not failed:
            from brepair.env.maven import failure_tail
            lines.append("Maven reported a failure without failing test cases:\n```\n"
                         + failure_tail(open(t.log_path).read()) + "\n```")
        if len(failed) > 15:
            lines.append(f"\n... and {len(failed) - 15} more failing tests")
        return FeedbackItem(self.name, False, _truncate("\n".join(lines), ictx.max_chars),
                            {"total": total, "failed": len(failed)})


class SnapshotFeedback:
    """RQ3 placeholder: wired into the loop, returns no information until RQ2 provides a capturer."""

    name = "snapshot"

    def collect(self, ictx: IterationContext) -> FeedbackItem:
        return FeedbackItem(self.name, True, "", {"stub": True})


REGISTRY: dict[str, type] = {"compile": CompileFeedback, "test": TestFeedback, "snapshot": SnapshotFeedback}


def build_sources(names: list[str]) -> list[FeedbackSource]:
    unknown = [n for n in names if n not in REGISTRY]
    if unknown:
        raise ValueError(f"unknown feedback sources: {unknown}; known: {sorted(REGISTRY)}")
    return [REGISTRY[n]() for n in names]


def render_feedback(iteration: int, apply_messages: list[str], items: list[FeedbackItem],
                    ignored_test_edits: list[str]) -> str:
    out = [f"# Results of iteration {iteration}"]
    if apply_messages:
        out.append("Patch application:\n" + "\n".join(f"- {m}" for m in apply_messages))
    if ignored_test_edits:
        out.append("Note: changes to these test files were NOT used by the build (tests are fixed): "
                   + ", ".join(ignored_test_edits))
    for it in items:
        if it.text:
            out.append(f"## {it.source}\n{it.text}")
    if all(i.passed for i in items) and items:
        out.append("All checks passed.")
    else:
        out.append("Please fix the remaining problems and call submit_patch again.")
    return "\n\n".join(out)
