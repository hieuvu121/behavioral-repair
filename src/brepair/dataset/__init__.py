"""Load and filter BUMP metadata."""

from __future__ import annotations

import json
import random
from pathlib import Path

from pydantic import BaseModel


class DependencyUpdate(BaseModel):
    group_id: str
    artifact_id: str
    previous_version: str
    new_version: str
    update_type: str
    scope: str | None = None


class BumpSample(BaseModel):
    sample_id: str  # = breakingCommit
    project: str
    organisation: str
    url: str
    dependency: DependencyUpdate
    failure_category: str
    java_version: str
    pre_image: str
    breaking_image: str
    dev_fix_path: str | None = None
    has_api_diff: bool = False

    @property
    def github_slug(self) -> str:
        return f"{self.organisation}/{self.project}"


def _image(cmd: str) -> str:
    # "docker run ghcr.io/chains-project/breaking-updates:<id>-pre"
    return cmd.split()[-1]


def load_bump(root: Path) -> list[BumpSample]:
    root = Path(root)
    api = root / "RQData" / "japicmp-revapi-analysis-results.json"
    api_ids = set(json.loads(api.read_text())) if api.exists() else set()
    out = []
    for f in sorted((root / "data" / "benchmark").glob("*.json")):
        d = json.loads(f.read_text())
        dep = d["updatedDependency"]
        sid = d["breakingCommit"]
        fix = root / "fixes" / f"{sid}.patch"
        out.append(BumpSample(
            sample_id=sid,
            project=d["project"],
            organisation=d["projectOrganisation"],
            url=d["url"],
            dependency=DependencyUpdate(
                group_id=dep["dependencyGroupID"], artifact_id=dep["dependencyArtifactID"],
                previous_version=dep["previousVersion"], new_version=dep["newVersion"],
                update_type=dep.get("versionUpdateType", "unknown"), scope=dep.get("dependencyScope"),
            ),
            failure_category=d["failureCategory"],
            java_version=str(d["javaVersionUsedForReproduction"]),
            pre_image=_image(d["preCommitReproductionCommand"]),
            breaking_image=_image(d["breakingUpdateReproductionCommand"]),
            dev_fix_path=str(fix) if fix.exists() else None,
            has_api_diff=sid in api_ids,
        ))
    return out


def api_diff(root: Path, sample_id: str) -> dict | None:
    p = Path(root) / "RQData" / "japicmp-revapi-analysis-results.json"
    if not p.exists():
        return None
    return json.loads(p.read_text()).get(sample_id)


def filter_samples(samples: list[BumpSample], categories: list[str], update_types: list[str] | None,
                   exclude_ids: list[str]) -> list[BumpSample]:
    ex = set(exclude_ids)
    return [
        s for s in samples
        if s.failure_category in categories
        and (update_types is None or s.dependency.update_type in update_types)
        and s.sample_id not in ex
    ]


def candidate_order(samples: list[BumpSample], seed: int, prefer_dev_fix: bool,
                    include_ids: list[str] | None = None) -> list[BumpSample]:
    """Deterministic order: explicit includes, then (optionally) dev-fix samples, then the rest; each shuffled by seed."""
    by_id = {s.sample_id: s for s in samples}
    first = [by_id[i] for i in (include_ids or []) if i in by_id]
    taken = {s.sample_id for s in first}
    rest = sorted((s for s in samples if s.sample_id not in taken), key=lambda s: s.sample_id)
    rng = random.Random(seed)
    if prefer_dev_fix:
        fix = [s for s in rest if s.dev_fix_path]
        nofix = [s for s in rest if not s.dev_fix_path]
        rng.shuffle(fix)
        rng.shuffle(nofix)
        return first + fix + nofix
    rng.shuffle(rest)
    return first + rest
