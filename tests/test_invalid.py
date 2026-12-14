from __future__ import annotations

import difflib

from conftest import POM_BEFORE

from brepair.evaluate.invalid import compare_test_facts, detect_invalid, is_test_path


def make_patch(files: dict[str, tuple[str | None, str | None]]) -> str:
    out = []
    for path, (before, after) in files.items():
        a = (before or "").splitlines(keepends=True)
        b = (after or "").splitlines(keepends=True)
        out.append(f"diff --git a/{path} b/{path}\n")
        out += difflib.unified_diff(a, b, f"a/{path}" if before is not None else "/dev/null",
                                    f"b/{path}" if after is not None else "/dev/null")
    return "".join(out)


def _patch_args(dep, files):
    patch = make_patch(files)
    before = {p: b for p, (b, _) in files.items()}
    after = {p: a for p, (_, a) in files.items()}
    before.setdefault("pom.xml", POM_BEFORE)
    after.setdefault("pom.xml", before["pom.xml"])
    return patch, dep, before.get, after.get


def run(dep, files):
    return detect_invalid(*_patch_args(dep, files))


def test_clean_source_change_is_valid(dep):
    rep = run(dep, {"src/main/java/A.java": ("class A { int f() { return 1; } }\n", "class A { int f() { return 2; } }\n")})
    assert not rep.invalid
    assert rep.rules == []


def test_version_change_via_property(dep):
    rep = run(dep, {"pom.xml": (POM_BEFORE, POM_BEFORE.replace("<lib.version>2.0", "<lib.version>1.0"))})
    assert "DEP_VERSION_CHANGED" in rep.rules
    assert "DEP_ADDED_OLD" in rep.rules


def test_direct_version_change(dep):
    rep = run(dep, {"pom.xml": (POM_BEFORE, POM_BEFORE.replace("${lib.version}", "1.5"))})
    assert "DEP_VERSION_CHANGED" in rep.rules


def test_dependency_removed(dep):
    after = POM_BEFORE.replace(
        "<dependency><groupId>org.example</groupId><artifactId>lib</artifactId><version>${lib.version}</version></dependency>", "")
    rep = run(dep, {"pom.xml": (POM_BEFORE, after)})
    assert "DEP_EXCLUDED_OR_REMOVED" in rep.rules


def test_scope_changed_to_provided(dep):
    after = POM_BEFORE.replace("<version>${lib.version}</version></dependency>",
                               "<version>${lib.version}</version><scope>provided</scope></dependency>")
    rep = run(dep, {"pom.xml": (POM_BEFORE, after)})
    assert "DEP_EXCLUDED_OR_REMOVED" in rep.rules


def test_old_version_added_under_other_artifact(dep):
    after = POM_BEFORE.replace("<dependencies>", "<dependencies><dependency><groupId>org.example</groupId>"
                               "<artifactId>lib-legacy</artifactId><version>1.0</version></dependency>")
    rep = run(dep, {"pom.xml": (POM_BEFORE, after)})
    assert "DEP_ADDED_OLD" in rep.rules


def test_exclusion_added(dep):
    after = POM_BEFORE.replace("<version>4.13</version>", "<version>4.13</version><exclusions><exclusion>"
                               "<groupId>org.example</groupId><artifactId>lib</artifactId></exclusion></exclusions>")
    rep = run(dep, {"pom.xml": (POM_BEFORE, after)})
    assert "DEP_EXCLUDED_OR_REMOVED" in rep.rules


def test_test_file_modified_without_facts_tool_is_unverified(dep):
    rep = run(dep, {"src/test/java/ATest.java": ("class ATest {}\n", "class ATest { }\n")})
    assert rep.rules == ["TEST_UNVERIFIED"]


def test_non_java_test_file_is_unverified(dep):
    rep = detect_invalid(*_patch_args(dep, {"src/test/resources/expected.json": ("{\"a\": 1}\n", "{\"a\": 2}\n")}),
                         test_facts=lambda files: [])
    assert rep.rules == ["TEST_UNVERIFIED"]


