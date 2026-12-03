"""C2: no silent mock fallback in ``agentLoop._provider_for_config``.

With no LLM key configured and mock not explicitly selected, the
planner provider must raise :class:`ProviderUnavailable` — never
silently serve canned mock answers that look like real AI. Explicit
mock (``NAVIGATOR_PROVIDER=mock`` / ``PROVIDER_EXPLICIT_MOCK``, or a
runtime mock selection via /api/llm/config) still returns
:class:`MockProvider`, and the red MOCK PROVIDER banner stays for
explicit mock only. The local-only path is unchanged.
"""
import importlib

import pytest

from app import agentLoop
from app import config as app_config
from app.agentLoop import TaskRecord
from app.providers import provider_settings
from app.providers.errors import ProviderUnavailable
from app.providers.groq import GroqProvider
from app.providers.mock import MockProvider
from app.providers.ollama import OllamaProvider


@pytest.fixture(autouse=True)
def _no_keys_no_runtime(monkeypatch):
    """No provider keys, no runtime selection, local flags off."""
    provider_settings.reset_for_tests()
    monkeypatch.setattr("app.config.PLANNER_LOCAL_ONLY", False)
    monkeypatch.setattr("app.config.PLANNER_LOCAL_FIRST", False)
    monkeypatch.setattr("app.config.DEEPAI_GATEWAY_KEY", "")
    monkeypatch.setattr("app.config.GROQ_API_KEY", "")
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "")
    monkeypatch.setattr("app.config.ANTSEED_API_KEY_ENV", "")
    yield
    provider_settings.reset_for_tests()


def _no_provider(monkeypatch, provider, *, explicit_mock=False):
    monkeypatch.setattr("app.config.PROVIDER", provider)
    monkeypatch.setattr("app.config.PROVIDER_EXPLICIT_MOCK", explicit_mock)


def test_no_keys_default_mock_raises(monkeypatch):
    # The production default: no keys, PROVIDER defaulted to "mock"
    # because nothing was configured — NOT an explicit mock choice.
    _no_provider(monkeypatch, "mock", explicit_mock=False)
    with pytest.raises(ProviderUnavailable, match="No planner provider is configured"):
        agentLoop._provider_for_config()


@pytest.mark.parametrize("provider", ["groq", "deepai", "gemini", "antseed", "", "bogus"])
def test_no_keys_other_provider_raises(monkeypatch, provider):
    # A selected-but-unkeyed provider, an empty selection, and an
    # unknown name must all fail loudly, never fall through to mock.
    _no_provider(monkeypatch, provider, explicit_mock=False)
    with pytest.raises(ProviderUnavailable, match="No planner provider is configured"):
        agentLoop._provider_for_config()


def test_explicit_mock_returns_mock_provider(monkeypatch):
    _no_provider(monkeypatch, "mock", explicit_mock=True)
    assert isinstance(agentLoop._provider_for_config(), MockProvider)


def test_explicit_mock_wins_over_keys(monkeypatch):
    monkeypatch.setattr("app.config.GROQ_API_KEY", "present-but-ignored")
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "present-but-ignored")
    _no_provider(monkeypatch, "mock", explicit_mock=True)
    assert isinstance(agentLoop._provider_for_config(), MockProvider)


def test_keyed_provider_still_built(monkeypatch):
    # A real provider that CAN be built is still built — the raise
    # only fires when the whole chain comes up empty.
    monkeypatch.setattr("app.config.GROQ_API_KEY", "k-test")
    _no_provider(monkeypatch, "groq", explicit_mock=False)
    assert isinstance(agentLoop._provider_for_config(), GroqProvider)


def test_non_explicit_mock_with_key_falls_through_to_real_provider(monkeypatch):
    # PROVIDER defaulted to "mock" but a key exists: the keyed branch
    # wins over the silent mock, it does not raise.
    monkeypatch.setattr("app.config.GROQ_API_KEY", "k-test")
    _no_provider(monkeypatch, "mock", explicit_mock=False)
    assert isinstance(agentLoop._provider_for_config(), GroqProvider)


def test_explicit_mock_flag_comes_from_env(monkeypatch):
    # config.PROVIDER_EXPLICIT_MOCK tracks the env, not the default.
    monkeypatch.setenv("NAVIGATOR_PROVIDER", "mock")
    monkeypatch.delenv("PRIVAGENT_PLANNER", raising=False)
    try:
        importlib.reload(app_config)
        assert app_config.PROVIDER == "mock"
        assert app_config.PROVIDER_EXPLICIT_MOCK is True
        monkeypatch.setenv("NAVIGATOR_PROVIDER", "groq")
        importlib.reload(app_config)
        assert app_config.PROVIDER == "groq"
        assert app_config.PROVIDER_EXPLICIT_MOCK is False
    finally:
        # Restore the conftest state (suite-wide explicit mock) before
        # reloading, so later tests see the same config as before.
        monkeypatch.setenv("NAVIGATOR_PROVIDER", "mock")
        monkeypatch.delenv("PRIVAGENT_PLANNER", raising=False)
        importlib.reload(app_config)
        assert app_config.PROVIDER_EXPLICIT_MOCK is True


def test_real_planner_surfaces_no_provider_instead_of_mock(monkeypatch):
    # _real_planner builds its provider up front: with no provider
    # configured it raises instead of returning a planner that would
    # answer with canned mock text. The run_task except paths turn
    # this into a failed task with this message in the chat.
    _no_provider(monkeypatch, "mock", explicit_mock=False)
    record = TaskRecord(task_id="no-provider-test", instruction="what is 2+2?")
    with pytest.raises(ProviderUnavailable, match="No planner provider is configured"):
        agentLoop._real_planner(record)


def test_local_only_path_unchanged(monkeypatch):
    # C2 leaves the local-only chain alone: ollama is returned, a
    # cloud selection still raises with the local-only message.
    monkeypatch.setattr("app.config.PLANNER_LOCAL_ONLY", True)
    monkeypatch.setattr("app.config.PROVIDER", "ollama")
    assert isinstance(agentLoop._provider_for_config(), OllamaProvider)
    monkeypatch.setattr("app.config.PROVIDER", "groq")
    with pytest.raises(ProviderUnavailable, match="local-only mode"):
        agentLoop._provider_for_config()
