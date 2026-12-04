"""Phase 2 item 2.8 (P1-14 / S4-12): egress failure is a failover error.

`_check_egress` used to raise ValueError, which the failover chain treats
as a hard abort — one unlisted gateway host killed the whole chain even
though the next provider was allow-listed. Now it raises
ProviderUnavailable (and `_is_failover_error` also treats an egress
ValueError from any provider path as failover), so the chain moves on.
The egress reason stays in the message, and no request — and no API key
— ever reaches an unlisted host.
"""
from __future__ import annotations

import httpx
import pytest

from app import config
from app.providers.errors import ProviderUnavailable
from app.providers.fallback_chain import FallbackProviderChain
from app.providers.openai_compatible import OpenAICompatibleProvider


def _blocked_provider(monkeypatch):
    """An OpenAI-compatible provider whose host is not allow-listed,
    with a transport that fails loudly if any request is attempted."""
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", [])

    def _no_call(request):
        raise AssertionError(f"no request may reach an unlisted host, got {request.url}")

    return OpenAICompatibleProvider(
        api_key="hms-super-secret-token",
        base_url="https://gateway.example.com/v1",
        model="m",
        transport=httpx.MockTransport(_no_call),
    )


class _StubProvider:
    """Minimal provider stub for the chain: succeeds with a fixed answer."""

    def __init__(self, answer: str = "stub-ok") -> None:
        self._answer = answer
        self.last_usage: dict = {}
        self.last_latency_ms = 1
        self.last_model = "stub"
        self.last_status = 200
        self.fallback_reason = None

    def name(self) -> str:
        return "stub"

    def chat_call(self, prompt, history=None, system_prompt=None) -> str:
        return self._answer


class _BoomProvider(_StubProvider):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self._exc = exc

    def chat_call(self, prompt, history=None, system_prompt=None) -> str:
        raise self._exc


def test_28_check_egress_raises_provider_unavailable_not_value_error(monkeypatch):
    provider = _blocked_provider(monkeypatch)
    with pytest.raises(ProviderUnavailable, match="egress allow-list"):
        provider._check_egress()
    # And the PRIVAGENT_ALLOWED_DOMAINS hint is kept in the message.
    with pytest.raises(ProviderUnavailable, match="PRIVAGENT_ALLOWED_DOMAINS"):
        provider._check_egress()


def test_28_chain_fails_over_past_egress_blocked_provider(monkeypatch):
    blocked = _blocked_provider(monkeypatch)
    chain = FallbackProviderChain([blocked, _StubProvider("second-ok")])
    assert chain.chat_call("hi") == "second-ok"
    assert chain.last_provider == "stub"


def test_28_single_blocked_provider_reports_all_failed_with_egress_reason(monkeypatch):
    blocked = _blocked_provider(monkeypatch)
    chain = FallbackProviderChain([blocked])
    with pytest.raises(ProviderUnavailable, match="egress allow-list"):
        chain.chat_call("hi")


def test_28_egress_value_error_from_a_provider_is_also_failover():
    # Belt-and-braces: a provider path that still raises the old egress
    # ValueError must fail over instead of aborting the chain.
    chain = FallbackProviderChain([
        _BoomProvider(ValueError("host is not on the egress allow-list")),
        _StubProvider("second-ok"),
    ])
    assert chain.chat_call("hi") == "second-ok"


def test_28_non_egress_value_error_still_propagates_hard():
    chain = FallbackProviderChain([
        _BoomProvider(ValueError("some other bug")),
        _StubProvider("second-ok"),
    ])
    with pytest.raises(ValueError, match="some other bug"):
        chain.chat_call("hi")
