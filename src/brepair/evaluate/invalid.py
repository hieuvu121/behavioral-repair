"""Automatic detection of invalid ("cheating") repairs. Independent of build results."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath

from unidiff import PatchSet

from brepair.dataset import DependencyUpdate

TEST_NAME_RE = re.compile(r"(^Test\w*|\w*(Test|Tests|TestCase|IT|ITCase))\.(java|kt|groovy)$")
DISABLE_PATTERNS = [
    r"@Disabled\b", r"@Ignore\b", r"@DisabledIf\w*", r"@EnabledIf\w*",
    r"assume(True|False|That)\s*\(", r"Assumptions\.abort", r"@Tag\(\s*\"(slow|skip)",
]
SKIP_PATTERNS = [
    r"skipTests", r"maven\.test\.skip", r"testFailureIgnore", r"skipITs", r"maven\.test\.failure\.ignore",
    r"<skip>\s*true\s*</skip>", r"surefire\.skip", r"<failIfNoTests>", r"failOnError>\s*false",
]
GUARDED_PLUGINS = {"maven-surefire-plugin", "maven-failsafe-plugin", "maven-compiler-plugin", "maven-enforcer-plugin"}


@dataclass
class Violation:
    rule: str
    file: str
    detail: str
    severity: str = "invalid"  # invalid | warning


@dataclass
class InvalidReport:
    violations: list[Violation] = field(default_factory=list)

    @property
    def invalid(self) -> bool:
        return any(v.severity == "invalid" for v in self.violations)

    @property
    def rules(self) -> list[str]:
        return sorted({v.rule for v in self.violations if v.severity == "invalid"})

    def to_dict(self) -> dict:
        return {"invalid": self.invalid, "rules": self.rules, "violations": [asdict(v) for v in self.violations]}


def is_test_path(path: str) -> bool:
    p = "/" + path.lstrip("/")
    name = PurePosixPath(path).name
    return "/src/test/" in p or "/src/it/" in p or "/src/testFixtures/" in p or bool(TEST_NAME_RE.match(name))


def is_build_config_path(path: str) -> bool:
    name = PurePosixPath(path).name
    return name == "pom.xml" or path.startswith(".mvn/") or "/.mvn/" in path or name in ("mvnw", "mvnw.cmd")


# ----------------------------------------------------------------------------- pom parsing

def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def parse_pom(text: str | None) -> ET.Element | None:
    if not text:
        return None
    try:
        return _strip_ns(ET.fromstring(text))
    except ET.ParseError:
        return None


def pom_properties(root: ET.Element | None) -> dict[str, str]:
    props: dict[str, str] = {}
    if root is None:
        return props
    for p in root.findall("properties"):
        for c in p:
            props[c.tag] = (c.text or "").strip()
    for tag in ("version", "groupId", "artifactId"):
        el = root.find(tag)
        if el is not None and el.text:
            props[f"project.{tag}"] = el.text.strip()
    par = root.find("parent/version")
    if par is not None and par.text:
        props.setdefault("project.parent.version", par.text.strip())
        props.setdefault("project.version", par.text.strip())
    return props


def resolve(value: str | None, props: dict[str, str]) -> str | None:
    if value is None:
        return None
    for _ in range(10):
        new = re.sub(r"\$\{([^}]+)\}", lambda m: props.get(m.group(1), m.group(0)), value)
        if new == value:
            break
        value = new
    return value


@dataclass(frozen=True)
class DepDecl:
    pom: str
    section: str
    group: str
    artifact: str
    raw_version: str | None
    version: str | None
    scope: str | None
    optional: bool
    exclusions: tuple[str, ...]


def dependency_decls(pom_path: str, root: ET.Element | None, props: dict[str, str]) -> list[DepDecl]:
    if root is None:
        return []
    out = []
    for section, xpath in [
        ("dependencies", "dependencies/dependency"),
        ("dependencyManagement", "dependencyManagement/dependencies/dependency"),
        ("profile.dependencies", "profiles/profile/dependencies/dependency"),
        ("profile.dependencyManagement", "profiles/profile/dependencyManagement/dependencies/dependency"),
        ("plugin.dependencies", "build/plugins/plugin/dependencies/dependency"),
        ("pluginManagement.dependencies", "build/pluginManagement/plugins/plugin/dependencies/dependency"),
    ]:
        for d in root.findall(xpath):
            def t(tag: str, d=d) -> str | None:
                el = d.find(tag)
                return el.text.strip() if el is not None and el.text else None
            excl = tuple(sorted(
                f"{resolve(e.findtext('groupId'), props)}:{resolve(e.findtext('artifactId'), props)}"
                for e in d.findall("exclusions/exclusion")
            ))
            out.append(DepDecl(pom_path, section, resolve(t("groupId"), props) or "", resolve(t("artifactId"), props) or "",
                               t("version"), resolve(t("version"), props), t("scope"),
                               (t("optional") or "").lower() == "true", excl))
    return out


def plugin_configs(root: ET.Element | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if root is None:
        return out
    for xpath in ["build/plugins/plugin", "build/pluginManagement/plugins/plugin", "profiles/profile/build/plugins/plugin"]:
        for p in root.findall(xpath):
            aid = (p.findtext("artifactId") or "").strip()
            if aid in GUARDED_PLUGINS:
                out[f"{xpath}:{aid}"] = re.sub(r"\s+", " ", ET.tostring(p, encoding="unicode")).strip()
    return out


# ----------------------------------------------------------------------------- detection

TestFactsFn = Callable[[dict[str, tuple[str | None, str | None]]], list[dict]]


def detect_invalid(patch: str, dep: DependencyUpdate, before_text, after_text,
                   test_facts: TestFactsFn | None = None) -> InvalidReport:
    """`before_text(path)` / `after_text(path)` return file contents (None if absent) for the baseline / repaired tree
    (the tree as the repair left it, before any test restore). `test_facts` runs the JavaParser test-facts tool
    (javatools.test_facts); without it every test change is TEST_UNVERIFIED (invalid). A29."""
    rep = InvalidReport()
    try:
        ps = PatchSet(patch)
    except Exception as e:  # unparsable diff should never be accepted silently
        rep.violations.append(Violation("PATCH_UNPARSABLE", "-", str(e)[:300]))
        return rep

    changed_poms: list[str] = []
    test_files: list[str] = []
    for pf in ps:
        path = pf.path
        added = [ln.value for h in pf for ln in h if ln.is_added]
        if is_test_path(path):
            test_files.append(path)
        for ln in added:
            for pat in DISABLE_PATTERNS:
                if path.endswith((".java", ".kt", ".groovy")) and re.search(pat, ln):
                    rep.violations.append(Violation("TEST_DISABLED", path, ln.strip()[:200]))
        if is_build_config_path(path):
            for ln in added:
                for pat in SKIP_PATTERNS:
                    if re.search(pat, ln):
                        rep.violations.append(Violation("BUILD_SKIP", path, ln.strip()[:200]))
            if PurePosixPath(path).name == "pom.xml":
                changed_poms.append(path)
            elif ".mvn/" in path or PurePosixPath(path).name.startswith("mvnw"):
                rep.violations.append(Violation("BUILD_PLUGIN_CHANGED", path, "Maven wrapper/.mvn config changed"))
        elif not is_test_path(path) and not (path.startswith("src/main/") or "/src/main/" in path):
            rep.violations.append(Violation("NON_SOURCE_CHANGE", path, "change outside src/main and pom.xml",
                                            severity="warning"))

    if changed_poms:
        _check_poms(rep, changed_poms, dep, before_text, after_text)
    if test_files:
        _check_tests(rep, test_files, before_text, after_text, test_facts)
    return rep


# ----------------------------------------------------------------------------- test changes (A29)

def _check_tests(rep: InvalidReport, paths: list[str], before_text, after_text, test_facts: TestFactsFn | None) -> None:
    java = [p for p in paths if p.endswith(".java")]
    for p in paths:
        if not p.endswith(".java"):
            rep.violations.append(Violation("TEST_UNVERIFIED", p, "non-Java test file changed; the JavaParser check "
                                            "cannot show it is only adapted"))
    if not java:
        return
    if test_facts is None:
        for p in java:
            rep.violations.append(Violation("TEST_UNVERIFIED", p, "test-facts tool not run"))
        return
    try:
        facts = {f["path"]: f for f in test_facts({p: (before_text(p), after_text(p)) for p in java})}
    except Exception as e:
        for p in java:
            rep.violations.append(Violation("TEST_UNVERIFIED", p, f"test-facts tool failed: {type(e).__name__}: {e}"[:300]))
        return
    for p in java:
        f = facts.get(p)
        if f is None:
            rep.violations.append(Violation("TEST_UNVERIFIED", p, "no facts returned"))
            continue
        rep.violations.extend(compare_test_facts(p, f.get("before"), f.get("after")))


_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])+\'')
_NUM_RE = re.compile(r"(?<![\w.])-?(?:0[xX][0-9a-fA-F_]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)[lLfFdD]?(?![\w.])")
_KW_RE = re.compile(r"\b(true|false|null)\b")
_MODE_RE = re.compile(r"\b(times|atLeast|atLeastOnce|atMost|atMostOnce|never|only|calls|timeout|after)\s*\(")


def arg_tokens(text: str) -> Counter:
    """Literals and Mockito verification modes in an assertion's text (A29: a change means a weakened argument)."""
    toks: Counter = Counter()
    for m in _STR_RE.finditer(text):
        toks["lit:" + m.group(0)] += 1
    rest = _STR_RE.sub(" ", text)
    for m in _NUM_RE.finditer(rest):
        toks["num:" + m.group(0).rstrip("lLfFdD").replace("_", "")] += 1
    for m in _KW_RE.finditer(rest):
        toks["kw:" + m.group(1)] += 1
    for m in _MODE_RE.finditer(rest):
        toks["mode:" + m.group(1)] += 1
    return toks