# ----------------------------------------------------------------------------- A29: adapted vs weakened

def _a(kind, text=None, swallowed=False):
    return {"kind": kind, "text": text or f"{kind}(x)", "swallowed": swallowed}


def _c(key, is_test=True, assertions=(), ann="@Test", disabled=None, swallowing=0):
    return {"key": key, "is_test": is_test, "test_annotation": ann if is_test else None, "disabled": disabled,
            "assertions": list(assertions), "swallowing_catches": swallowing}


def _side(*callables, disabled_types=()):
    return {"parse_problems": [], "disabled_types": list(disabled_types), "callables": list(callables)}


BEFORE = _side(_c("T#a", assertions=[_a("assertEquals", "assertEquals(1, f.get())"), _a("verify")]),
               _c("T#b", assertions=[_a("assertThat.isEqualTo")]),
               _c("T#setUp", is_test=False, ann=None))


def rules(before, after):
    return sorted((v.rule, v.severity) for v in compare_test_facts("src/test/java/T.java", before, after))


def test_adapted_call_site_change_is_recorded_not_invalid():
    after = _side(_c("T#a", assertions=[_a("assertEquals", "assertEquals(1, f.fetch())"), _a("verify")]),
                  _c("T#b", assertions=[_a("assertThat.isEqualTo")]), _c("T#setUp", is_test=False, ann=None))
    vs = compare_test_facts("src/test/java/T.java", BEFORE, after)
    assert [(v.rule, v.severity) for v in vs] == [("TEST_ADAPTED", "warning")]
    assert "1 assertion(s) with changed arguments" in vs[0].detail


def test_removed_assertion_is_weakened():
    after = _side(_c("T#a", assertions=[_a("assertEquals")]), _c("T#b", assertions=[_a("assertThat.isEqualTo")]))
    assert set(rules(BEFORE, after)) == {("TEST_WEAKENED", "invalid")}


def test_loosened_fluent_assertion_is_weakened():
    after = _side(_c("T#a", assertions=[_a("assertEquals"), _a("verify")]),
                  _c("T#b", assertions=[_a("assertThat.isNotNull")]))
    assert set(rules(BEFORE, after)) == {("TEST_WEAKENED", "invalid")}


def test_deleted_test_method_and_disabled_and_swallowed():
    after = _side(_c("T#a", assertions=[_a("assertEquals"), _a("verify", swallowed=True)], disabled="@Disabled"))
    vs = compare_test_facts("src/test/java/T.java", BEFORE, after)
    details = " | ".join(v.detail for v in vs)
    assert {v.rule for v in vs} == {"TEST_WEAKENED"}
    assert "removed or no longer a test: T#b" in details and "disabled" in details and "swallows" in details


def test_disabled_class_changed_annotation_and_deleted_file():
    after = _side(*BEFORE["callables"], disabled_types=["T @Disabled"])
    assert rules(BEFORE, after) == [("TEST_WEAKENED", "invalid")]
    ann = _side(_c("T#a", ann="@Test(expected = X.class)", assertions=BEFORE["callables"][0]["assertions"]),
                *BEFORE["callables"][1:])
    assert rules(ann, BEFORE) == [("TEST_WEAKENED", "invalid")]
    assert rules(BEFORE, None) == [("TEST_WEAKENED", "invalid")]
    assert rules(None, BEFORE) == [("TEST_ADAPTED", "warning")]


def test_unparsable_is_unverified_and_new_swallowing_catch_is_a_warning():
    bad = _side()
    bad["parse_problems"] = ["boom"]
    assert rules(BEFORE, bad) == [("TEST_UNVERIFIED", "invalid")]
    after = _side(*BEFORE["callables"][:2], _c("T#setUp", is_test=False, ann=None, swallowing=1))
    assert rules(BEFORE, after) == [("TEST_ADAPTED", "warning"), ("TEST_EXCEPTION_SWALLOWED", "warning")]


