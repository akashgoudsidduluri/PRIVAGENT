"""Tests for OpenAI-compatible custom fallback provider & failover chain."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from app import agentLoop
from app.contracts import BrowserObservation
from app.privacy import classify_and_redact
from app.providers.errors import ProviderUnavailable
from app.providers.fallback_chain import FallbackProviderChain
from app.providers.openai_compatible import (
    OpenAICompatibleProvider,
    reset_rate_limits_for_tests,
)


@pytest.fixture(autouse=True)
def _reset_limits():
    reset_rate_limits_for_tests()
    yield
    reset_rate_limits_for_tests()


def _payload(instruction: str = "Open example.com"):
    obs = BrowserObservation(
        tab_id=1,
        url="https://example.com",
        title="Example",
        interactive=[],
        scroll={},
        dpr=1.0,
    )
    payload, _ = classify_and_redact(obs, instruction=instruction)
    return payload


def _ok_plan_json(url: str = "https://example.com/next") -> str:
    return json.dumps({
        "goal": "go next",
        "steps": [
            {
                "why": "navigate forward",
                "action": {
                    "type": "navigate",
                    "risk": "write",
                    "verify": "url changed",
                    "timeoutMs": 5000,
                    "params": {"url": url},
                },
            }
        ],
    })


def test_failover_chain_handles_credits_ratelimit_timeout_and_5xx(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "ALLOWED_DOMAINS", ["akash-antseed.duckdns.org", "100milionseek.top"])

    # 1. Antseed fails with 402 Insufficient Credits
    antseed = OpenAICompatibleProvider(
        api_key="ant-secret-123",
        base_url="https://akash-antseed.duckdns.org/v1",
        model="google/gemma-4-31b-it",
        provider_name="antseed",
        track_cooldown=True,
    )

    class R402:
        status_code = 402
        text = '{"error":{"message":"insufficient credits"}}'
        headers = {}

        def json(self):
            return {"error": {"message": "insufficient credits"}}

    antseed._client.post = lambda *a, **k: R402()  # type: ignore[method-assign]

    # 2. Groq fails with timeout / ProviderUnavailable
    class FailingGroq:
        _model = "openai/gpt-oss-120b"

        def name(self):
            return "groq:openai/gpt-oss-120b"

        def chat_call(self, *a, **k):
            raise ProviderUnavailable("Groq rate limit exceeded")

        def plan_call(self, *a, **k):
            raise ProviderUnavailable("Groq timed out")

    # 3. Custom OpenAI-compatible fallback succeeds with structured JSON plan
    custom = OpenAICompatibleProvider(
        api_key="hms-secret-xyz",
        base_url="https://100milionseek.top/v1",
        model="deepseek-v4.1-flash-free",
        fallback_models=["jev-1.13-free"],
        provider_name="100milionseek",
        rpm_limit=5,
        max_concurrent=5,
        track_cooldown=True,
    )

    class R200:
        status_code = 200
        text = ""
        headers = {}

        def json(self):
            return {
                "choices": [{"message": {"content": _ok_plan_json()}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            }

    custom._client.post = lambda *a, **k: R200()  # type: ignore[method-assign]

    chain = FallbackProviderChain([antseed, FailingGroq(), custom])
    plan = chain.plan_call("go next", _payload(), [])
    assert plan["steps"][0]["action"]["params"]["url"] == "https://example.com/next"
    assert chain.last_provider == "100milionseek:deepseek-v4.1-flash-free"
    assert chain.last_model == "deepseek-v4.1-flash-free"
    assert chain.fallback_reason and "402" in chain.fallback_reason

    # Subsequent step skips cooled-down Antseed immediately without calling post again
    antseed_calls = 0

    def fail_if_called(*a, **k):
        nonlocal antseed_calls
        antseed_calls += 1
        return R402()

    antseed._client.post = fail_if_called  # type: ignore[method-assign]
    plan2 = chain.plan_call("go next again", _payload(), [])
    assert antseed_calls == 0
    assert plan2["goal"] == "go next"


def test_alternative_model_fallback_and_retry_after_cooldown(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "ALLOWED_DOMAINS", ["100milionseek.top"])
    seen_models: list[str] = []

    class R404:
        status_code = 404
        text = '{"error":{"message":"model not found"}}'
        headers = {}

        def json(self):
            return {"error": {"message": "model not found"}}

    class R200:
        status_code = 200
        text = ""
        headers = {}

        def json(self):
            return {"choices": [{"message": {"content": "Hello from alt"}}]}

    p = OpenAICompatibleProvider(
        api_key="hms-secret-xyz",
        base_url="https://100milionseek.top/v1",
        model="deepseek-v4.1-flash-free",
        fallback_models=["jev-1.13-free"],
        provider_name="100milionseek",
        rpm_limit=5,
        max_concurrent=5,
        track_cooldown=True,
    )

    def fake_post(url, headers=None, json=None):
        seen_models.append((json or {}).get("model", ""))
        return R404() if (json or {}).get("model") == "deepseek-v4.1-flash-free" else R200()

    p._client.post = fake_post  # type: ignore[method-assign]
    assert p.chat_call("hi") == "Hello from alt"
    assert seen_models == ["deepseek-v4.1-flash-free", "jev-1.13-free"]
    assert p.last_provider == "100milionseek:jev-1.13-free"
    assert p.last_model == "jev-1.13-free"

    # Respect Retry-After on 429 and avoid retry storms
    class R429:
        status_code = 429
        text = '{"error":{"message":"rate limit"}}'
        headers = {"Retry-After": "45"}

        def json(self):
            return {"error": {"message": "rate limit", "retry_after_s": 45}}

    calls_429 = 0

    def hit_429(*a, **k):
        nonlocal calls_429
        calls_429 += 1
        return R429()

    p._client.post = hit_429  # type: ignore[method-assign]
    with pytest.raises(ProviderUnavailable, match="429"):
        p.chat_call("hi")
    # Account-wide long Retry-After stops immediately without cascading or sleeping
    assert calls_429 == 1
    with pytest.raises(ProviderUnavailable, match="cooldown"):
        p.chat_call("hi again")
    assert calls_429 == 1


def test_rpm_limit_blocks_without_storm(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "ALLOWED_DOMAINS", ["100milionseek.top"])
    p = OpenAICompatibleProvider(
        api_key="hms-secret-xyz",
        base_url="https://100milionseek.top/v1",
        model="deepseek-v4.1-flash-free",
        provider_name="100milionseek",
        rpm_limit=2,
        max_concurrent=5,
        track_cooldown=True,
    )

    class R200:
        status_code = 200
        text = ""
        headers = {}

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    calls = 0

    def ok_post(*a, **k):
        nonlocal calls
        calls += 1
        return R200()

    p._client.post = ok_post  # type: ignore[method-assign]
    assert p.chat_call("1") == "ok"
    assert p.chat_call("2") == "ok"
    with pytest.raises(ProviderUnavailable, match="rate limit"):
        p.chat_call("3")
    assert calls == 2


def test_egress_rejection_not_swallowed_and_key_never_logged(monkeypatch, caplog):
    from app import config

    monkeypatch.setattr(config, "ALLOWED_DOMAINS", [])
    p = OpenAICompatibleProvider(
        api_key="hms-super-secret-token",
        base_url="https://100milionseek.top/v1",
        model="deepseek-v4.1-flash-free",
        provider_name="100milionseek",
    )
    chain = FallbackProviderChain([p])
    with caplog.at_level(logging.INFO, logger="privagent.providers"):
        # 2.8 (P1-14/S4-12): the egress rejection is now a
        # ProviderUnavailable failover error, not a hard ValueError —
        # a single-provider chain reports "all providers failed" with
        # the egress reason kept in the message, and the key is still
        # never sent or logged.
        with pytest.raises(ProviderUnavailable, match="egress allow-list"):
            chain.chat_call("hi")
    assert "hms-super-secret-token" not in caplog.text


def test_provider_for_config_builds_antseed_groq_custom_chain(monkeypatch):
    from app import config
    from app.providers import provider_settings

    provider_settings.reset_for_tests()
    monkeypatch.setattr(config, "PLANNER_LOCAL_ONLY", False)
    monkeypatch.setattr(config, "PLANNER_LOCAL_FIRST", False)
    monkeypatch.setattr(config, "PROVIDER", "antseed")
    monkeypatch.setattr(config, "PROVIDER_EXPLICIT_MOCK", False)
    monkeypatch.setattr(config, "ANTSEED_API_KEY_ENV", "ant-k")
    monkeypatch.setattr(config, "ANTSEED_BASE_URL", "https://akash-antseed.duckdns.org/v1")
    monkeypatch.setattr(config, "ANTSEED_MODEL", "google/gemma-4-31b-it")
    monkeypatch.setattr(config, "GROQ_API_KEY", "groq-k")
    monkeypatch.setattr(config, "CUSTOM_FALLBACK_NAME", "100milionseek")
    monkeypatch.setattr(config, "CUSTOM_FALLBACK_BASE_URL", "https://100milionseek.top/v1")
    monkeypatch.setattr(config, "CUSTOM_FALLBACK_API_KEY", "hms-k")
    monkeypatch.setattr(config, "CUSTOM_FALLBACK_MODEL", "deepseek-v4.1-flash-free")
    monkeypatch.setattr(config, "CUSTOM_FALLBACK_ALT_MODEL", "jev-1.13-free")

    prov = agentLoop._provider_for_config()
    assert isinstance(prov, FallbackProviderChain)
    assert [p.name() for p in prov._providers] == [
        "antseed:google/gemma-4-31b-it",
        "groq:openai/gpt-oss-120b",
        "100milionseek:deepseek-v4.1-flash-free",
    ]


def test_completed_browser_action_is_not_repeated_after_failover():
    history = [
        {
            "step": 1,
            "action": {"type": "navigate", "params": {"url": "https://example.com/start"}},
            "result_ok": True,
        }
    ]
    repeated = {"type": "navigate", "params": {"url": "https://example.com/start"}}
    assert agentLoop._is_redundant_completed_action(repeated, history, "https://example.com/start") is True
