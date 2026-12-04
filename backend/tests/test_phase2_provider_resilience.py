"""Phase 2 item 2.14 (P2-21 / S4-13/14/15): provider resilience.

(a) The failover chain is deadline-aware: a total budget bounds the
whole chain call and each provider's timeout is capped at
min(max_per_provider_s, remaining budget).
(b) build_prompt / normalize_history enforce a total prompt budget,
dropping lowest-priority sections first and logging what was dropped.
(c) GroqProvider no longer falls back to Gemini internally — the chain
owns failover (the updated tests in test_provider_failover.py pin the
removal; this file pins chat_call too).
"""
from __future__ import annotations

import logging
import time

import pytest

from app.contracts import BrowserObservation
from app.planner import PROMPT_BUDGET_CHARS, build_prompt
from app.privacy import classify_and_redact
from app.providers.errors import ProviderUnavailable
from app.providers.fallback_chain import FallbackProviderChain
from app.providers.history import normalize_history


def _payload():
    obs = BrowserObservation(
        tab_id=1, url="https://example.com", title="Example",
        interactive=[], scroll={}, dpr=1.0,
    )
    payload, _ = classify_and_redact(obs, instruction="test")
    return payload


class _StubProvider:
    """Chain stub: records the _timeout_s seen during the call."""

    def __init__(self, answer: str = "stub-ok", timeout_s: float = 120.0,
                 fail_with: Exception | None = None, sleep_s: float = 0.0) -> None:
        self._answer = answer
        self._timeout_s = timeout_s
        self._fail_with = fail_with
        self._sleep_s = sleep_s
        self.seen_timeout_s: list[float] = []
        self.last_usage: dict = {}
        self.last_latency_ms = 1
        self.last_model = "stub"
        self.last_status = 200
        self.fallback_reason = None

    def name(self) -> str:
        return "stub"

    def chat_call(self, prompt, history=None, system_prompt=None) -> str:
        self.seen_timeout_s.append(self._timeout_s)
        if self._sleep_s:
            time.sleep(self._sleep_s)
        if self._fail_with is not None:
            raise self._fail_with
        return self._answer


# ---------------------------------------------------------------------------
# (a) deadline-aware chain
# ---------------------------------------------------------------------------

def test_214_per_provider_timeout_is_capped():
    chain = FallbackProviderChain([_StubProvider()], budget_s=60.0, max_per_provider_s=20.0)
    stub = chain._providers[0]
    assert chain.chat_call("hi") == "stub-ok"
    assert stub.seen_timeout_s == [20.0], "120s provider timeout must be capped at 20s"
    assert stub._timeout_s == 120.0, "original timeout must be restored after the call"
    assert chain.last_timeout_cap_s == 20.0


def test_214_per_provider_timeout_capped_by_remaining_budget():
    chain = FallbackProviderChain([_StubProvider()], budget_s=60.0, max_per_provider_s=20.0)
    stub = chain._providers[0]
    chain._run_with_failover("chat_call", lambda p: p.chat_call("hi"), budget_s=5.0)
    assert stub.seen_timeout_s == pytest.approx([5.0], abs=0.01), "remaining budget (5s) caps below the 20s max"
    assert stub._timeout_s == 120.0


def test_214_timeout_restored_after_provider_failure():
    failing = _StubProvider(fail_with=ProviderUnavailable("boom"))
    chain = FallbackProviderChain([failing, _StubProvider("second-ok")])
    assert chain.chat_call("hi") == "second-ok"
    assert failing._timeout_s == 120.0, "cap must be restored even when the provider fails"


def test_214_chain_stops_when_budget_is_exhausted():
    slow_fail = _StubProvider(fail_with=ProviderUnavailable("slow boom"), sleep_s=0.25)
    second = _StubProvider("second-ok")
    chain = FallbackProviderChain([slow_fail, second], budget_s=0.1, max_per_provider_s=20.0)
    with pytest.raises(ProviderUnavailable, match="failover budget exhausted"):
        chain.chat_call("hi")
    assert second.seen_timeout_s == [], "second provider must never be tried after budget exhaustion"


def test_214_small_timeout_is_not_raised_by_the_cap():
    chain = FallbackProviderChain([_StubProvider(timeout_s=5.0)])
    stub = chain._providers[0]
    assert chain.chat_call("hi") == "stub-ok"
    assert stub.seen_timeout_s == [5.0], "a 5s timeout stays 5s under a 20s cap"
    assert chain.last_timeout_cap_s is None


