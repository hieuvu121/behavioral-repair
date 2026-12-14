"""Reproducible sample selection with on-machine verification of every candidate."""

from __future__ import annotations

import shlex
import tarfile
import time
from collections import Counter
from pathlib import Path

import requests
from loguru import logger

from brepair.config import Config
from brepair.dataset import BumpSample, candidate_order, filter_samples, load_bump
from brepair.env import ProjectContainer, m2, test_count, tests_passed
from brepair.env.docker_env import DockerEnv
from brepair.store import RunPaths, now_iso, read_json, save_status, write_json

M2 = "/root/.m2/repository"


def extract_library_jars(pc: ProjectContainer, sample: BumpSample, version: str, dest: Path) -> list[str]:
    """Copy the updated dependency's jars (same groupId, given version) out of the image's local repo."""
    dep = sample.dependency
    gpath = f"{M2}/{dep.group_id.replace('.', '/')}"
    script = (
        f"rm -f /tmp/libs.tar; files=$(find {shlex.quote(gpath)} -path '*/{version}/*.jar' 2>/dev/null "
        f"| grep -v -e '-sources.jar' -e '-javadoc.jar'); "
        f"if [ -z \"$files\" ]; then files=$(find {M2} -name '{dep.artifact_id}-{version}*.jar' 2>/dev/null "
        f"| grep -v -e '-sources.jar' -e '-javadoc.jar'); fi; "
        f"if [ -n \"$files\" ]; then tar -cf /tmp/libs.tar $files; fi; echo \"$files\""
    )
    r = pc.env.exec(pc.container, script, timeout_s=pc.env.cfg.timeouts_s.get("tool", 120))
    tar_path = pc.env.export_file(pc.container, "/tmp/libs.tar", dest / "libs.tar")
    if tar_path is None:
        return []
    with tarfile.open(tar_path) as tar:
        names = []
        for m in tar.getmembers():
            if m.isfile():
                m.name = Path(m.name).name
                names.append(m.name)
                tar.extract(m, dest, filter="data")
    tar_path.unlink()
    logger.debug(f"jars for {version}: {r.output.strip()[:300]}")
    return sorted(names)


def github_test_files(sample: BumpSample, cache_root: Path) -> int | None:
    """Fallback only (A8): count test sources in the GitHub tree at the breaking commit."""
    cache = cache_root / "github_tests" / f"{sample.sample_id}.json"
    hit = read_json(cache)
    if hit is not None:
        return hit.get("test_files")
    url = f"https://api.github.com/repos/{sample.github_slug}/git/trees/{sample.sample_id}?recursive=1"
    try:
        r = requests.get(url, timeout=30, headers={"Accept": "application/vnd.github+json"})
        if r.status_code != 200:
            return None
        n = sum(1 for t in r.json().get("tree", []) if "/src/test/" in "/" + t["path"] and t["path"].endswith(".java"))
    except requests.RequestException:
        return None
    write_json(cache, {"test_files": n, "at": now_iso()})
    return n


def dev_fix_check(pc: ProjectContainer, sample: BumpSample, out: Path) -> dict:
    """A24: does the developer's fix build and pass the tests in our environment? Validates the environment
    (offline repo + supplement) for this sample; a failing dev fix rejects the sample (dev_fix_fails_in_env)."""
    import shutil

    t0 = time.time()
    tmp = out / "devfix_ws"
    try:
        ws = pc.export_project(tmp)
        ws.init_baseline()
        try:
            ws.apply_patch(Path(sample.dev_fix_path).read_text())
        except Exception as e:
            return {"applied": False, "error": f"{type(e).__name__}: {e}"[:300]}
        pc.sync(ws)
        b = pc.full(out / "devfix_full.log", out / "devfix_surefire")
        n = test_count(b)
        return {"applied": True, "build_ok": b.ok, "compile_failed": b.info.compile_failed,
                "offline_problem": b.info.offline_problem, "tests_executed": n, "tests_passed": tests_passed(b),
                "failed_tests": [f"{c.classname}.{c.name}" for c in b.report.failed] if b.report else [],
                "seconds": round(time.time() - t0, 1)}
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def dev_fix_ok(dfc: dict) -> bool:
    """Developer fix applies, builds, runs at least one test and passes all of them."""
    return bool(dfc.get("applied") and dfc.get("build_ok") and dfc.get("tests_passed") and (dfc.get("tests_executed") or 0) > 0)


