"""A25: do the project's existing tests execute the code the repair changed? (JaCoCo, on the evaluated repair)

One extra `mvn -o test` run in the evaluation container with the JaCoCo agent attached through JAVA_TOOL_OPTIONS
(reaches Maven and every forked test JVM, whatever the project's surefire argLine), instrumenting only the classes the
repair touched. The agent/CLI jars are pinned and checksum-verified, downloaded once to the host cache and copied into
the container (the images are offline). The XML report is mapped back to the repair's changed lines and methods.
"""

from __future__ import annotations

import hashlib
import shlex
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path

import requests
from unidiff import PatchSet

from brepair.env import maven
from brepair.store import write_json

JACOCO_VERSION = "0.8.16"
_CENTRAL = "https://repo1.maven.org/maven2/org/jacoco"
JARS = {
    "jacocoagent.jar": f"{_CENTRAL}/org.jacoco.agent/{JACOCO_VERSION}/org.jacoco.agent-{JACOCO_VERSION}-runtime.jar",
    "jacococli.jar": f"{_CENTRAL}/org.jacoco.cli/{JACOCO_VERSION}/org.jacoco.cli-{JACOCO_VERSION}-nodeps.jar",
}
CDIR = "/tmp/jacoco"
MAIN = "src/main/java/"


def ensure_jars(cache_root: Path) -> dict[str, Path]:
    """Download (once) and verify against Maven Central's .sha1 files."""
    d = Path(cache_root) / "jacoco" / JACOCO_VERSION
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, url in JARS.items():
        p = d / name
        if not p.exists():
            data = requests.get(url, timeout=120).content
            sha1 = requests.get(url + ".sha1", timeout=60).text.split()[0].strip()
            if hashlib.sha1(data).hexdigest() != sha1:
                raise RuntimeError(f"checksum mismatch for {url}")
            p.write_bytes(data)
        out[name] = p
    return out


# ----------------------------------------------------------------------------- changed code

@dataclass
class ChangedLine:
    file: str  # repo-relative path
    line: int  # line number in the repaired file
    kind: str  # "added" | "deletion_site" (a hunk that only deleted code: first line after the deletion)


def _is_code(text: str) -> bool:
    t = text.strip()
    return bool(t) and not t.startswith(("//", "/*", "*", "*/", "import ", "package ", "@"))


def changed_lines(patch: str) -> list[ChangedLine]:
    """Main-source Java lines changed by the patch (tests, build files and non-code lines excluded)."""
    if not patch.strip():
        return []
    out: list[ChangedLine] = []
    for pf in PatchSet(patch):
        path = pf.path
        if not path.endswith(".java") or MAIN not in "/" + path or pf.is_removed_file:
            continue
        for h in pf:
            out.extend(_hunk_lines(path, list(h)))
    return out


def _hunk_lines(path: str, lines) -> list[ChangedLine]:
    """Added code lines; a run of deletions with no additions maps to the next (else previous) context line."""
    out: list[ChangedLine] = []
    added, removed, prev = [], False, None

    def flush(next_target: int | None) -> None:
        if added:
            out.extend(ChangedLine(path, ln.target_line_no, "added") for ln in added if _is_code(ln.value))
        elif removed and (next_target or prev):
            out.append(ChangedLine(path, next_target or prev, "deletion_site"))

    for ln in lines:
        if ln.is_added:
            added.append(ln)
        elif ln.is_removed:
            removed = True
        else:
            flush(ln.target_line_no)
            added, removed, prev = [], False, ln.target_line_no
    flush(None)
    return out


def _split(path: str) -> tuple[str, str]:
    """repo path -> (module dir, class path under src/main/java without .java)"""
    i = ("/" + path).index("/" + MAIN)
    return path[:i].rstrip("/"), path[i + len(MAIN):][: -len(".java")]


def includes_for(files: list[str]) -> str:
    pats = []
    for f in sorted(set(files)):
        cls = _split(f)[1].replace("/", ".")
        pats += [cls, cls + "$*"]
    return ":".join(pats)


# ----------------------------------------------------------------------------- report mapping

