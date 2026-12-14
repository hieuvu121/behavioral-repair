"""Maven commands and log parsing (compile errors, test totals, offline / JDK problems)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

COMPILE_CMD = "mvn -o -B clean test-compile"
TEST_CMD = "mvn -o -B test"
FULL_CMD = "mvn -o -B clean test"


def cmd(base: str, offline: bool) -> str:
    return base if offline else base.replace(" -o ", " ")


_ERR_RE = re.compile(r"^\[ERROR\] (?P<file>/\S+?\.java):\[(?P<line>\d+),(?P<col>\d+)\] (?P<msg>.*)$")
_TOTAL_RE = re.compile(
    r"^\[(?:INFO|ERROR|WARNING)\] Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)\s*$"
)
OFFLINE_PATTERNS = [
    r"in offline mode",
    r"has not been downloaded from it before",
    r"Cannot access \S+ in offline mode",
    r"Could not resolve dependencies",
    r"Failed to read artifact descriptor",
    r"Plugin .* or one of its dependencies could not be resolved",
    r"Could not transfer artifact",
    r"Non-resolvable parent POM",
]
JDK_MISMATCH_PATTERNS = [
    r"class file has wrong version",
    r"has been compiled by a more recent version of the Java Runtime",
    r"release version \d+ not supported",
    r"invalid target release",
    r"Unsupported class file major version",
]


@dataclass
class CompileError:
    file: str
    line: int
    col: int
    message: str
    details: list[str] = field(default_factory=list)

    def key(self) -> tuple:
        return (self.file, self.line, self.col, self.message)


@dataclass
class LogInfo:
    build_success: bool
    compile_failed: bool
    compile_errors: list[CompileError]
    tests_run: int | None
    test_failures: int
    test_errors: int
    tests_skipped: int
    offline_problem: str | None
    jdk_mismatch: str | None
    test_failure_reported: bool


def _first_match(patterns: list[str], text: str) -> str | None:
    for p in patterns:
        m = re.search(p, text)
        if m:
            line_start = text.rfind("\n", 0, m.start()) + 1
            line_end = text.find("\n", m.end())
            return text[line_start: line_end if line_end > 0 else None].strip()[:500]
    return None


def parse_compile_errors(log: str) -> list[CompileError]:
    errors: list[CompileError] = []
    seen = set()
    lines = log.splitlines()
    i = 0
    while i < len(lines):
        m = _ERR_RE.match(lines[i])
        if m:
            ce = CompileError(m["file"], int(m["line"]), int(m["col"]), m["msg"].strip())
            j = i + 1
            while j < len(lines) and lines[j].startswith(("  ", "\t")) and not lines[j].startswith("[") and len(ce.details) < 6:
                ce.details.append(lines[j].strip())
                j += 1
            if ce.key() not in seen:
                seen.add(ce.key())
                errors.append(ce)
            i = j
        else:
            i += 1
    return errors


def parse_log(log: str, exit_code: int) -> LogInfo:
    totals = [tuple(map(int, m.groups())) for m in (_TOTAL_RE.match(x) for x in log.splitlines()) if m]
    run = sum(t[0] for t in totals) if totals else None
    errors = parse_compile_errors(log)
    compile_failed = "COMPILATION ERROR" in log or bool(errors) or "Compilation failure" in log
    return LogInfo(
        build_success=exit_code == 0 and "BUILD SUCCESS" in log,
        compile_failed=compile_failed,
        compile_errors=errors,
        tests_run=run,
        test_failures=sum(t[1] for t in totals),
        test_errors=sum(t[2] for t in totals),
        tests_skipped=sum(t[3] for t in totals),
        offline_problem=_first_match(OFFLINE_PATTERNS, log),
        jdk_mismatch=_first_match(JDK_MISMATCH_PATTERNS, log),
        test_failure_reported="There are test failures" in log or "There was a timeout" in log
        or "The forked VM terminated" in log,
    )


def failure_tail(log: str, n: int = 40) -> str:
    lines = [x for x in log.splitlines() if x.startswith("[ERROR]")]
    return "\n".join(lines[:n])
