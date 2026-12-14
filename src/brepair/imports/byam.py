"""Reader for Byam's replication package (chains-project/bacardi): one record per sample x model x prompt.

Layout (A27): results/results_<prompt>/<model>/result_repair_<model>.json holds the outcome per BUMP sample
(attempts[-1].failureCategory); the repair is in <sample>/patches/patch<k>/: files/prefix_Files.txt lists the
client files Byam asked the model to rewrite (container paths "/<project dir>/<rel path>"), responses/ holds the
model's full rewritten file per target (<File>.java_response.txt = extracted code, *_model_response.txt = raw
reply with a fenced block), original/ the file Byam started from, output.log Byam's own build log.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

PAPER = "Byam (Reyes et al., EMSE 2026, doi:10.1007/s10664-026-10835-1)"
FENCE = re.compile(r"```[a-zA-Z]*\n(.*?)\n?```", re.S)


@dataclass
class ExternalRepair:
    source: str
    paper: str
    sample_id: str
    model: str
    prompt: str
    paper_outcome: str  # the paper's own failureCategory (BUILD_SUCCESS = mvn test passed)
    record_dir: Path
    files: dict[str, str] = field(default_factory=dict)  # path relative to the project root -> new content
    originals: dict[str, str] = field(default_factory=dict)  # the paper's original file, when published
    problems: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.source}__{self.prompt}__{self.model}"

    def meta(self) -> dict:
        return {"source": self.source, "paper": self.paper, "model": self.model, "prompt": self.prompt,
                "paper_outcome": self.paper_outcome, "paper_record_dir": str(self.record_dir),
                "files": sorted(self.files), "problems": self.problems}


def _rel(container_path: str) -> str:
    """'/pay-adminusers/src/test/X.java' -> 'src/test/X.java' (first component = project dir in the image)."""
    parts = container_path.strip().lstrip("/").split("/", 1)
    return parts[1] if len(parts) == 2 else parts[0]


def _response_text(resp_dir: Path, name: str) -> str | None:
    clean = resp_dir / f"{name}_response.txt"
    if clean.exists():
        return clean.read_text(errors="replace")
    raw = resp_dir / f"{name}_model_response.txt"
    if not raw.exists():
        return None
    text = raw.read_text(errors="replace")
    blocks = FENCE.findall(text)
    return max(blocks, key=len) if blocks else text


def iter_records(root: Path, outcomes: list[str], prompts: list[str] | None = None,
                 models: list[str] | None = None, sample_ids: set[str] | None = None) -> Iterator[ExternalRepair]:
    for f in sorted(Path(root).glob("results/results_*/*/result_repair_*.json")):
        prompt = f.parts[-3].removeprefix("results_")
        model = f.parts[-2]
        if (prompts and prompt not in prompts) or (models and model not in models):
            continue
        for sid, rec in json.loads(f.read_text()).items():
            if sample_ids is not None and sid not in sample_ids:
                continue
            att = (rec.get("attempts") or [{}])[-1]
            cat = att.get("failureCategory")
            if cat not in outcomes:
                continue
            yield load_record(f.parent / sid / "patches" / f"patch{att.get('index', 1)}", sid, model, prompt, cat)


def load_record(d: Path, sid: str, model: str, prompt: str, outcome: str) -> ExternalRepair:
    r = ExternalRepair("byam", PAPER, sid, model, prompt, outcome, d)
    lst = d / "files" / "prefix_Files.txt"
    targets = [x.strip() for x in lst.read_text().splitlines() if x.strip()] if lst.exists() else []
    if not targets:
        r.problems.append("no prefix_Files.txt targets")
    resp_dir = d / "responses"
    names = sorted({p.name.removesuffix("_model_response.txt") for p in resp_dir.glob("*_model_response.txt")}
                   | {p.name.removesuffix("_response.txt") for p in resp_dir.glob("*_response.txt")
                      if not p.name.endswith("_model_response.txt")}) if resp_dir.exists() else []
    for name in names:
        match = [t for t in targets if Path(t).name == name]
        if len(match) != 1:
            r.problems.append(f"{name}: {len(match)} target paths match")
            continue
        text = _response_text(resp_dir, name)
        if text is None:
            r.problems.append(f"{name}: no response text")
            continue
        rel = _rel(match[0])
        r.files[rel] = text
        orig = d / "original" / name
        if orig.exists():
            r.originals[rel] = orig.read_text(errors="replace")
    if not names:
        r.problems.append("no responses")
    return r
