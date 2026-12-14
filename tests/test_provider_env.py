"""OpenRouter/provider-stop policy, m2 supplement (A23) and JaCoCo mapping (A25), without network or Docker."""

from __future__ import annotations

import io
import tarfile
import time

import openai
import pytest
import yaml
from conftest import ROOT

from brepair.config import Config
from brepair.env import coverage, m2
from brepair.env.docker_env import ExecResult
from brepair.llm import (
    BaseLLM,
    OpenAICompatLLM,
    ProviderLimitExceeded,
    ProviderModelMismatch,
    ProviderTransientError,
)
from brepair.store.budget import BudgetTracker


def cfg(llm: dict | None = None) -> Config:
    data = yaml.safe_load((ROOT / "config" / "phase2.yaml").read_text())
    if llm:
        data["llm"] = data["llm"] | llm
        data["llm"]["pricing"] = {llm["model"]: {"input_per_1m": 0, "output_per_1m": 0}}
    return Config.model_validate(data)


OPENROUTER = {"provider": "openai", "base_url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY",
              "model": "openai/gpt-oss-120b:free", "reasoning_effort": "medium"}
GEMINI = {"provider": "openai", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
          "api_key_env": "GEMINI_API_KEY", "model": "gemini-3.8-flash", "reasoning_effort": "medium"}


class FakeSDK:
    class RateLimitError(Exception):
        def __init__(self, msg="Rate limit exceeded", headers=None, body=None):
            super().__init__(msg)
            self.response = type("R", (), {"headers": headers or {}})()
            self.body = body

    class InternalServerError(Exception):
        pass

    class APIConnectionError(Exception):
        pass


def _llm(tmp_path):
    return BaseLLM(cfg().llm, BudgetTracker(tmp_path / "b.json", 1, 10**9))


def _raising(errs):
    def fn():
        if errs:
            raise errs.pop(0)
        return "ok"
    return fn


