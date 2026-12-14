"""Read-only exploration tools for the agent + the submit_patch tool schema."""

from __future__ import annotations

import fnmatch
import json
import re
import shlex
import zipfile
from pathlib import Path

from brepair.env import ProjectContainer
from brepair.env.workspace import Workspace

LIB_DIR_IN_CONTAINER = "/tmp/brepair-libs"

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a text file of the project (path relative to the project root). Lines are numbered.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "description": "1-based, default 1"},
            "end_line": {"type": "integer", "description": "inclusive, default start_line+399"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "list_dir",
        "description": "List files and directories under a project path (default: project root).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "depth": {"type": "integer", "description": "default 2, max 4"}}}}},
    {"type": "function", "function": {
        "name": "search",
        "description": "Search project files with a Python regular expression. Returns path:line: text.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"},
            "glob": {"type": "string", "description": "file glob, default **/*.java"}},
            "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "list_library_classes",
        "description": "List classes in the OLD or NEW version of the updated library whose name matches a substring.",
        "parameters": {"type": "object", "properties": {
            "version": {"type": "string", "enum": ["old", "new"]},
            "contains": {"type": "string", "description": "substring of the fully qualified class name"}},
            "required": ["version", "contains"]}}},
    {"type": "function", "function": {
        "name": "library_api",
        "description": "Show the public API (javap -public) of a class in the OLD or NEW version of the updated library.",
        "parameters": {"type": "object", "properties": {
            "version": {"type": "string", "enum": ["old", "new"]},
            "class_name": {"type": "string", "description": "fully qualified, e.g. org.example.Foo or org.example.Foo$Inner"}},
            "required": ["version", "class_name"]}}},
    {"type": "function", "function": {
        "name": "submit_patch",
        "description": "Submit search/replace edits; ends this iteration. The project is then compiled and tested.",
        "parameters": {"type": "object", "properties": {
            "edits": {"type": "array", "items": {"type": "object", "properties": {
                "path": {"type": "string"},
                "search": {"type": "string", "description": "exact text occurring once in the current file; empty = create file"},
                "replace": {"type": "string"}}, "required": ["path", "search", "replace"]}},
            "rationale": {"type": "string", "description": "short explanation of the change"}},
            "required": ["edits", "rationale"]}}},
]


def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 60] + f"\n... [truncated, {len(s)} chars total]"


class RepairTools:
    def __init__(self, ws: Workspace, pc: ProjectContainer | None, libs_root: Path, max_chars: int):
        self.ws = ws
        self.pc = pc
        self.libs_root = libs_root
        self.max_chars = max_chars

    def jars(self, version: str) -> list[Path]:
        return sorted((self.libs_root / version).glob("*.jar"))

    def install_libs(self) -> None:
        """Copy OLD/NEW jars into the container so javap can read them."""
        if self.pc is None:
            return
        self.pc.env.exec(self.pc.container, f"mkdir -p {LIB_DIR_IN_CONTAINER}/old {LIB_DIR_IN_CONTAINER}/new", 60)
        for v in ("old", "new"):
            for j in self.jars(v):
                self.pc.env.put_file(self.pc.container, j.read_bytes(), f"{LIB_DIR_IN_CONTAINER}/{v}", j.name)

    # ------------------------------------------------------------------ dispatch
    def call(self, name: str, args_json: str) -> str:
        try:
            args = json.loads(args_json or "{}")
        except json.JSONDecodeError as e:
            return f"ERROR: arguments are not valid JSON: {e}"
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return f"ERROR: unknown tool {name}"
        try:
            return _truncate(fn(**args), self.max_chars)
        except TypeError as e:
            return f"ERROR: bad arguments for {name}: {e}"
        except Exception as e:
            return f"ERROR: {type(e).__name__}: {e}"

    # ------------------------------------------------------------------ tools
    def t_read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        p = self.ws.resolve(path)
        if not p.is_file():
            return f"ERROR: not a file: {path}"
        lines = p.read_text(errors="replace").splitlines()
        start = max(1, start_line)
        end = min(len(lines), end_line or start + 399)
        body = "\n".join(f"{i:5d} | {lines[i - 1]}" for i in range(start, end + 1))
        return f"{path} (lines {start}-{end} of {len(lines)})\n{body}"

    def t_list_dir(self, path: str = ".", depth: int = 2) -> str:
        base = self.ws.resolve(path)
        depth = max(1, min(depth, 4))
        out = []
        for p in sorted(base.rglob("*")):
            rel = p.relative_to(base)
            if ".git" in rel.parts or len(rel.parts) > depth:
                continue
            out.append(str(rel) + ("/" if p.is_dir() else ""))
            if len(out) >= 400:
                out.append("... (more entries omitted)")
                break
        return "\n".join(out) or "(empty)"

    def t_search(self, pattern: str, glob: str = "**/*.java") -> str:
        rx = re.compile(pattern)
        hits = []
        for p in sorted(self.ws.root.rglob("*")):
            rel = str(p.relative_to(self.ws.root))
            if not p.is_file() or rel.startswith(".git/") or not fnmatch.fnmatch(rel, glob) and not fnmatch.fnmatch(
                    "/" + rel, "/" + glob):
                continue
            try:
                for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{rel}:{i}: {line.strip()[:200]}")
                        if len(hits) >= 100:
                            return "\n".join(hits) + "\n... (more matches omitted)"
            except OSError:
                continue
        return "\n".join(hits) or "(no matches)"

    def t_list_library_classes(self, version: str, contains: str) -> str:
        if version not in ("old", "new"):
            return "ERROR: version must be old or new"
        out = []
        for j in self.jars(version):
            with zipfile.ZipFile(j) as z:
                for n in z.namelist():
                    if n.endswith(".class") and "module-info" not in n:
                        cls = n[:-6].replace("/", ".")
                        if contains.lower() in cls.lower():
                            out.append(f"{cls}    ({j.name})")
        if not out:
            return f"(no classes matching {contains!r} in {version} jars: {[j.name for j in self.jars(version)]})"
        return "\n".join(out[:300]) + ("\n... (more omitted)" if len(out) > 300 else "")

    def t_library_api(self, version: str, class_name: str) -> str:
        if self.pc is None:
            return "ERROR: no container available"
        if version not in ("old", "new"):
            return "ERROR: version must be old or new"
        cp = ":".join(f"{LIB_DIR_IN_CONTAINER}/{version}/{j.name}" for j in self.jars(version))
        if not cp:
            return f"ERROR: no {version} jars available"
        r = self.pc.env.exec(self.pc.container, f"javap -public -cp {shlex.quote(cp)} {shlex.quote(class_name)}",
                             timeout_s=self.pc.env.cfg.timeouts_s.get("tool", 120))
        return r.output.strip() or f"(javap exit {r.exit_code}, no output)"