# ---------------------------------------------------------------------------
# (b) prompt budget
# ---------------------------------------------------------------------------

def test_214_normalize_history_drops_oldest_turns_first():
    history = [
        {"role": "user", "content": "first-" + "a" * 100},
        {"role": "assistant", "content": "second-" + "b" * 100},
        {"role": "user", "content": "third-" + "c" * 100},
    ]
    kept = normalize_history(history, max_chars=250)
    assert len(kept) == 2
    assert kept[0]["content"].startswith("second-")
    assert kept[1]["content"].startswith("third-")


def test_214_normalize_history_middle_truncates_single_overlong_turn():
    history = [{"role": "user", "content": "HEAD-" + "x" * 500 + "-TAIL"}]
    kept = normalize_history(history, max_chars=100)
    assert len(kept) == 1
    assert len(kept[0]["content"]) <= 100
    assert kept[0]["content"].startswith("HEAD-")
    assert "[...truncated...]" in kept[0]["content"]
    assert kept[0]["content"].endswith("-TAIL")


def test_214_normalize_history_default_limit_unchanged():
    history = [{"role": "user", "content": f"turn {i}"} for i in range(10)]
    kept = normalize_history(history)
    assert len(kept) == 6
    assert kept[0]["content"] == "turn 4"


def test_214_build_prompt_drops_lowest_priority_sections_first(monkeypatch, caplog):
    payload = _payload()
    payload.ocr_text = "OCR-" + "o" * 5000
    working_memory = {
        "long_memory": {"facts": [{"category": "x", "text": "FACT-" + "f" * 5000}]},
        "tabs": [{"tab_id": 1, "title": "TAB-" + "t" * 5000}],
        "tool_results": ["RESULT-" + "r" * 5000],
        "session_memory": {"note": "SESS-" + "s" * 5000},
        "user_preferences": {"theme": "PREF-" + "p" * 5000},
    }
    import app.planner as planner_mod
    monkeypatch.setattr(planner_mod, "PROMPT_BUDGET_CHARS", 6000)
    with caplog.at_level(logging.WARNING, logger="privagent.planner"):
        prompt = build_prompt("do the thing", payload, [], working_memory=working_memory)
    assert len(prompt) <= 6000
    assert "do the thing" in prompt, "instruction is never dropped"
    assert "<page-context" in prompt, "page-context is never dropped"
    assert "OCR-" not in prompt, "ocr-text (priority 2) must drop before tabs/memory"
    assert "TAB-" not in prompt, "task-tabs (priority 3) must drop"
    assert "FACT-" not in prompt, "long-term-memory (priority 4) must drop"
    drops = [r.getMessage() for r in caplog.records if "dropping section" in r.getMessage()]
    assert drops, "drops must be logged"
    drop_order = [d.split("dropping section ")[1].split(":")[0] for d in drops]
    assert drop_order.index("ocr-text") < drop_order.index("task-tabs")
    assert drop_order.index("task-tabs") < drop_order.index("long-term-memory")


def test_214_build_prompt_under_budget_is_unchanged(monkeypatch):
    payload = _payload()
    prompt = build_prompt("do the thing", payload, [])
    assert "do the thing" in prompt
    assert len(prompt) <= PROMPT_BUDGET_CHARS


# ---------------------------------------------------------------------------
# (c) Groq internal Gemini fallback is gone (chat_call)
# ---------------------------------------------------------------------------

def test_214_groq_chat_call_never_constructs_gemini(monkeypatch):
    from app.providers import groq as groq_mod
    from app.providers.groq import GroqProvider

    class _FailClient:
        def post(self, *args, **kwargs):
            raise RuntimeError("groq down")

    provider = GroqProvider(api_key="groq-dummy")
    monkeypatch.setattr(provider, "_client", _FailClient())
    monkeypatch.setattr(groq_mod.config, "GEMINI_API_KEY", "gemini-dummy")

    def _boom(api_key=None, **kwargs):
        raise AssertionError("Groq must not construct a Gemini client (2.14)")

    monkeypatch.setattr("google.genai.Client", _boom)
    with pytest.raises(ProviderUnavailable, match="Conversational call failed"):
        provider.chat_call("hello")