def test_daily_limit_stops_without_sleeping(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr("brepair.llm.time.sleep", waits.append)
    e = FakeSDK.RateLimitError("Rate limit exceeded: free-models-per-day. Add 10 credits ...")
    with pytest.raises(ProviderLimitExceeded):
        _llm(tmp_path)._call(_raising([e]), FakeSDK, tmp_path / "t.jsonl", "x")
    assert waits == []
    assert "provider_stop" in (tmp_path / "t.jsonl").read_text()


def test_far_reset_is_a_daily_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("brepair.llm.time.sleep", lambda s: None)
    reset_ms = str(int((time.time() + 6 * 3600) * 1000))
    e = FakeSDK.RateLimitError(body={"error": {"code": 429, "message": "Rate limit exceeded",
                                               "metadata": {"headers": {"X-RateLimit-Reset": reset_ms}}}})
    with pytest.raises(ProviderLimitExceeded, match="resets in"):
        _llm(tmp_path)._call(_raising([e]), FakeSDK, tmp_path / "t.jsonl", "x")


def test_per_minute_limit_waits_until_reset(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr("brepair.llm.time.sleep", waits.append)
    reset_ms = str(int((time.time() + 30) * 1000))
    e = FakeSDK.RateLimitError(headers={"x-ratelimit-reset": reset_ms})
    assert _llm(tmp_path)._call(_raising([e, ProviderTransientError("x")]), FakeSDK, tmp_path / "t.jsonl", "x") \
        == ("ok", 2, 1)
    assert 25 <= waits[0] <= 31 and waits[1] == 4.0  # reset honoured; then backoff for the 200-with-error retry


def _completion(model: str) -> openai.types.chat.ChatCompletion:
    return openai.types.chat.ChatCompletion.model_validate({
        "id": "x", "object": "chat.completion", "created": 0, "model": model,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}})


@pytest.mark.parametrize("served,ok", [("openai/gpt-oss-120b", True), ("openai/gpt-oss-120b:free", True),
                                        ("meta/other-model", False)])
def test_served_model_must_match(tmp_path, monkeypatch, served, ok):
    c = cfg(OPENROUTER)
    monkeypatch.setenv(c.llm.api_key_env, "test-key")
    llm = OpenAICompatLLM(c.llm, BudgetTracker(tmp_path / "b.json", 1, 10**9))
    sent = {}

    def create(**kw):
        sent.update(kw)
        return _completion(served)
    monkeypatch.setattr(llm.client.chat.completions, "create", create)
    conv = llm.new_conversation("sys", "user")
    if ok:
        r = llm.step(conv, [], tmp_path / "t.jsonl", "x")
        assert r.content == "hi"
        if "openrouter.ai" in (c.llm.base_url or ""):
            assert sent["extra_body"] == {"reasoning": {"effort": c.llm.reasoning_effort}}
            assert "reasoning_effort" not in sent
    else:
        with pytest.raises(ProviderModelMismatch):
            llm.step(conv, [], tmp_path / "t.jsonl", "x")


def _gemini_429(quota_id: str, delay: str) -> FakeSDK.RateLimitError:
    body = [{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                       "message": f"You exceeded your current quota. Please retry in {delay}.",
                       "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                    "violations": [{"quotaId": quota_id, "quotaValue": "20"}]},
                                   {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}}]
    return FakeSDK.RateLimitError("Error code: 429", body=body)


def test_gemini_daily_quota_stops_even_with_short_retry_delay(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr("brepair.llm.time.sleep", waits.append)
    e = _gemini_429("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "41s")
    with pytest.raises(ProviderLimitExceeded):
        _llm(tmp_path)._call(_raising([e]), FakeSDK, tmp_path / "t.jsonl", "x")
    assert waits == []


def test_gemini_per_minute_quota_waits_retry_delay(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr("brepair.llm.time.sleep", waits.append)
    e = _gemini_429("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "21s")
    assert _llm(tmp_path)._call(_raising([e]), FakeSDK, tmp_path / "t.jsonl", "x") == ("ok", 1, 1)
    assert waits == [21.0]


def test_gemini_thought_signature_is_sent_back(tmp_path, monkeypatch):
    c = cfg(GEMINI)
    monkeypatch.setenv(c.llm.api_key_env, "test-key")
    llm = OpenAICompatLLM(c.llm, BudgetTracker(tmp_path / "b.json", 1, 10**9))
    sig = {"google": {"thought_signature": "SIG=="}}
    resp = openai.types.chat.ChatCompletion.model_validate({
        "id": "x", "object": "chat.completion", "created": 0, "model": "models/gemini-3.8-flash",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "extra_content": sig,
                            "function": {"name": "read_file", "arguments": "{\"path\": \"pom.xml\"}"}}]}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}})
    sent = []
    monkeypatch.setattr(llm.client.chat.completions, "create", lambda **kw: sent.append(kw) or resp)
    conv = llm.new_conversation("sys", "user")
    r = llm.step(conv, [], tmp_path / "t.jsonl", "x")  # "models/" prefix is accepted as the same model
    assert r.tool_calls[0].name == "read_file"
    assert conv.messages[-1]["tool_calls"][0]["extra_content"] == sig
    assert sent[0]["reasoning_effort"] == "medium" and "extra_body" not in sent[0]


# ------------------------------------------------------------------ m2 supplement

class FakePC:
    def __init__(self, listing):
        self.listing = listing
        self.container = object()
        self.env = self

        class _c:
            timeouts_s = {"tool": 10}
        self.cfg = _c

    def exec(self, container, cmd, timeout_s, **kw):
        return ExecResult(0, "\n".join(self.listing) + "\n", 0.1, False)


def test_supplement_adds_only_missing_artifacts(tmp_path):
    d = m2.supplement_dir(tmp_path, "sid")
    d.mkdir(parents=True)
    files = {"org/a/a/1.0/a-1.0.jar": b"A", "org/b/b/2.0/b-2.0.jar": b"B-pre", "org/b/b/2.0/b-2.0.pom": b"P",
             "org/c/c/3.0/c-3.0.jar.lastUpdated": b"x"}
    with tarfile.open(d / "pre_m2.tar", "w") as t:
        for n, data in files.items():
            info = tarfile.TarInfo("./" + n)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    meta = m2.build_supplement(FakePC(["org/b/b/2.0/b-2.0.jar", "org/b/b/2.0/b-2.0.pom"]), tmp_path, "sid")
    with tarfile.open(m2.supplement_path(tmp_path, "sid")) as t:
        assert t.getnames() == ["org/a/a/1.0/a-1.0.jar"]  # existing files never overwritten, markers skipped
    assert meta["added_files"] == 1 and not (d / "pre_m2.tar").exists()


def test_supplement_required_when_enabled(tmp_path):
    c = cfg()
    c.cache_root = tmp_path
    with pytest.raises(RuntimeError, match="re-run"):
        m2.supplement_for(c, "missing")
    c.env.m2_supplement = False
    assert m2.supplement_for(c, "missing") is None


# ------------------------------------------------------------------ JaCoCo mapping

PATCH = """diff --git a/mod/src/main/java/com/x/Foo.java b/mod/src/main/java/com/x/Foo.java
--- a/mod/src/main/java/com/x/Foo.java
+++ b/mod/src/main/java/com/x/Foo.java
@@ -1,8 +1,7 @@
 package com.x;
 class Foo {
   int f() {
-    return old();
+    return neu();
   }
   void g() {
-    unused();
     run(() -> {
@@ -19,3 +18,3 @@ class Foo {
   }
-  // old comment
+  // new comment
 }
diff --git a/mod/src/test/java/com/x/FooTest.java b/mod/src/test/java/com/x/FooTest.java
--- a/mod/src/test/java/com/x/FooTest.java
+++ b/mod/src/test/java/com/x/FooTest.java
@@ -1,1 +1,1 @@
-a
+b
"""

XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd"><report name="r">
<package name="com/x"><class name="com/x/Foo" sourcefilename="Foo.java">
<method name="f" desc="()I" line="4"><counter type="LINE" missed="0" covered="1"/><counter type="METHOD" missed="0" covered="1"/></method>
<method name="g" desc="()V" line="7"><counter type="LINE" missed="2" covered="0"/><counter type="METHOD" missed="1" covered="0"/></method>
</class>
<sourcefile name="Foo.java"><line nr="4" mi="0" ci="3" mb="0" cb="0"/><line nr="7" mi="4" ci="0" mb="0" cb="0"/></sourcefile>
</package></report>"""


def test_changed_lines_main_code_only():
    lines = coverage.changed_lines(PATCH)
    assert [(c.line, c.kind) for c in lines] == [(4, "added"), (7, "deletion_site")]  # comment + test excluded
    assert coverage.includes_for([lines[0].file]) == "com.x.Foo:com.x.Foo$*"


def test_map_report(tmp_path):
    p = tmp_path / "r.xml"
    p.write_text(XML)
    res = coverage.map_report(p, coverage.changed_lines(PATCH))
    st = {r["line"]: (r["status"], r["enclosing_method"]) for r in res["lines"]}
    assert st == {4: ("covered", "com.x.Foo#f()I"), 7: ("missed", "com.x.Foo#g()V")}
    assert res["summary"] == {"changed_lines": 2, "changed_code_lines": 2, "changed_lines_covered": 1,
                              "changed_methods": 2, "changed_methods_covered": 1}
