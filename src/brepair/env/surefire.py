"""Collect and parse Maven Surefire XML reports."""

from __future__ import annotations

import tarfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from junitparser import Error, Failure, JUnitXml, Skipped

from brepair.env.docker_env import DockerEnv

COLLECT_CMD = (
    "rm -f /tmp/surefire.tar; files=$(find . -path '*/target/surefire-reports/TEST-*.xml' 2>/dev/null); "
    "if [ -n \"$files\" ]; then tar -cf /tmp/surefire.tar $files; fi"
)


@dataclass
class TestCaseResult:
    __test__ = False
    classname: str
    name: str
    status: str  # passed | failure | error | skipped
    type: str | None = None
    message: str | None = None
    trace: str | None = None
    time: float | None = None


@dataclass
class TestReport:
    __test__ = False
    total: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    suites: int = 0
    cases: list[TestCaseResult] = field(default_factory=list)

    @property
    def failed(self) -> list[TestCaseResult]:
        return [c for c in self.cases if c.status in ("failure", "error")]

    def summary(self) -> dict:
        return {"total": self.total, "failures": self.failures, "errors": self.errors,
                "skipped": self.skipped, "suites": self.suites}

    def to_dict(self) -> dict:
        d = self.summary()
        d["failed_cases"] = [asdict(c) for c in self.failed]
        return d


def collect(env: DockerEnv, container, workdir: str, dest: Path) -> Path | None:
    """Copy all surefire XML reports (multi-module aware) into dest/; returns dest or None if none exist."""
    env.exec(container, COLLECT_CMD, timeout_s=env.cfg.timeouts_s.get("tool", 120), workdir=workdir)
    tar_path = env.export_file(container, "/tmp/surefire.tar", dest.parent / (dest.name + ".tar"))
    if tar_path is None:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path) as tar:
        tar.extractall(dest, filter="data")
    tar_path.unlink()
    return dest


def parse_reports(folder: Path | None) -> TestReport:
    rep = TestReport()
    if folder is None or not folder.exists():
        return rep
    for xml_file in sorted(folder.rglob("TEST-*.xml")):
        try:
            xml = JUnitXml.fromfile(str(xml_file))
        except Exception:
            continue
        suites = [xml] if xml._tag == "testsuite" else list(xml)
        for suite in suites:
            rep.suites += 1
            for case in suite:
                st, typ, msg, trace = "passed", None, None, None
                for r in case.result or []:
                    if isinstance(r, Failure):
                        st = "failure"
                    elif isinstance(r, Error):
                        st = "error"
                    elif isinstance(r, Skipped):
                        st = "skipped"
                    else:
                        continue
                    typ, msg, trace = r.type, r.message, r.text
                    break
                rep.cases.append(TestCaseResult(case.classname or "", case.name or "", st, typ, msg,
                                                (trace or "")[:4000] or None, case.time))
    rep.total = len(rep.cases)
    rep.failures = sum(c.status == "failure" for c in rep.cases)
    rep.errors = sum(c.status == "error" for c in rep.cases)
    rep.skipped = sum(c.status == "skipped" for c in rep.cases)
    return rep
