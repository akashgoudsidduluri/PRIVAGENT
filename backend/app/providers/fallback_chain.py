"""Failover chain across configured LLM providers.

Tries the primary provider first and automatically fails over across
configured fallbacks (e.g. Antseed -> Groq -> custom OpenAI-compatible)
on insufficient credits, rate limits, timeouts, temporary errors, or
non-JSON planner output. Never falls back to mock and never swallows
security/egress ValueError rejections.
"""
from __future__ import annotations

from typing import Any, Optional

from ..privacy import PrivacyFilteredPayload
from .errors import ProviderUnavailable
from .limits import log_provider_call, provider_logger


class FallbackProviderChain:
    """Ordered provider failover wrapper preserving mission state."""

    def __init__(self, providers: list[Any]) -> None:
        if not providers:
            raise ValueError("FallbackProviderChain requires at least one provider.")
        self._providers = list(providers)
        primary = self._providers[0]
        self.provider_name = getattr(primary, "provider_name", "chain")
        self.last_usage: dict[str, Any] = {}
        self.last_latency_ms: Optional[int] = None
        self.last_provider: str = primary.name() if hasattr(primary, "name") else type(primary).__name__
        self.last_model: str = getattr(primary, "last_model", "") or getattr(primary, "_model", "")
        self.last_status: Optional[int] = None
        self.fallback_reason: Optional[str] = None

    def name(self) -> str:
        return self.last_provider or self._providers[0].name()

    def list_models(self) -> list[str]:
        return self._providers[0].list_models()

    def _copy_telemetry(self, provider: Any, fallback_reason: Optional[str]) -> None:
        self.last_usage = dict(getattr(provider, "last_usage", {}) or {})
        self.last_latency_ms = getattr(provider, "last_latency_ms", None)
        prov_name = getattr(provider, "last_provider", None) or (
            provider.name() if hasattr(provider, "name") else type(provider).__name__
        )
        self.last_provider = prov_name
        self.last_model = getattr(provider, "last_model", "") or getattr(provider, "_model", "")
        self.last_status = getattr(provider, "last_status", 200)
        self.fallback_reason = fallback_reason or getattr(provider, "fallback_reason", None)
        provider_logger.info(
            "ACTIVE_PROVIDER provider=%s model=%s latency=%sms%s",
            self.last_provider,
            self.last_model or "unknown",
            self.last_latency_ms if self.last_latency_ms is not None else "?",
            f" fallback={self.fallback_reason}" if self.fallback_reason else "",
        )

    @staticmethod
    def _is_failover_error(exc: Exception) -> bool:
        if isinstance(exc, (ProviderUnavailable, RuntimeError)):
            return True
        if isinstance(exc, ValueError) and str(exc).startswith("PLAN_INVALID:"):
            return True
        return False

    def _run_with_failover(self, method_name: str, call_fn) -> Any:
        errors: list[str] = []
        last_exc: Exception | None = None
        total = len(self._providers)
        for idx, prov in enumerate(self._providers):
            p_label = prov.name() if hasattr(prov, "name") else type(prov).__name__
            if method_name == "chat_call" and not hasattr(prov, "chat_call"):
                continue
            try:
                result = call_fn(prov)
                fb_reason = f"failed over from {', '.join(errors)}" if errors else None
                self._copy_telemetry(prov, fb_reason)
                return result
            except Exception as exc:
                if not self._is_failover_error(exc):
                    raise
                last_exc = exc
                short_err = f"{p_label} ({str(exc)[:140]})"
                errors.append(short_err)
                if idx + 1 < total:
                    next_prov = self._providers[idx + 1]
                    next_label = next_prov.name() if hasattr(next_prov, "name") else type(next_prov).__name__
                    reason = f"{p_label} failed ({str(exc)[:140]}); failing over to {next_label}"
                    provider_logger.warning("PROVIDER_FAILOVER %s", reason)
                    try:
                        log_provider_call(
                            provider=p_label,
                            model=getattr(prov, "_model", "") or "unknown",
                            request_duration_ms=getattr(prov, "last_latency_ms", 0) or 0,
                            token_usage={},
                            http_status=307,
                            fallback_reason=reason,
                        )
                    except Exception:
                        pass
        raise ProviderUnavailable(
            f"All configured providers failed: {'; '.join(errors)}"
        ) from last_exc

    def chat_call(
        self,
        prompt: str,
        history: Optional[list[dict[str, Any]]] = None,
        system_prompt: Optional[str] = None,
    ) -> str:
        return self._run_with_failover(
            "chat_call",
            lambda p: p.chat_call(prompt, history=history, system_prompt=system_prompt),
        )

    def plan_call(
        self,
        instruction: str,
        payload: PrivacyFilteredPayload,
        history: list[dict[str, Any]],
        working_memory: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._run_with_failover(
            "plan_call",
            lambda p: p.plan_call(instruction, payload, history, working_memory=working_memory),
        )
