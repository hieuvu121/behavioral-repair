from __future__ import annotations

from brepair.analysis import compare_with_dev_fix, error_methods_from_log, prelabel


def m(**kw):
    base = {"signature": "int f()", "line_start": 1, "line_end": 10, "statements": 5, "calls": [], "log_calls": [],
            "object_creations": [], "catch_types": [], "empty_catches": 0, "try_blocks": 0, "throw_exprs": [],
            "declared_throws": [], "returns": ["x"], "null_literals": 0, "assign_targets": []}
    base.update(kw)
    return base


def facts(before, after, key="A#f()"):
    return [{"path": "src/main/java/A.java", "methods": [{"key": key, "status": "modified", "before": before,
                                                           "after": after}]}]


def types(labels):
    return {x["type"] for x in labels}


def test_swallowed_exception_and_return_change():
    f = facts(m(), m(catch_types=["Exception"], empty_catches=1, try_blocks=1, returns=["null"], null_literals=1))
    t = types(prelabel(f, {"A#f()"}))
    assert {"EXCEPTION_SWALLOWED", "RETURN_VALUE_CHANGE", "NULL_HANDLING_CHANGE"} <= t
    assert "OVERLY_BROAD_CHANGE" not in t


def test_side_effect_lost_and_removed_functionality():
    f = facts(m(statements=8, calls=["log.info", "repo.save", "a.b"], log_calls=["log.info"]),
              m(statements=3, calls=["a.b"]))
    t = types(prelabel(f, set()))
    assert {"SIDE_EFFECT_LOST", "FUNCTIONALITY_REMOVED"} <= t


def test_api_substitution_and_overly_broad():
    f = facts(m(calls=["client.executeQuery"]), m(calls=["client.executeUpdate"]), key="A#g()")
    t = types(prelabel(f, {"A#f()"}))
    assert {"WRONG_API_SUBSTITUTION", "OVERLY_BROAD_CHANGE"} <= t


def test_error_methods_from_log():
    log = "[ERROR] /proj/src/main/java/A.java:[5,3] cannot find symbol\n"
    f = facts(m(line_start=1, line_end=10), m())
    assert error_methods_from_log(log, "/proj", f) == {"A#f()"}


def test_dev_fix_comparison_identical():
    p = ("diff --git a/x.java b/x.java\n--- a/x.java\n+++ b/x.java\n@@ -1 +1 @@\n-import a.B;\n+import a.c.B;\n")
    r = compare_with_dev_fix(p, p)
    assert r["identical"] and r["file_overlap"] == ["x.java"]
