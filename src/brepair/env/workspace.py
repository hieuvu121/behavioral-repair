"""Host-side project copy with a git baseline (BUMP images contain no .git)."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

BASELINE_TAG = "brepair-baseline"


def _git(root: Path, *args: str, input: str | None = None, check: bool = True) -> str:
    r = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", *args], cwd=root,
                       capture_output=True, text=True, input=input)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()[:2000]}")
    return r.stdout


@dataclass
class Edit:
    path: str
    search: str
    replace: str


@dataclass
class ApplyResult:
    ok: bool
    messages: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)


def is_target_dir(p: Path) -> bool:
    return p.name == "target" and (p.parent / "pom.xml").exists()


def strip_build_outputs(root: Path) -> None:
    """Remove Maven target/ dirs (only those next to a pom.xml) and root reproduction logs."""
    for p in sorted(root.rglob("target"), key=lambda x: len(x.parts)):
        if p.is_dir() and is_target_dir(p):
            shutil.rmtree(p, ignore_errors=True)
    for log in root.glob("*.log"):
        log.unlink()


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()  # absolute: edit paths are resolved, so relative roots broke relative_to()

    # ----------------------------------------------------------- baseline
    def init_baseline(self, message: str = "breaking version (BUMP image)") -> None:
        if (self.root / ".git").exists():
            shutil.rmtree(self.root / ".git")
        _git(self.root, "init", "-q")
        _git(self.root, "config", "user.email", "brepair@localhost")
        _git(self.root, "config", "user.name", "brepair")
        # images may ship their own .gitignore; force-add everything so the baseline is the full tree
        _git(self.root, "add", "-A", "-f")
        _git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        _git(self.root, "tag", "-f", BASELINE_TAG)

    @property
    def has_baseline(self) -> bool:
        return (self.root / ".git").exists() and bool(_git(self.root, "tag", "-l", BASELINE_TAG).strip())

    # ----------------------------------------------------------- paths
    def resolve(self, rel: str) -> Path:
        p = (self.root / rel.lstrip("/")).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError(f"path outside workspace: {rel}")
        if ".git" in p.relative_to(self.root.resolve()).parts:
            raise ValueError("access to .git is not allowed")
        return p

    def to_rel(self, container_path: str, container_root: str) -> str:
        cr = container_root.rstrip("/") + "/"
        return container_path[len(cr):] if container_path.startswith(cr) else container_path

    # ----------------------------------------------------------- edits
    def apply_edits(self, edits: list[Edit]) -> ApplyResult:
        """All-or-nothing search/replace edits. Empty `search` creates a new file (must not exist)."""
        res = ApplyResult(ok=True)
        new_content: dict[Path, str] = {}
        for i, e in enumerate(edits, 1):
            try:
                p = self.resolve(e.path)
            except ValueError as ex:
                res.ok = False
                res.messages.append(f"edit {i}: {ex}")
                continue
            cur = new_content.get(p)
            if cur is None:
                cur = p.read_text(errors="replace") if p.exists() else None
            if e.search == "":
                if cur is not None and p not in new_content:
                    res.ok = False
                    res.messages.append(f"edit {i}: {e.path} exists; empty search is only for creating new files")
                    continue
                new_content[p] = e.replace
                res.messages.append(f"edit {i}: create {e.path}")
                continue
            if cur is None:
                res.ok = False
                res.messages.append(f"edit {i}: file not found: {e.path}")
                continue
            n = cur.count(e.search)
            if n != 1:
                res.ok = False
                res.messages.append(f"edit {i}: search text found {n} times in {e.path} (must be exactly once)")
                continue
            new_content[p] = cur.replace(e.search, e.replace, 1)
            res.messages.append(f"edit {i}: modified {e.path}")
        if not res.ok:
            return res
        for p, text in new_content.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            res.files.append(str(p.relative_to(self.root)))
        return res

    # ----------------------------------------------------------- diffs
    def diff(self) -> str:
        _git(self.root, "add", "-A", "-f")
        return _git(self.root, "diff", "--cached", "--no-color", "--no-ext-diff", BASELINE_TAG)

    def changed_files(self) -> list[str]:
        _git(self.root, "add", "-A", "-f")
        out = _git(self.root, "diff", "--cached", "--name-only", BASELINE_TAG)
        return [x for x in out.splitlines() if x]

    def baseline_text(self, rel: str) -> str | None:
        r = subprocess.run(["git", "show", f"{BASELINE_TAG}:{rel}"], cwd=self.root, capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else None

    def restore_from_baseline(self, rels: list[str]) -> list[str]:
        restored = []
        for rel in rels:
            base = self.baseline_text(rel)
            p = self.root / rel
            if base is None:
                if p.exists():
                    p.unlink()
                    restored.append(rel)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(base)
                restored.append(rel)
        return restored

    def reset(self) -> None:
        _git(self.root, "reset", "-q", "--hard", BASELINE_TAG)
        _git(self.root, "clean", "-q", "-fdx")

    def clone_to(self, dest: Path) -> Workspace:
        """Fresh copy of the baseline (with git history) at dest."""
        if dest.exists():
            shutil.rmtree(dest)
        subprocess.run(["git", "clone", "-q", str(self.root), str(dest)], check=True, capture_output=True)
        ws = Workspace(dest)
        _git(dest, "config", "user.email", "brepair@localhost")
        _git(dest, "config", "user.name", "brepair")
        _git(dest, "fetch", "-q", "origin", f"refs/tags/{BASELINE_TAG}:refs/tags/{BASELINE_TAG}")
        _git(dest, "checkout", "-q", BASELINE_TAG)
        return ws

    def apply_patch(self, patch: str) -> None:
        if patch.strip():
            _git(self.root, "apply", "--whitespace=nowarn", "-", input=patch)