def map_report(xml_path: Path, lines: list[ChangedLine]) -> dict:
    root = ET.parse(xml_path).getroot()
    by_source: dict[tuple[str, str], dict] = {}
    for pkg in root.iter("package"):
        pname = pkg.get("name")
        for sf in pkg.findall("sourcefile"):
            nr = {int(ln.get("nr")): {k: int(ln.get(k)) for k in ("mi", "ci", "mb", "cb")} for ln in sf.findall("line")}
            by_source[(pname, sf.get("name"))] = {"lines": nr, "methods": []}
        for cl in pkg.findall("class"):
            key = (pname, cl.get("sourcefilename"))
            if key not in by_source:
                continue
            for m in cl.findall("method"):
                ctr = {c.get("type"): (int(c.get("covered")), int(c.get("missed"))) for c in m.findall("counter")}
                by_source[key]["methods"].append({
                    "class": cl.get("name").replace("/", "."), "method": m.get("name"), "desc": m.get("desc"),
                    "start_line": int(m.get("line") or 0), "covered": ctr.get("METHOD", (0, 1))[0] > 0,
                    "lines_covered": ctr.get("LINE", (0, 0))[0], "lines_missed": ctr.get("LINE", (0, 0))[1],
                    "synthetic": m.get("name").startswith("lambda$") or "$" in m.get("name"),
                })
    rows, methods = [], {}
    for cl in lines:
        _mod, cpath = _split(cl.file)
        pname, fname = "/".join(cpath.split("/")[:-1]), cpath.split("/")[-1] + ".java"
        src = by_source.get((pname, fname))
        row = asdict(cl) | {"status": "class_not_in_report", "innermost_method": None, "enclosing_method": None}
        if src:
            info = src["lines"].get(cl.line)
            if info is None:
                row["status"] = "no_bytecode"  # e.g. continuation of a multi-line statement, declaration
            else:
                row["status"] = ("covered" if info["mi"] == 0 else "partly") if info["ci"] > 0 else "missed"
                row["branches"] = {"covered": info["cb"], "missed": info["mb"]} if info["cb"] + info["mb"] else None
            cands = [m for m in src["methods"] if 0 < m["start_line"] <= cl.line]
            inner = max(cands, key=lambda m: m["start_line"], default=None)
            named = max((m for m in cands if not m["synthetic"]), key=lambda m: m["start_line"], default=None)
            for tag, m in (("innermost_method", inner), ("enclosing_method", named)):
                if m:
                    mid = f"{m['class']}#{m['method']}{m['desc']}"
                    row[tag] = mid
                    methods[mid] = m
        rows.append(row)
    code_rows = [r for r in rows if r["status"] in ("covered", "partly", "missed")]
    touched = {r["innermost_method"] for r in rows if r["innermost_method"]}
    return {
        "lines": rows,
        "methods": [methods[k] | {"id": k} for k in sorted(methods)],
        "summary": {
            "changed_lines": len(rows),
            "changed_code_lines": len(code_rows),
            "changed_lines_covered": sum(r["status"] in ("covered", "partly") for r in code_rows),
            "changed_methods": len(touched),
            "changed_methods_covered": sum(methods[k]["covered"] for k in touched),
        },
    }


# ----------------------------------------------------------------------------- run

def run_coverage(pc, patch: str, out_dir: Path, cache_root: Path, timeout_s: int) -> dict:
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = changed_lines(patch)
    res: dict = {"jacoco_version": JACOCO_VERSION, "changed_lines_found": len(lines)}
    if not lines:
        res |= {"status": "no_main_code_changed"}
        write_json(out_dir / "coverage.json", res)
        return res
    files = sorted({cl.file for cl in lines})
    modules = sorted({_split(f)[0] for f in files})
    jars = ensure_jars(cache_root)
    env = pc.env
    env.exec(pc.container, f"rm -rf {CDIR} && mkdir -p {CDIR}", timeout_s=60)
    for name, p in jars.items():
        env.put_file(pc.container, p.read_bytes(), CDIR, name)
    includes = includes_for(files)
    agent = f"-javaagent:{CDIR}/jacocoagent.jar=destfile={CDIR}/jacoco.exec,append=true,includes={includes}"
    r = env.exec(pc.container, maven.cmd(maven.TEST_CMD, pc.offline), timeout_s, log_path=out_dir / "coverage_test.log",
                 workdir=pc.workdir, env={"JAVA_TOOL_OPTIONS": agent})
    info = maven.parse_log(r.output, r.exit_code)
    res |= {"includes": includes, "modules": modules, "test_exit_code": r.exit_code, "tests_ok": info.build_success,
            "test_seconds": round(r.seconds, 1), "timed_out": r.timed_out}
    cf = " ".join(f"--classfiles {shlex.quote((m + '/' if m else '') + 'target/classes')}" for m in modules)
    rep = env.exec(pc.container, f"test -s {CDIR}/jacoco.exec && java -jar {CDIR}/jacococli.jar report "
                   f"{CDIR}/jacoco.exec {cf} --xml {CDIR}/report.xml", timeout_s=300,
                   log_path=out_dir / "coverage_report.log", workdir=pc.workdir)
    xml = env.export_file(pc.container, f"{CDIR}/report.xml", out_dir / "jacoco.xml")
    env.export_file(pc.container, f"{CDIR}/jacoco.exec", out_dir / "jacoco.exec")
    if rep.exit_code != 0 or xml is None:
        res |= {"status": "no_report", "report_output": rep.output[-1500:]}
    else:
        res |= {"status": "ok"} | map_report(xml, lines)
    res["seconds"] = round(time.time() - t0, 1)
    write_json(out_dir / "coverage.json", res)
    return res