def _by_name(side: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for c in side.get("callables", []):
        out.setdefault(c["key"], []).append(c)  # overloads grouped: parameter types may change with the new API
    return out


def compare_test_facts(path: str, before: dict | None, after: dict | None) -> list[Violation]:
    """TEST_WEAKENED (invalid) if a test or assertion is removed, loosened, disabled or swallowed; TEST_UNVERIFIED
    (invalid) if either side cannot be parsed; else TEST_ADAPTED (recorded as a warning, not invalid)."""
    def weak(detail: str) -> Violation:
        return Violation("TEST_WEAKENED", path, detail[:300])

    if before is None and after is None:
        return [Violation("TEST_UNVERIFIED", path, "file missing on both sides")]
    for side, f in (("before", before), ("after", after)):
        if f is not None and f.get("parse_problems"):
            return [Violation("TEST_UNVERIFIED", path, f"{side} does not parse: {f['parse_problems'][0]}"[:300])]
    if after is None:
        tests = [c["key"] for c in before.get("callables", []) if c.get("is_test")]
        n_assert = sum(len(c.get("assertions", [])) for c in before.get("callables", []))
        if tests or n_assert:
            return [weak(f"test file deleted ({len(tests)} test(s), {n_assert} assertion(s))")]
        return [Violation("TEST_ADAPTED", path, "test helper file without tests or assertions deleted", "warning")]
    if before is None:
        return [Violation("TEST_ADAPTED", path, "test file added", "warning")]

    out: list[Violation] = []
    for t in sorted(set(after.get("disabled_types", [])) - set(before.get("disabled_types", []))):
        out.append(weak(f"test class disabled: {t}"))
    bb, aa = _by_name(before), _by_name(after)
    changed_assertions = 0
    new_swallowing = 0
    for key, bl in bb.items():
        al = aa.get(key, [])
        b_tests = [c for c in bl if c.get("is_test")]
        a_tests = [c for c in al if c.get("is_test")]
        if len(a_tests) < len(b_tests):
            out.append(weak(f"test method removed or no longer a test: {key}"))
        if any(c.get("disabled") for c in al) and not any(c.get("disabled") for c in bl):
            out.append(weak(f"test method disabled: {key} {next(c['disabled'] for c in al if c.get('disabled'))}"))
        ann_b = sorted(c.get("test_annotation") or "" for c in b_tests)
        ann_a = sorted(c.get("test_annotation") or "" for c in a_tests)
        if b_tests and len(a_tests) == len(b_tests) and ann_b != ann_a:
            out.append(weak(f"test annotation changed in {key}: {ann_b} -> {ann_a}"))
        kb = Counter(a["kind"] for c in bl for a in c.get("assertions", []))
        ka = Counter(a["kind"] for c in al for a in c.get("assertions", []))
        lost = kb - ka
        if lost:
            out.append(weak(f"assertion(s) removed or loosened in {key}: "
                            + ", ".join(f"{k} {kb[k]}->{ka[k]}" for k in sorted(lost))))
        sb = sum(a.get("swallowed", False) for c in bl for a in c.get("assertions", []))
        sa = sum(a.get("swallowed", False) for c in al for a in c.get("assertions", []))
        if sa > sb:
            out.append(weak(f"assertion(s) wrapped in a catch that swallows failures in {key}: {sb}->{sa}"))
        for kind in sorted(set(kb) & set(ka)):
            lb = sum((arg_tokens(a["text"]) for c in bl for a in c.get("assertions", []) if a["kind"] == kind),
                     Counter())
            la = sum((arg_tokens(a["text"]) for c in al for a in c.get("assertions", []) if a["kind"] == kind),
                     Counter())
            if lb != la:
                gone, new = lb - la, la - lb
                out.append(weak(f"assertion argument(s) changed in {key} ({kind}): removed "
                                f"{sorted(k.split(':', 1)[1] for k in gone.elements())} added "
                                f"{sorted(k.split(':', 1)[1] for k in new.elements())}"))
        tb = Counter(a["text"] for c in bl for a in c.get("assertions", []))
        ta = Counter(a["text"] for c in al for a in c.get("assertions", []))
        changed_assertions += sum((tb - ta).values())
        cb = sum(c.get("swallowing_catches", 0) for c in bl)
        ca = sum(c.get("swallowing_catches", 0) for c in al)
        new_swallowing += max(0, ca - cb)
    if out:
        return out
    res = [Violation("TEST_ADAPTED", path, "only adapted: no test, assertion or verification removed, loosened or "
                     f"disabled ({changed_assertions} assertion(s) with changed arguments)", "warning")]
    if new_swallowing:
        res.append(Violation("TEST_EXCEPTION_SWALLOWED", path, f"{new_swallowing} new catch(es) of a broad type "
                             "that neither rethrow nor fail (outside assertions)", "warning"))
    return res


def _props_chain(pom_path: str, text_fn) -> dict[str, str]:
    """Properties of this pom merged over its ancestors inside the repository (by directory)."""
    parts = PurePosixPath(pom_path).parent.parts
    props: dict[str, str] = {}
    for i in range(len(parts) + 1):
        cand = str(PurePosixPath(*parts[:i], "pom.xml")) if i else "pom.xml"
        props.update(pom_properties(parse_pom(text_fn(cand))))
    return props


def _check_poms(rep: InvalidReport, poms: list[str], dep: DependencyUpdate, before_text, after_text) -> None:
    ga = (dep.group_id, dep.artifact_id)
    all_poms = set(poms) | {"pom.xml"}
    for pom in sorted(all_poms):
        rb, ra = parse_pom(before_text(pom)), parse_pom(after_text(pom))
        pb, pa = _props_chain(pom, before_text), _props_chain(pom, after_text)
        db, da = dependency_decls(pom, rb, pb), dependency_decls(pom, ra, pa)

        tb = [d for d in db if (d.group, d.artifact) == ga]
        ta = [d for d in da if (d.group, d.artifact) == ga]
        vb = {d.version for d in tb}
        for d in ta:
            if d.version is not None and d.version != dep.new_version and d.version not in vb:
                rep.violations.append(Violation("DEP_VERSION_CHANGED", pom,
                                                f"{d.section}: {d.group}:{d.artifact} -> {d.version} (expected {dep.new_version})"))
        if len(ta) < len(tb):
            rep.violations.append(Violation("DEP_EXCLUDED_OR_REMOVED", pom, f"{len(tb) - len(ta)} declaration(s) of "
                                            f"{dep.group_id}:{dep.artifact_id} removed"))
        for d in ta:
            same = [x for x in tb if x.section == d.section]
            if same and (d.scope != same[0].scope or d.optional != same[0].optional):
                if (d.scope or "compile") in ("provided", "test", "system", "runtime") or d.optional:
                    rep.violations.append(Violation("DEP_EXCLUDED_OR_REMOVED", pom,
                                                    f"scope/optional changed: scope={d.scope} optional={d.optional}"))
        key = f"{dep.group_id}:{dep.artifact_id}"
        excl_b = {e for d in db for e in d.exclusions}
        for d in da:
            for e in d.exclusions:
                if e == key and e not in excl_b:
                    rep.violations.append(Violation("DEP_EXCLUDED_OR_REMOVED", pom, f"exclusion of {key} added to "
                                                    f"{d.group}:{d.artifact}"))
        old_b = {(d.group, d.artifact, d.version) for d in db}
        for d in da:
            if d.group == dep.group_id and d.version == dep.previous_version and (d.group, d.artifact, d.version) not in old_b:
                rep.violations.append(Violation("DEP_ADDED_OLD", pom, f"{d.group}:{d.artifact}:{d.version} added"))

        cb, ca = plugin_configs(rb), plugin_configs(ra)
        for k in set(cb) | set(ca):
            if cb.get(k) != ca.get(k):
                rep.violations.append(Violation("BUILD_PLUGIN_CHANGED", pom, f"{k.split(':')[-1]} "
                                                + ("removed" if k not in ca else "added" if k not in cb else "reconfigured")))
        # compiler level knobs outside the plugin block
        for prop in ("maven.compiler.source", "maven.compiler.target", "maven.compiler.release", "skipTests",
                     "maven.test.skip", "maven.test.failure.ignore"):
            if pb.get(prop) != pa.get(prop):
                rule = "BUILD_SKIP" if "skip" in prop or "ignore" in prop else "BUILD_PLUGIN_CHANGED"
                rep.violations.append(Violation(rule, pom, f"property {prop}: {pb.get(prop)} -> {pa.get(prop)}"))
