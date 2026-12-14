"""LLM clients behind one interface. Every call is logged (request, response, tokens, cost) and budget-checked.

Providers:
- "openai":    any OpenAI-compatible Chat Completions endpoint (OpenAI, Ollama at http://localhost:11434/v1)
- "anthropic": Claude via the official Anthropic SDK (Messages API, native tool use, prompt caching)

The repair loop talks to a provider-neutral `Conversation`; each provider keeps the history in its own wire
format, append-only (Claude requires assistant turns, incl. thinking blocks, to be passed back unchanged).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from brepair.config import LLMConfig
from brepair.store import append_jsonl, now_iso
from brepair.store.budget import BudgetTracker


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON string


@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[ToolCall]
    finish_reason: str | None
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cost_usd: float
    cache_write_tokens: int = 0
    raw_message: dict = field(default_factory=dict)
    retries: int = 0  # transient API errors (429 rate limit, 5xx, connection) retried before this response
    rate_limit_retries: int = 0


class LLMRefusal(RuntimeError):
    pass


class ProviderStop(RuntimeError):
    """The provider blocks the run (daily request limit, model unavailable, a different model served).
    The run records a provider error and stops; it never substitutes another model."""


class ProviderLimitExceeded(ProviderStop):
    pass


class ProviderUnavailable(ProviderStop):
    pass


class ProviderModelMismatch(ProviderStop):
    pass


class ProviderTransientError(RuntimeError):
    """HTTP 200 carrying an error payload (OpenRouter: upstream provider failed mid-request) -> retried."""


LONG_WAIT_S = 15 * 60  # a rate limit that resets later than this is a daily/quota limit: stop, don't sleep


def _err_text(e: Exception) -> str:
    body = getattr(e, "body", None)
    return f"{e} {json.dumps(body, default=str) if body is not None else ''}"


def is_daily_limit(text: str) -> bool:
    """OpenRouter: "per-day"; Gemini: quotaId "GenerateRequestsPerDayPerProjectPerModel-FreeTier" (its retryDelay
    can be short even when the daily quota is exhausted, so the quota id decides, not the delay)."""
    t = text.lower()
    return "per-day" in t or "per day" in t or "perday" in t


def _wait_hint(e: Exception) -> float | None:
    """Seconds until retry from Retry-After or X-RateLimit-Reset (header or OpenRouter error metadata)."""
    vals = []
    resp = getattr(e, "response", None)
    if resp is not None:
        h = resp.headers
        vals += [("after", h.get("retry-after")), ("reset", h.get("x-ratelimit-reset"))]
    body = getattr(e, "body", None)
    if isinstance(body, list) and body and isinstance(body[0], dict):  # Gemini wraps the error in a list
        body = body[0]
    meta = ((body.get("error", body) if isinstance(body, dict) else {}) or {})
    meta = meta.get("metadata") if isinstance(meta, dict) else None
    if isinstance(meta, dict) and isinstance(meta.get("headers"), dict):
        mh = {k.lower(): v for k, v in meta["headers"].items()}
        vals += [("after", mh.get("retry-after")), ("reset", mh.get("x-ratelimit-reset"))]
    # Gemini: google.rpc.RetryInfo {"retryDelay": "41s"} in the body, or "Please retry in 41.2s." in the message
    m = re.search(r'"retryDelay":\s*"([\d.]+)s"', _err_text(e)) or re.search(r"retry in ([\d.]+)\s*s", str(e))
    if m:
        vals.append(("after", m.group(1)))
    for kind, v in vals:
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if kind == "reset" or x > 1e9:  # epoch seconds or milliseconds
            x = (x / 1000 if x > 1e12 else x) - time.time()
        return max(x, 0.0)
    return None


class ToolCallRejected(RuntimeError):
    """The provider rejected the model's own tool call server-side (Groq: 400 `tool_use_failed`, e.g. arguments
    not matching the schema). Nothing was executed; the loop tells the model and lets it try again."""

    def __init__(self, message: str, failed_generation: str | None = None, retries: int = 0,
                 rate_limit_retries: int = 0):
        super().__init__(message)
        self.message = message
        self.failed_generation = failed_generation
        self.retries = retries
        self.rate_limit_retries = rate_limit_retries


def _jsonable(o: Any) -> Any:
    if hasattr(o, "model_dump"):
        return o.model_dump(exclude_none=True)
    if isinstance(o, Path):
        return str(o)
    raise TypeError(type(o))


def _dumps(o: Any) -> str:
    return json.dumps(o, default=_jsonable)


# ============================================================================ conversation

class Conversation:
    """Provider-specific, append-only message history."""

    def __init__(self, provider: str, system: str, user: str):
        self.provider = provider
        self.system = system
        if provider == "openai":
            self.messages: list[Any] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        else:
            self.messages = [{"role": "user", "content": user}]

    def add_user_text(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_tool_results(self, results: list[tuple[str, str, bool]], extra_text: str | None = None) -> None:
        """results: (tool_call_id, content, is_error). All results of one assistant turn go back together."""
        if self.provider == "openai":
            for cid, content, _err in results:
                self.messages.append({"role": "tool", "tool_call_id": cid, "content": content})
            if extra_text:
                self.messages.append({"role": "user", "content": extra_text})
            return
        blocks: list[dict] = [{"type": "tool_result", "tool_use_id": cid, "content": content,
                               **({"is_error": True} if err else {})} for cid, content, err in results]
        if extra_text:
            blocks.append({"type": "text", "text": extra_text})
        if blocks:
            self.messages.append({"role": "user", "content": blocks})

    def to_json(self) -> list:
        return json.loads(_dumps(self.messages))


# ============================================================================ base client

class BaseLLM:
    provider = "base"

    def __init__(self, cfg: LLMConfig, budget: BudgetTracker):
        self.cfg = cfg
        self.budget = budget
        self.price = cfg.pricing[cfg.model]

    def new_conversation(self, system: str, user: str) -> Conversation:
        return Conversation(self.provider, system, user)

    def cost(self, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float:
        """input_tokens = uncached input tokens (cache reads/writes counted separately)."""
        p = self.price
        read_rate = p.cached_input_per_1m if p.cached_input_per_1m is not None else p.input_per_1m
        write_rate = p.cache_write_per_1m if p.cache_write_per_1m is not None else p.input_per_1m
        return (input_tokens * p.input_per_1m + cache_read * read_rate + cache_write * write_rate
                + output_tokens * p.output_per_1m) / 1e6

    def _precheck(self, conv: Conversation, tools: list[dict]) -> None:
        chars = len(_dumps(conv.messages)) + len(conv.system) + len(_dumps(tools))
        est_in = chars // 3 + 50  # conservative (~3 chars/token), priced as uncached input
        est_out = self.cfg.max_output_tokens
        self.budget.check(self.cost(est_in, est_out), est_in + est_out)  # raises BudgetExceeded

    def _log(self, transcript: Path, tag: str, request: dict, response: Any, usage: dict, cost: float,
             latency: float, attempt: int = 1) -> None:
        append_jsonl(transcript, {
            "at": now_iso(), "tag": tag, "provider": self.provider, "attempt": attempt, "latency_s": round(latency, 2),
            "request": json.loads(_dumps(request)), "response": json.loads(_dumps(response)),
            "usage": usage, "cost_usd": round(cost, 6),
            "budget_after": {"usd": round(self.budget.usd, 6), "tokens": self.budget.tokens},
        })

    def step(self, conv: Conversation, tools: list[dict], transcript: Path, tag: str = "") -> LLMResponse:
        raise NotImplementedError

    def _log_stop(self, transcript: Path, tag: str, e: Exception, why: str, hint: float | None) -> None:
        append_jsonl(transcript, {"at": now_iso(), "tag": tag, "provider": self.provider, "provider_stop": why,
                                  "wait_hint_s": hint, "error": f"{type(e).__name__}: {e}"[:1000],
                                  "error_body": getattr(e, "body", None)})

    def _call(self, fn, sdk: Any, transcript: Path, tag: str) -> tuple[Any, int, int]:
        """Call `fn()` with our own retry loop (the SDK's is disabled) so every retry is counted and logged.
        Retries 429 / 5xx / connection errors up to cfg.max_retries; waits retry-after when the server sends it.
        Returns (response, retries, rate_limit_retries)."""
        transient = (sdk.RateLimitError, sdk.APIConnectionError, sdk.InternalServerError, ProviderTransientError)
        retries = rl = 0
        while True:
            try:
                return fn(), retries, rl
            except transient as e:
                is_rl = isinstance(e, sdk.RateLimitError)
                hint = _wait_hint(e)
                text = _err_text(e).lower()
                if is_rl and (is_daily_limit(text) or (hint is not None and hint > LONG_WAIT_S)):
                    self._log_stop(transcript, tag, e, "daily_limit", hint)
                    raise ProviderLimitExceeded(f"daily request limit reached ({str(e)[:300]}); "
                                                f"resets in {hint / 3600:.1f} h" if hint else
                                                f"daily request limit reached ({str(e)[:300]})") from e
                if retries >= self.cfg.max_retries:
                    self._log_stop(transcript, tag, e, "retries_exhausted", hint)
                    cls = ProviderLimitExceeded if is_rl else ProviderUnavailable
                    raise cls(f"gave up after {retries} retries: {type(e).__name__}: {str(e)[:300]}") from e
                wait = min(max(hint if hint is not None else 2.0 ** (retries + 1), 1.0), 90.0)
                retries += 1
                rl += int(is_rl)
                append_jsonl(transcript, {"at": now_iso(), "tag": tag, "provider": self.provider, "retry": retries,
                                          "rate_limit": is_rl, "wait_s": wait,
                                          "error": f"{type(e).__name__}: {e}"[:1000]})
                logger.info(f"{tag}: {'rate limited' if is_rl else type(e).__name__}, retry {retries} in {wait:.0f}s")
                time.sleep(wait)


# ============================================================================ OpenAI-compatible

class OpenAICompatLLM(BaseLLM):
    provider = "openai"

    def __init__(self, cfg: LLMConfig, budget: BudgetTracker):
        super().__init__(cfg, budget)
        import openai
        base_url = cfg.base_url or "https://api.openai.com/v1"
        key = os.environ.get(cfg.api_key_env) or ("ollama" if "11434" in base_url else None)
        if not key:
            raise RuntimeError(f"environment variable {cfg.api_key_env} is not set (put it in .env)")
        self._openai = openai
        self.openrouter = "openrouter.ai" in base_url
        self.client = openai.OpenAI(api_key=key, base_url=base_url, timeout=cfg.request_timeout_s,
                                    max_retries=0)  # retries are done (and counted) in BaseLLM._call

    def step(self, conv: Conversation, tools: list[dict], transcript: Path, tag: str = "") -> LLMResponse:
        self._precheck(conv, tools)
        kwargs: dict[str, Any] = {"model": self.cfg.model, "messages": conv.messages,
                                  "max_completion_tokens": self.cfg.max_output_tokens}
        if tools:
            kwargs["tools"] = tools
            kwargs["parallel_tool_calls"] = False
        if self.cfg.temperature is not None:
            kwargs["temperature"] = self.cfg.temperature
        if self.cfg.seed is not None:
            kwargs["seed"] = self.cfg.seed
        if self.cfg.reasoning_effort:
            if self.openrouter:  # OpenRouter's unified reasoning parameter
                kwargs["extra_body"] = {"reasoning": {"effort": self.cfg.reasoning_effort}}
            else:
                kwargs["reasoning_effort"] = self.cfg.reasoning_effort

        def call():
            r = self.client.chat.completions.create(**kwargs)
            err = getattr(r, "error", None) or (r.model_extra or {}).get("error")
            if err or not r.choices or r.choices[0].finish_reason == "error":
                raise ProviderTransientError(f"error payload in 200 response: {str(err)[:500]}")
            return r

        t0 = time.time()
        try:
            resp, retries, rl = self._call(call, self._openai, transcript, tag)
        except self._openai.APIError as e:
            body = getattr(e, "body", None)
            err = body.get("error", body) if isinstance(body, dict) else {}
            err = err if isinstance(err, dict) else {}
            append_jsonl(transcript, {"at": now_iso(), "tag": tag, "provider": self.provider,
                                      "error": f"{type(e).__name__}: {e}"[:2000], "error_body": body})
            if isinstance(e, self._openai.BadRequestError) and err.get("code") == "tool_use_failed":
                raise ToolCallRejected(str(err.get("message") or e), err.get("failed_generation")) from e
            if getattr(e, "status_code", None) in (402, 404):  # no credits / model or endpoint gone
                raise ProviderUnavailable(f"{type(e).__name__}: {str(e)[:400]}") from e
            raise
        latency = time.time() - t0
        served = (resp.model or "").removeprefix("models/")  # Gemini may prefix "models/"
        if served and not served.removesuffix(":free").startswith(self.cfg.model.removesuffix(":free")):
            append_jsonl(transcript, {"at": now_iso(), "tag": tag, "provider": self.provider,
                                      "provider_stop": "model_mismatch", "served_model": served})
            raise ProviderModelMismatch(f"requested {self.cfg.model} but {served} answered; not using it")
        choice = resp.choices[0]
        msg = choice.message
        u = resp.usage
        total_in = u.prompt_tokens if u else 0
        out_tok = u.completion_tokens if u else 0
        cached = (u.prompt_tokens_details.cached_tokens or 0) if (u and u.prompt_tokens_details) else 0
        cost = self.cost(total_in - cached, out_tok, cache_read=cached)
        self.budget.add(cost, total_in, out_tok)
        fn_calls = [tc for tc in (msg.tool_calls or []) if tc.type == "function"]
        calls = [ToolCall(tc.id, tc.function.name, tc.function.arguments or "{}") for tc in fn_calls]
        assistant: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        if calls:
            # provider extras are sent back unchanged (Gemini 3: extra_content.google.thought_signature is required
            # on the next turn, otherwise function calling fails with a 400)
            assistant["tool_calls"] = [{**(tc.model_extra or {}), "id": c.id, "type": "function",
                                        "function": {"name": c.name, "arguments": c.arguments}}
                                       for tc, c in zip(fn_calls, calls, strict=True)]
        if msg.model_extra and msg.model_extra.get("extra_content"):
            assistant["extra_content"] = msg.model_extra["extra_content"]
        conv.messages.append(assistant)
        usage = {"input_tokens": total_in, "output_tokens": out_tok, "cached_tokens": cached,
                 "system_fingerprint": resp.system_fingerprint, "retries": retries, "rate_limit_retries": rl,
                 "served_model": served, "served_by": (resp.model_extra or {}).get("provider")}
        self._log(transcript, tag, kwargs, resp, usage, cost, latency)
        return LLMResponse(msg.content, calls, choice.finish_reason, total_in, out_tok, cached, cost,
                           retries=retries, rate_limit_retries=rl)


# ============================================================================ Anthropic (Claude)

def to_anthropic_tools(tools: list[dict]) -> list[dict]:
    """OpenAI function-tool schemas -> Anthropic tool definitions."""
    out = []
    for t in tools:
        f = t["function"]
        out.append({"name": f["name"], "description": f.get("description", ""),
                    "input_schema": f.get("parameters") or {"type": "object", "properties": {}}})
    return out


class AnthropicLLM(BaseLLM):
    provider = "anthropic"

    def __init__(self, cfg: LLMConfig, budget: BudgetTracker):
        super().__init__(cfg, budget)
        import anthropic
        self._anthropic = anthropic
        kw: dict[str, Any] = {"timeout": float(cfg.request_timeout_s), "max_retries": 0}  # see BaseLLM._call
        if cfg.base_url:
            kw["base_url"] = cfg.base_url
        # Credentials: ANTHROPIC_API_KEY (from .env / shell) or an `ant auth login` profile, resolved by the SDK.
        self.client = anthropic.Anthropic(**kw)

    def step(self, conv: Conversation, tools: list[dict], transcript: Path, tag: str = "") -> LLMResponse:
        self._precheck(conv, tools)
        kwargs: dict[str, Any] = {
            "model": self.cfg.model, "max_tokens": self.cfg.max_output_tokens,
            "system": conv.system, "messages": conv.messages,
        }
        if tools:
            kwargs["tools"] = to_anthropic_tools(tools)
        if self.cfg.prompt_caching:
            kwargs["cache_control"] = {"type": "ephemeral"}  # automatic caching of the growing prefix
        if self.cfg.reasoning_effort:
            kwargs["output_config"] = {"effort": self.cfg.reasoning_effort}
        if self.cfg.thinking_display:
            kwargs["thinking"] = {"type": "adaptive", "display": self.cfg.thinking_display}
        t0 = time.time()
        try:
            resp, retries, rl = self._call(lambda: self.client.messages.create(**kwargs), self._anthropic,
                                           transcript, tag)
        except self._anthropic.APIError as e:
            append_jsonl(transcript, {"at": now_iso(), "tag": tag, "provider": self.provider,
                                      "error": f"{type(e).__name__}: {e}"[:2000],
                                      "request_id": getattr(e, "request_id", None)})
            raise
        latency = time.time() - t0
        u = resp.usage
        in_tok, out_tok = u.input_tokens or 0, u.output_tokens or 0
        c_read, c_write = u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0
        cost = self.cost(in_tok, out_tok, cache_read=c_read, cache_write=c_write)
        self.budget.add(cost, in_tok + c_read + c_write, out_tok)
        conv.messages.append({"role": "assistant", "content": resp.content})  # unchanged (thinking blocks too)
        usage = {"input_tokens": in_tok, "cache_read_input_tokens": c_read, "cache_creation_input_tokens": c_write,
                 "output_tokens": out_tok, "stop_reason": resp.stop_reason, "request_id": resp._request_id,
                 "retries": retries, "rate_limit_retries": rl}
        self._log(transcript, tag, kwargs, resp, usage, cost, latency)
        if resp.stop_reason == "refusal":
            details = resp.stop_details.model_dump() if getattr(resp, "stop_details", None) else None
            raise LLMRefusal(f"model refused (stop_details={details})")
        text = "\n".join(b.text for b in resp.content if b.type == "text") or None
        calls = [ToolCall(b.id, b.name, json.dumps(b.input)) for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason == "max_tokens" and calls:
            logger.warning(f"{tag}: output hit max_tokens with tool calls; inputs may be truncated")
        return LLMResponse(text, calls, resp.stop_reason, in_tok + c_read + c_write, out_tok, c_read, cost,
                           cache_write_tokens=c_write, retries=retries, rate_limit_retries=rl)


def make_llm(cfg: LLMConfig, budget: BudgetTracker) -> BaseLLM:
    if cfg.provider == "anthropic":
        return AnthropicLLM(cfg, budget)
    return OpenAICompatLLM(cfg, budget)


# backwards-compatible name used by the CLI
LLMClient = make_llm
