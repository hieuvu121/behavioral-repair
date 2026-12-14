"""High-level project container: sync a workspace in, compile, test, collect reports."""

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

from brepair.env import maven
from brepair.env.docker_env import DockerEnv, ExecResult
from brepair.env.maven import LogInfo, parse_log
from brepair.env.surefire import TestReport, collect, parse_reports
from brepair.env.workspace import Workspace, strip_build_outputs


@dataclass
class BuildResult:
    step: str
    ok: bool
    exit_code: int
    seconds: float
    timed_out: bool
    log_path: str | None
    info: LogInfo
    report: TestReport | None = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = {
            "step": self.step, "ok": self.ok, "exit_code": self.exit_code, "seconds": round(self.seconds, 1),
            "timed_out": self.timed_out, "log_path": self.log_path,
            "compile_failed": self.info.compile_failed, "n_compile_errors": len(self.info.compile_errors),
            "tests_run_log": self.info.tests_run, "offline_problem": self.info.offline_problem,
            "jdk_mismatch": self.info.jdk_mismatch,
        }
        if self.report is not None:
            d["tests"] = self.report.summary()
        d.update(self.extra)
        return d


class ProjectContainer:
    """One keep-alive container per sample/version; the host Workspace is the source of truth."""

    def __init__(self, env: DockerEnv, image: str, workdir: str, m2_supplement: Path | None = None):
        self.env = env
        self.image = image
        self.workdir = workdir
        self.m2_supplement = m2_supplement  # A23: pre-image artifacts the breaking image lacks
        self.container = None

    def __enter__(self) -> ProjectContainer:
        self.container = self.env.start(self.image)
        if self.m2_supplement is not None:
            from brepair.env.m2 import apply_supplement
            apply_supplement(self.env, self.container, self.m2_supplement)
        return self

    def __exit__(self, *exc) -> None:
        if self.container is not None:
            self.env.stop(self.container)
            self.container = None

    @property
    def offline(self) -> bool:
        return self.env.cfg.maven_offline

    def export_project(self, dest: Path) -> Workspace:
        if dest.exists():  # start clean: files left by an earlier attempt must not leak into the baseline
            shutil.rmtree(dest)
        self.env.export_dir(self.container, self.workdir, dest)
        strip_build_outputs(dest)
        return Workspace(dest)

    def sync(self, ws: Workspace) -> None:
        self.env.reset_dir(self.container, self.workdir)
        self.env.put_dir(self.container, ws.root, self.workdir)

    def run(self, cmd: str, timeout_s: int, log_path: Path | None) -> ExecResult:
        return self.env.exec(self.container, cmd, timeout_s, log_path=log_path, workdir=self.workdir)

    def _build(self, step: str, base_cmd: str, timeout_key: str, log_path: Path,
               surefire_dest: Path | None) -> BuildResult:
        r = self.run(maven.cmd(base_cmd, self.offline), self.env.cfg.timeouts_s[timeout_key], log_path)
        info = parse_log(r.output, r.exit_code)
        report = None
        if surefire_dest is not None:
            folder = collect(self.env, self.container, self.workdir, surefire_dest)
            report = parse_reports(folder)
        ok = info.build_success and not r.timed_out
        return BuildResult(step, ok, r.exit_code, r.seconds, r.timed_out, str(log_path), info, report)

    def compile(self, log_path: Path) -> BuildResult:
        return self._build("compile", maven.COMPILE_CMD, "compile", log_path, None)

    def test(self, log_path: Path, surefire_dest: Path) -> BuildResult:
        return self._build("test", maven.TEST_CMD, "test", log_path, surefire_dest)

    def full(self, log_path: Path, surefire_dest: Path | None) -> BuildResult:
        return self._build("full", maven.FULL_CMD, "verify", log_path, surefire_dest)


def tests_passed(b: BuildResult) -> bool:
    """A test step passes when Maven succeeded, nothing timed out, and no test failed or errored."""
    if not b.ok:
        return False
    if b.report is not None and (b.report.failures or b.report.errors):
        return False
    return True


def test_count(b: BuildResult) -> int | None:
    """Tests executed: surefire XML first (A8), Maven log totals as fallback."""
    if b.report is not None and b.report.total:
        return b.report.total - b.report.skipped
    if b.info.tests_run is not None:
        return b.info.tests_run - b.info.tests_skipped
    return None


__all__ = ["BuildResult", "DockerEnv", "ProjectContainer", "Workspace", "asdict", "tests_passed", "test_count"]
