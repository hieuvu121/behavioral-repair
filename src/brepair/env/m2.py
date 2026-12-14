"""Environment fix (a), A23: complete the breaking image's offline Maven repository with the pre image's artifacts.

BUMP built each breaking image only up to the first failing module, so modules after it (e.g. license-maven-plugin-git)
never had their dependencies downloaded. Offline, even a correct repair then cannot build the full reactor. The pre image
built every module, so its local repository has those artifacts. We add every file the breaking repository lacks
(never overwrite), so the updated dependency stays at its new version; a downgrade is still caught by DEP_VERSION_CHANGED.
"""

from __future__ import annotations

import hashlib
import tarfile
import time
from pathlib import Path

from loguru import logger

from brepair.store import now_iso, write_json

M2 = "/root/.m2/repository"
# resolver bookkeeping, not artifacts: copying "last tried" markers would carry over the pre image's failures
_SKIP_SUFFIXES = (".lastUpdated", "resolver-status.properties")
_LIST_CMD = (f"cd {M2} && find . -type f | grep -v -e '\\.lastUpdated$' -e 'resolver-status\\.properties$' "
             f"| sed 's|^\\./||' | sort")


def supplement_dir(cache_root: Path, sample_id: str) -> Path:
    return Path(cache_root) / "m2" / sample_id


def supplement_path(cache_root: Path, sample_id: str) -> Path:
    return supplement_dir(cache_root, sample_id) / "supplement.tar"


def list_repo(pc) -> set[str]:
    r = pc.env.exec(pc.container, _LIST_CMD, timeout_s=pc.env.cfg.timeouts_s.get("tool", 120) * 3)
    if r.exit_code != 0:
        raise RuntimeError(f"listing {M2} failed: {r.output[-500:]}")
    return {ln.strip() for ln in r.output.splitlines() if ln.strip()}


def export_pre_repo(pc, cache_root: Path, sample_id: str) -> dict:
    """Pre container: tar its whole local repository to the host cache (temporary, deleted after the delta)."""
    t0 = time.time()
    d = supplement_dir(cache_root, sample_id)
    d.mkdir(parents=True, exist_ok=True)
    files = list_repo(pc)
    pc.env.put_file(pc.container, ("\n".join(sorted(files)) + "\n").encode(), "/tmp", "pre_m2_files.txt")
    r = pc.env.exec(pc.container, f"cd {M2} && tar -cf /tmp/pre_m2.tar -T /tmp/pre_m2_files.txt",
                    timeout_s=pc.env.cfg.timeouts_s.get("tool", 120) * 5)
    if r.exit_code != 0:
        raise RuntimeError(f"tar of pre repository failed: {r.output[-500:]}")
    out = pc.env.export_file(pc.container, "/tmp/pre_m2.tar", d / "pre_m2.tar")
    if out is None:
        raise RuntimeError("could not export the pre repository tar")
    return {"pre_files": len(files), "pre_tar_bytes": out.stat().st_size, "seconds": round(time.time() - t0, 1)}


def build_supplement(pc_breaking, cache_root: Path, sample_id: str) -> dict:
    """Breaking container: write supplement.tar = pre files the breaking repository lacks; drop the full pre tar."""
    d = supplement_dir(cache_root, sample_id)
    pre_tar = d / "pre_m2.tar"
    if not pre_tar.exists():
        raise RuntimeError(f"{pre_tar} missing: verify the pre image first")
    have = list_repo(pc_breaking)
    out = supplement_path(cache_root, sample_id)
    added, nbytes = [], 0
    with tarfile.open(pre_tar) as src, tarfile.open(out, "w") as dst:
        for m in src:
            name = m.name[2:] if m.name.startswith("./") else m.name
            if not m.isfile() or name in have or name.endswith(_SKIP_SUFFIXES):
                continue
            f = src.extractfile(m)
            m.name = name
            dst.addfile(m, f)
            added.append(name)
            nbytes += m.size
    pre_tar.unlink()
    sha = hashlib.sha256(out.read_bytes()).hexdigest()
    artifacts = sorted({"/".join(p.split("/")[:-1]) for p in added})  # group/artifact/version folders
    meta = {"sample_id": sample_id, "created": now_iso(), "breaking_files": len(have), "added_files": len(added),
            "added_bytes": nbytes, "added_artifact_versions": len(artifacts), "sha256": sha, "path": str(out)}
    write_json(d / "supplement.json", meta | {"artifact_versions": artifacts})
    logger.info(f"m2 supplement for {sample_id[:10]}: +{len(added)} files ({nbytes / 1e6:.1f} MB) "
                f"in {len(artifacts)} artifact versions")
    return meta


def apply_supplement(env, container, tar_path: Path) -> None:
    """Add the supplement to a breaking container's repository (files it already has are never in the tar)."""
    container.put_archive(M2, Path(tar_path).read_bytes())


def supplement_for(cfg, sample_id: str) -> Path | None:
    """Path to use for this sample's breaking containers, or None when the fix is disabled."""
    if not cfg.env.m2_supplement:
        return None
    p = supplement_path(cfg.cache_root, sample_id)
    if not p.exists():
        raise RuntimeError(f"no m2 supplement for {sample_id} (env.m2_supplement is on): re-run `brepair select`")
    return p