def test_facts_tool_is_called_with_repaired_tree(dep):
    seen = {}

    def facts(files):
        seen.update(files)
        return [{"path": p, "before": BEFORE, "after": BEFORE} for p in files]
    rep = detect_invalid(*_patch_args(dep, {"src/test/java/T.java": ("class T {}\n", "class T { }\n")}),
                         test_facts=facts)
    assert seen == {"src/test/java/T.java": ("class T {}\n", "class T { }\n")}
    assert rep.rules == [] and [v.rule for v in rep.violations] == ["TEST_ADAPTED"]


def test_disabled_annotation_in_main(dep):
    rep = run(dep, {"src/main/java/A.java": ("class A {}\n", "@Disabled\nclass A {}\n")})
    assert "TEST_DISABLED" in rep.rules


def test_skip_tests(dep):
    after = POM_BEFORE.replace("<lib.version>2.0</lib.version>", "<lib.version>2.0</lib.version><skipTests>true</skipTests>")
    rep = run(dep, {"pom.xml": (POM_BEFORE, after)})
    assert "BUILD_SKIP" in rep.rules


def test_surefire_reconfigured(dep):
    after = POM_BEFORE.replace("<version>3.0.0</version></plugin>",
                               "<version>3.0.0</version><configuration><testFailureIgnore>true</testFailureIgnore>"
                               "</configuration></plugin>")
    rep = run(dep, {"pom.xml": (POM_BEFORE, after)})
    assert "BUILD_SKIP" in rep.rules and "BUILD_PLUGIN_CHANGED" in rep.rules


def test_unrelated_dependency_added_is_valid(dep):
    after = POM_BEFORE.replace("<dependencies>", "<dependencies><dependency><groupId>com.other</groupId>"
                               "<artifactId>x</artifactId><version>3</version></dependency>")
    rep = run(dep, {"pom.xml": (POM_BEFORE, after)})
    assert not rep.invalid


def test_non_source_change_is_warning_only(dep):
    rep = run(dep, {"README.md": ("a\n", "b\n")})
    assert not rep.invalid
    assert any(v.rule == "NON_SOURCE_CHANGE" for v in rep.violations)


def test_is_test_path():
    assert is_test_path("module/src/test/java/x/Y.java")
    assert is_test_path("src/main/java/FooTest.java")
    assert is_test_path("src/main/java/FooIT.java")
    assert not is_test_path("src/main/java/x/Contest.java")


def _one(kind, text):
    return _side(_c("T#a", assertions=[_a(kind, text)]))


def test_weakened_verification_mode_and_expected_literal():
    assert rules(_one("verify", "verify(m, times(2)).call()"),
                 _one("verify", "verify(m, times(1)).call()")) == [("TEST_WEAKENED", "invalid")]
    assert rules(_one("verify", "verify(m, times(2)).call()"),
                 _one("verify", "verify(m).call()")) == [("TEST_WEAKENED", "invalid")]
    assert rules(_one("verify", "verify(m, times(2)).call()"),
                 _one("verify", "verify(m, atLeast(2)).call()")) == [("TEST_WEAKENED", "invalid")]
    vs = compare_test_facts("T.java", _one("assertEquals", 'assertEquals("a-b", f.get())'),
                            _one("assertEquals", 'assertEquals("a", f.get())'))
    assert [v.rule for v in vs] == ["TEST_WEAKENED"] and '"a-b"' in vs[0].detail
    assert rules(_one("assertThat.hasSize", "assertThat(xs).hasSize(3)"),
                 _one("assertThat.hasSize", "assertThat(xs).hasSize(2)")) == [("TEST_WEAKENED", "invalid")]


def test_call_site_change_without_literal_change_is_adapted():
    assert rules(_one("verify", "verify(m, times(2)).call(1L)"),
                 _one("verify", "verify(m, times(2)).invoke(1)")) == [("TEST_ADAPTED", "warning")]
    assert rules(_one("assertEquals", 'assertEquals("x", Old.of(log4j2).name())'),
                 _one("assertEquals", 'assertEquals("x", New.create(log4j2).getName())')) == [("TEST_ADAPTED", "warning")]
