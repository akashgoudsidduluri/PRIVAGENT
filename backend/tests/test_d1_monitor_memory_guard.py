"""Stream D1: a monitoring directive that mentions a known site must
never be answered from memory (memory-first fast-path hijack).

Live failure 2026-12-03: "Alert me when the Logitech MX Master 3S on
Flipkart drops below 9500, check every minute" was answered with the
stored Flipkart description ("Flipkart — flipkart.com, Indian
e-commerce marketplace") and completed in 2.1 s with NO watch
created. Cause: classify_intent (deterministic) calls a monitor
directive NON_BROWSER, recall_fast_path matches "Flipkart" on the
entry's tokens alone, and the fast-path guard only excluded ``remind``
directives. The guard is _memory_fast_path_blocked_by_directive in
app/agentLoop.py; these tests pin it. The live re-run (same prompt
through the real backend + UI) is the end-to-end proof; see
docs/stream-d1-report.md.
"""
import pytest

from app.agentLoop import _memory_fast_path_blocked_by_directive as blocked
from app.agent_memory import AgentMemory, recall_fast_path

MONITOR_FLIPKART = (
    "Alert me when the Logitech MX Master 3S on Flipkart drops below "
    "9500, check every minute"
)
MONITOR_FLIPKART_SHORT = (
    "Watch the Logitech MX Master 3S on Flipkart, alert below 9500 rupees"
)
MONITOR_FIXTURE = (
    "Alert me when the Acme Phone X at http://127.0.0.1:35699/price "
    "drops below 1000, check every minute"
)


def test_monitor_directives_are_blocked_from_memory_fast_path():
    assert blocked(MONITOR_FLIPKART) is True
    assert blocked(MONITOR_FLIPKART_SHORT) is True
    assert blocked(MONITOR_FIXTURE) is True


def test_reminder_still_blocked():
    assert blocked("Remind me to check LeetCode tomorrow") is True


def test_bare_site_asks_are_not_blocked():
    # Memory answering these is the designed behaviour.
    assert blocked("What is Flipkart?") is False
    assert blocked("Tell me about Flipkart") is False


def test_one_off_price_check_is_not_blocked():
    # A fresh memorised price may serve a one-off check; the monitor
    # branch would not claim this turn anyway.
    assert blocked("Check the price of the Logitech MX Master 3S on Flipkart") is False


def test_recall_still_matches_the_site_that_caused_the_hijack():
    # The hazard the guard exists for: with a Flipkart site entry in
    # memory, recall matches the monitor sentence. If this stops
    # matching, the guard is still harmless (it only skips the fast
    # path for monitor directives); if it matches, the guard is what
    # keeps the turn out of memory. Uses an explicit in-memory store
    # so the test never depends on the repo's agent_memory.json.
    import time as _time

    store = AgentMemory.__new__(AgentMemory)
    store.entries = [{
        "id": "site-flipkart", "layer": "semantic", "kind": "site",
        "key": "Flipkart", "title": "Flipkart",
        "aliases": ["flipkart", "flip kart"], "domain": "flipkart.com",
        "url": "https://flipkart.com",
        "summary": "Flipkart — flipkart.com, Indian e-commerce marketplace.",
        "description": "Indian e-commerce marketplace",
        "source": "model_knowledge", "confidence": 0.6,
        "created_at": _time.time(), "updated_at": _time.time(),
        "last_verified_at": None, "ttl_s": 2592000,
        "sensitive": False, "requires_confirmation": False,
    }]
    store.loaded = True
    result = recall_fast_path(MONITOR_FLIPKART, store=store)
    assert result is not None
    assert result["kind"] == "site"