def verify_sample(cfg: Config, env: DockerEnv, sample: BumpSample, out: Path) -> dict:
    """Run the pre image `pre_passes_required` times and the breaking image once; decide accept/reject."""
    res: dict = {"sample_id": sample.sample_id, "started": now_iso(), "pre_runs": [], "accepted": False,
                 "reason": None}
    t0 = time.time()
    try:
        pre_info = env.ensure_image(sample.pre_image)
        res["pre_image"] = pre_info
        env.protected.add(sample.pre_image)
        workdir = pre_info["workdir"]
        with ProjectContainer(env, sample.pre_image, workdir) as pc:
            for k in range(1, cfg.selection.pre_passes_required + 1):
                b = pc.full(out / f"pre_run{k}.log", out / f"pre_run{k}_surefire")
                n = test_count(b)
                run = b.to_dict() | {"tests_executed": n, "passed": tests_passed(b)}
                res["pre_runs"].append(run)
                if b.timed_out:
                    res["reason"] = f"pre_timeout(run {k})"
                elif b.info.offline_problem:
                    res["reason"] = f"pre_offline_failure(run {k}): {b.info.offline_problem}"
                elif not tests_passed(b):
                    res["reason"] = f"pre_failed(run {k})"
                elif n is None or n < cfg.selection.min_tests:
                    res["reason"] = f"pre_too_few_tests({n})"
                    if n is None and cfg.selection.github_fallback:
                        res["github_test_files"] = github_test_files(sample, cfg.cache_root)
                if res["reason"]:
                    break
            if not res["reason"]:
                res["old_jars"] = extract_library_jars(pc, sample, sample.dependency.previous_version,
                                                       out.parent / "libs" / "old")
                if cfg.env.m2_supplement:
                    res["m2_pre_export"] = m2.export_pre_repo(pc, cfg.cache_root, sample.sample_id)
        if res["reason"]:
            return res

        br_info = env.ensure_image(sample.breaking_image)
        res["breaking_image"] = br_info
        env.protected.add(sample.breaking_image)
        with ProjectContainer(env, sample.breaking_image, br_info["workdir"]) as pc:
            if cfg.env.m2_supplement:  # A23: same environment as repair/evaluation
                res["m2_supplement"] = m2.build_supplement(pc, cfg.cache_root, sample.sample_id)
                m2.apply_supplement(env, pc.container, m2.supplement_path(cfg.cache_root, sample.sample_id))
            b = pc.compile(out / "breaking_compile.log")
            res["breaking"] = b.to_dict()
            if b.timed_out:
                res["reason"] = "breaking_timeout"
            elif b.info.offline_problem and not b.info.compile_errors:
                res["reason"] = f"breaking_offline_failure: {b.info.offline_problem}"
            elif b.info.jdk_mismatch:
                res["reason"] = f"jdk_mismatch: {b.info.jdk_mismatch}"
            elif b.ok:
                res["reason"] = "breaking_compiles"
            elif not b.info.compile_failed:
                res["reason"] = "breaking_fails_not_at_compile"
            else:
                res["new_jars"] = extract_library_jars(pc, sample, sample.dependency.new_version,
                                                       out.parent / "libs" / "new")
                res["env_check"] = "environment_unverified"  # no developer fix to validate the environment with
                if cfg.env.dev_fix_check and sample.dev_fix_path:
                    dfc = dev_fix_check(pc, sample, out)
                    res["dev_fix_check"] = dfc
                    if not dev_fix_ok(dfc):  # filter: the environment cannot reproduce the developer's own fix
                        res["env_check"] = "dev_fix_fails"
                        res["reason"] = "dev_fix_fails_in_env"
                        return res
                    res["env_check"] = "dev_fix_passes"
                res["accepted"] = True
                res["reason"] = "accepted"
        return res
    except Exception as e:  # never drop a candidate silently
        logger.exception(f"verify {sample.sample_id} crashed")
        res["reason"] = f"verify_error: {type(e).__name__}: {e}"[:500]
        return res
    finally:
        res["seconds"] = round(time.time() - t0, 1)
        res["finished"] = now_iso()
        env.protected.discard(sample.pre_image)
        if not cfg.env.keep_images:
            env.remove_image(sample.pre_image)  # RQ1 never needs the pre image after verification
            if not res.get("accepted"):
                env.remove_image(sample.breaking_image)
        if not res.get("accepted"):
            env.protected.discard(sample.breaking_image)


def select(cfg: Config, env: DockerEnv, rp: RunPaths) -> dict:
    samples = load_bump(cfg.bump_root)
    pool = filter_samples(samples, cfg.selection.failure_categories, cfg.selection.update_types,
                          cfg.selection.exclude_ids)
    order = candidate_order(pool, cfg.seed, cfg.selection.prefer_dev_fix, cfg.selection.include_ids)
    sel = read_json(rp.selection) or {}
    decisions: dict[str, dict] = {c["sample_id"]: c for c in sel.get("candidates", [])}
    accepted = [c["sample_id"] for c in sel.get("candidates", []) if c["decision"] == "accepted"]

    for s in order[: cfg.selection.max_candidates]:
        if len(accepted) >= cfg.selection.n:
            break
        if s.sample_id in decisions:
            continue
        sp = rp.sample(s.sample_id)
        write_json(sp.sample, s)
        logger.info(f"verifying candidate {s.sample_id} ({s.project}, {s.dependency.artifact_id} "
                    f"{s.dependency.previous_version}->{s.dependency.new_version})")
        res = verify_sample(cfg, env, s, sp.verify)
        write_json(sp.verify / "verify.json", res)
        decision = "accepted" if res["accepted"] else "rejected"
        decisions[s.sample_id] = {"sample_id": s.sample_id, "project": s.project, "decision": decision,
                                  "reason": res["reason"], "seconds": res.get("seconds"),
                                  "has_dev_fix": bool(s.dev_fix_path), "env_check": res.get("env_check")}
        save_status(sp, "verified" if res["accepted"] else None, "done" if res["accepted"] else "not_run",
                    None if res["accepted"] else f"rejected: {res['reason']}", None)
        if res["accepted"]:
            accepted.append(s.sample_id)
        _write_selection(cfg, rp, pool, order, decisions, accepted)
        logger.info(f"  -> {decision}: {res['reason']} ({res.get('seconds')} s)")
    return _write_selection(cfg, rp, pool, order, decisions, accepted)


def _write_selection(cfg, rp, pool, order, decisions, accepted) -> dict:
    cands = [decisions[s.sample_id] for s in order if s.sample_id in decisions]
    reasons = Counter((c["reason"] or "").split(":")[0].split("(")[0] for c in cands if c["decision"] == "rejected")
    sel = {
        "name": cfg.selection.name, "seed": cfg.seed, "n_requested": cfg.selection.n,
        "criteria": cfg.selection.model_dump(), "pool_size": len(pool),
        "order": [s.sample_id for s in order], "candidates": cands, "accepted": accepted,
        "rejected_by_reason": dict(reasons), "updated": now_iso(),
    }
    write_json(rp.selection, sel)
    return sel
