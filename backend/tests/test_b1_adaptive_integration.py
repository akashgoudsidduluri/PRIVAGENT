"""Stream 1 (B1/B8/H1/H2) — adaptive-retrieval integration tests.

* B1: production planning and execution actually call
  ``select_methods()`` / ``retrieve_observation()``; availability is
  verified at selection time, never assumed.
* B8: headless (isolated) ticks do not depend on the extension;
  extension-driven actions refuse cleanly when it is disconnected.
* H1: the live ``extension_connected`` boolean reaches every planner
  prompt path, and browser intents are short-circuited before
  planning when disconnected.
* H2: one-off price checks and scheduled price ticks return a price
  (or an honest "unavailable" naming both failure reasons) through
  the real paths on HTTP failure, via the browser leg — never a
  schedule + link, never a PPTX.

Labels: selection / refusal tests are pure UNIT tests. Ladder and
tick tests run against a local FIXTURE server on 127.0.0.1 with
headless Chromium from the Playwright cache. No test here claims a
live store run.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adaptive_retrieval import (
    RetrievalMethod,
    retrieve_observation,
    select_methods,
    select_methods_for_task,
)
from app.hub import TaskRecord, hub as real_hub
from app.planner import build_prompt, plan_from_observation
from app.privacy import PrivacyFilteredPayload
from app.providers.mock import MockProvider
from app.task_types import TaskType, background_browser_decision

# ---------------------------------------------------------------------------
# Fixture server (same failure shapes as test_adaptive_retrieval).
# ---------------------------------------------------------------------------

_JS_PRODUCT_HTML = """<html><head><title>Acme Phone X</title></head>
<body><h1>Acme Phone X</h1><div id="price"></div>
<script>
setTimeout(function(){
  var s = document.createElement('script');
  s.type = 'application/ld+json';
  s.textContent = '{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X", "offers": {"@type": "Offer", "price": "1299", "priceCurrency": "INR"}}';
  document.head.appendChild(s);
  document.getElementById('price').textContent = '\\u20b91,299';
}, 300);
</script></body></html>"""

_STATIC_PRODUCT_HTML = """<html><head><title>Acme Phone X</title>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X",
 "offers": {"@type": "Offer", "price": "4999", "priceCurrency": "INR"}}
</script></head>
<body><h1>Acme Phone X</h1><p>Flagship phone.</p></body></html>"""

_CAPTCHA_HTML = """<html><head><title>Verify</title></head>
<body><h1>Please verify you are human</h1>
<p>Complete the captcha challenge to continue.</p></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test log clean
        pass

    def _send(self, body: str, status: int = 200) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        ua = self.headers.get("User-Agent") or ""
        if self.path.startswith("/static-503"):
            if ua.startswith("PrivAgent-monitor"):
                self._send("<html><body>blocked</body></html>", status=503)
            else:
                self._send(_JS_PRODUCT_HTML)
        elif self.path.startswith("/static-product"):
            self._send(_STATIC_PRODUCT_HTML)
        elif self.path.startswith("/captcha"):
            self._send(_CAPTCHA_HTML)
        else:
            self._send("not found", status=404)


@pytest.fixture(scope="module")
def fixture_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def database(tmp_path, monkeypatch):
    from app import db

    path = str(tmp_path / "b1.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    return path


def _chromium_available() -> bool:
    from app.browser_read import find_chromium

    return find_chromium() is not None


def _payload(url: str = "https://example.com") -> PrivacyFilteredPayload:
    return PrivacyFilteredPayload(
        tab_id=1, url=url, title="t",
        interactive=[], scroll={}, dpr=1.0, elements_original=0, elements_sent=0,
    )


_BROWSER = pytest.mark.skipif(
    not _chromium_available(), reason="no Chromium found for browser reads")


# ---------------------------------------------------------------------------
# B1 — selection verifies availability at selection time.
# ---------------------------------------------------------------------------

def test_b1_select_methods_interactive_disconnected_selects_nothing():
    # Availability verified at selection time: a disconnected
    # extension is never selected as if available.
    assert select_methods(interactive=True, chromium_available=True,
                          extension_connected=False) == []
    assert select_methods(authenticated=True, chromium_available=True,
                          extension_connected=False) == []


def test_b1_select_methods_interactive_connected_selects_extension_only():
    methods = select_methods(interactive=True, chromium_available=True,
                             extension_connected=True)
    assert methods == [RetrievalMethod.EXTENSION]


def test_b1_select_methods_for_task_verifies_chromium_live(monkeypatch):
    monkeypatch.setattr("app.browser_read.find_chromium", lambda: None)
    monkeypatch.setattr(real_hub, "extension_sockets", [])
    methods, avail = select_methods_for_task(
        instruction="check the price of Acme Phone X",
        url="https://example.com/product")
    assert RetrievalMethod.BROWSER not in methods
    assert RetrievalMethod.ACCESSIBILITY not in methods
    assert avail["chromium_available"] is False
    assert avail["extension_connected"] is False
    assert methods[0] == RetrievalMethod.HTTP


def test_b1_select_methods_for_task_interactive_uses_live_extension_state(monkeypatch):
    monkeypatch.setattr(real_hub, "extension_sockets", [object()])
    methods, avail = select_methods_for_task(
        instruction="open the store and click buy", interactive=True)
    assert methods == [RetrievalMethod.EXTENSION]
    assert avail["extension_connected"] is True

    monkeypatch.setattr(real_hub, "extension_sockets", [])
    methods, avail = select_methods_for_task(
        instruction="open the store and click buy", interactive=True)
    assert methods == []
    assert avail["extension_connected"] is False


def test_b1_retrieve_observation_refuses_interactive_when_disconnected(monkeypatch):
    monkeypatch.setattr(real_hub, "extension_sockets", [])
    result = retrieve_observation(
        "https://example.com/product", interactive=True)
    assert result.status == "unavailable"
    assert "extension" in (result.reason or "").lower()
    assert "not connected" in (result.reason or "").lower()
    # No HTTP leg was attempted as a substitute for the session.
    assert all(a.method == RetrievalMethod.EXTENSION for a in result.attempts)


def test_b1_retrieve_observation_refuses_interactive_even_when_connected(monkeypatch):
    # The isolated ladder has no session: even with the extension
    # connected, an interactive task must go through hub.send_action,
    # never through the HTTP/headless legs.
    monkeypatch.setattr(real_hub, "extension_sockets", [object()])
    result = retrieve_observation(
        "https://example.com/product", interactive=True)
    assert result.status == "unavailable"
    assert "extension leg" in (result.reason or "").lower()
    assert all(a.method == RetrievalMethod.EXTENSION for a in result.attempts)


def test_b1_build_prompt_carries_selected_retrieval_methods():
    prompt = build_prompt(
        "check the price", _payload(), [],
        working_memory={
            "retrieval_methods": ["http", "browser"],
            "retrieval_availability": {
                "chromium_available": True,
                "extension_connected": False,
                "ocr_available": False,
            },
        })
    assert "<retrieval-methods" in prompt
    assert "http, browser" in prompt
    assert "browser extension is not connected" in prompt
    # Selected legs are a trusted directive, never part of the
    # untrusted working-memory JSON dump.
    assert '"retrieval_methods"' not in prompt
    assert '"retrieval_availability"' not in prompt


def test_b1_build_prompt_carries_empty_selection_honestly():
    prompt = build_prompt(
        "open the store", _payload(), [],
        working_memory={
            "retrieval_methods": [],
            "retrieval_availability": {"extension_connected": False},
        })
    assert "<retrieval-methods" in prompt
    assert "no retrieval leg" in prompt.lower()


def test_b1_plan_from_observation_selects_methods_when_caller_did_not():
    seen: dict = {}

    class _RecordingProvider(MockProvider):
        def plan_call(self, instruction, payload, history, working_memory=None):
            seen["working_memory"] = dict(working_memory or {})
            return super().plan_call(instruction, payload, history, working_memory)

    plan_from_observation(
        instruction="what is the capital of France?",
        payload=_payload(), provider=_RecordingProvider(), history=[])
    methods = seen["working_memory"].get("retrieval_methods")
    assert methods is not None
    assert methods[0] == "http"
    assert "retrieval_availability" in seen["working_memory"]


def test_b1_real_planner_selects_extension_for_browser_task(monkeypatch):
    from app import agentLoop

    seen: dict = {}

    class _RecordingProvider(MockProvider):
        def plan_call(self, instruction, payload, history, working_memory=None):
            seen["working_memory"] = dict(working_memory or {})
            return super().plan_call(instruction, payload, history, working_memory)

    monkeypatch.setattr(agentLoop, "_provider_for_config", lambda: _RecordingProvider())
    monkeypatch.setattr(real_hub, "extension_sockets", [object()])
    record = TaskRecord(task_id="b1-test", instruction="open example.com")
    record.is_browser_task = True  # type: ignore[attr-defined]
    planner = agentLoop._real_planner(record)
    plan = planner("open example.com",
                   {"tab_id": 1, "url": "https://example.com", "title": "t",
                    "interactive": [], "scroll": {}, "dpr": 1.0,
                    "elements_original": 0, "elements_sent": 0}, [])
    assert seen["working_memory"].get("extension_connected") is True
    assert seen["working_memory"].get("retrieval_methods") == ["extension"]
    assert plan["steps"], "connected extension must still produce a plan"


def test_b1_real_planner_selects_nothing_when_browser_task_disconnected(monkeypatch):
    from app import agentLoop

    seen: dict = {}

    class _RecordingProvider(MockProvider):
        def plan_call(self, instruction, payload, history, working_memory=None):
            seen["working_memory"] = dict(working_memory or {})
            return super().plan_call(instruction, payload, history, working_memory)

    monkeypatch.setattr(agentLoop, "_provider_for_config", lambda: _RecordingProvider())
    monkeypatch.setattr(real_hub, "extension_sockets", [])
    record = TaskRecord(task_id="b1-test-2", instruction="open example.com")
    record.is_browser_task = True  # type: ignore[attr-defined]
    planner = agentLoop._real_planner(record)
    with pytest.raises(ValueError, match="PLAN_INVALID"):
        planner("open example.com",
                {"tab_id": 1, "url": "https://example.com", "title": "t",
                 "interactive": [], "scroll": {}, "dpr": 1.0,
                 "elements_original": 0, "elements_sent": 0}, [])
    assert seen["working_memory"].get("extension_connected") is False
    assert seen["working_memory"].get("retrieval_methods") == []


# ---------------------------------------------------------------------------
# H1 — extension state in every planner path; browser intents refused.
# ---------------------------------------------------------------------------

def test_h1_plan_from_observation_refuses_browser_plan_when_disconnected():
    plan = None
    with pytest.raises(ValueError, match="PLAN_INVALID.*extension.*disconnected"):
        plan = plan_from_observation(
            instruction="open example.com",
            payload=_payload(), provider=MockProvider(), history=[],
            working_memory={"extension_connected": False})
    assert plan is None  # refused, not returned for execution


def test_h1_plan_from_observation_allows_answer_only_plan_when_disconnected():
    class _AnswerOnlyProvider:
        def plan_call(self, instruction, payload, history, working_memory=None):
            return {"goal": instruction, "steps": [],
                    "answer": "The extension is disconnected."}

    plan = plan_from_observation(
        instruction="can you open example.com?",
        payload=_payload(), provider=_AnswerOnlyProvider(), history=[],
        working_memory={"extension_connected": False})
    assert plan.steps == []
    assert "disconnected" in (plan.answer or "")


def test_h1_deterministic_navigate_refused_when_disconnected():
    # "open google.com" is a deterministic navigate plan (no LLM call
    # at all) — the prompt never runs, so the live line cannot save
    # it. The refusal must happen in plan_from_observation itself.
    class _LLMLikeProvider:
        is_llm = True

        def plan_call(self, instruction, payload, history, working_memory=None):
            raise AssertionError("deterministic plan must not reach the provider")

    with pytest.raises(ValueError, match="PLAN_INVALID.*extension.*disconnected"):
        plan_from_observation(
            instruction="open google.com",
            payload=_payload(url=""), provider=_LLMLikeProvider(), history=[],
            working_memory={"extension_connected": False})


def test_h1_plan_from_observation_does_not_guess_extension_state():
    # No extension_connected in working_memory -> no refusal and no
    # live block invented (Stream D pins the no-block behaviour for
    # build_prompt; the same rule holds here).
    prompt = build_prompt("open example.com", _payload(), [],
                          working_memory={"retrieval_methods": ["http"]})
    assert "<live-capability" not in prompt
    plan = plan_from_observation(
        instruction="open example.com",
        payload=_payload(), provider=MockProvider(), history=[],
        working_memory={})
    assert plan.steps, "unverified state must not refuse a plan"


# ---------------------------------------------------------------------------
# B8 — isolated ticks never depend on the extension; extension actions refuse.
# ---------------------------------------------------------------------------

def test_b8_observation_tick_is_isolated_despite_active_task_and_no_extension():
    decision = background_browser_decision(
        task_type=TaskType.OBSERVATION,
        active_user_task=True,
        extension_connected=False,
        chromium_available=True)
    assert decision.allowed is True
    assert decision.mode == "isolated"


def test_b8_background_browser_action_refuses_without_extension():
    decision = background_browser_decision(
        task_type=TaskType.BROWSER_ACTION,
        active_user_task=False,
        extension_connected=False,
        chromium_available=True)
    assert decision.allowed is False
    assert decision.mode == "refuse"


def test_b8_background_browser_action_defers_while_user_task_active(monkeypatch):
    decision = background_browser_decision(
        task_type=TaskType.BROWSER_ACTION,
        active_user_task=True,
        extension_connected=True,
        chromium_available=True)
    assert decision.allowed is False
    assert decision.mode == "defer"


@_BROWSER
def test_b8_monitor_tick_succeeds_with_extension_disconnected(
        monkeypatch, database, fixture_server):
    from app import db
    from app.monitor_check import check_monitor_http

    monkeypatch.setattr(real_hub, "extension_sockets", [])
    mission_id = str(uuid.uuid4())
    with db.get_connection(database) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, title, target_url, trigger_type, schedule_cron, interval_seconds,
                condition_type, condition_params, status, created_at, next_run_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (mission_id, "Acme watch", fixture_server + "/static-503",
             "interval", None, 60, "price_drop",
             json.dumps({"below": 1000}), "active", time.time(), time.time() - 1))
    # First observation is the baseline: no alert yet, and the tick
    # must not fail (or defer) for want of an extension — the HTTP
    # 503 falls through to the headless render in the isolated path.
    event = check_monitor_http(mission_id, fixture_server + "/static-503",
                               db_path=database)
    assert event is None


def test_b8_extension_action_refuses_with_extension_disconnected(monkeypatch):
    monkeypatch.setattr(real_hub, "extension_sockets", [])
    with pytest.raises(RuntimeError, match="EXTENSION_DISCONNECTED"):
        asyncio.run(real_hub.send_action(
            "b8-test", {"type": "observe", "risk": "read",
                        "verify": "x", "timeoutMs": 1000}))


# ---------------------------------------------------------------------------
# H2 — price paths return a price or an honest both-reasons failure.
# ---------------------------------------------------------------------------

@_BROWSER
def test_h2_read_price_once_goes_through_retrieve_observation(fixture_server):
    # The one-off read is the adaptive ladder now: static price from
    # HTTP, 503 price from the browser leg — same answers, one path.
    from app.monitor_check import read_price_once

    static = read_price_once(fixture_server + "/static-product")
    assert static["ok"] is True and static["price"] == 4999.0
    assert static["rendered"] is False
    rendered = read_price_once(fixture_server + "/static-503")
    assert rendered["ok"] is True and rendered["price"] == 1299.0
    assert rendered["rendered"] is True


@_BROWSER
def test_h2_read_price_once_blocked_page_is_honest_failure(fixture_server):
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/captcha")
    assert res["ok"] is False
    assert res["price"] is None
    assert "human_verification" in (res["reason"] or "")
    assert "evade" in (res["reason"] or "")


@_BROWSER
def test_h2_fetch_fallback_raises_on_blocked_page(fixture_server):
    from app.monitor_check import fetch_observation_with_browser_fallback

    with pytest.raises(RuntimeError, match="human_verification"):
        fetch_observation_with_browser_fallback(fixture_server + "/captcha")


@_BROWSER
def test_h2_price_check_names_both_failures_when_both_legs_fail(
        monkeypatch, database, fixture_server):
    from app.continuous_monitoring_companion import handle_price_check

    monkeypatch.setattr("app.browser_read.find_chromium", lambda: None)
    answer = asyncio.run(handle_price_check(
        f"check the price of Acme Phone X on {fixture_server}/static-503",
        chat_id="chat-b1-h2", db_path=database))
    assert answer is not None
    assert "Price unavailable" in answer
    assert "HTTP read failed" in answer
    assert "browser" in answer.lower()
    assert ".pptx" not in answer
    assert "Scheduled" not in answer


@_BROWSER
def test_h2_scheduled_price_tick_names_both_failures_when_both_legs_fail(
        monkeypatch, database, fixture_server):
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job, get_job

    monkeypatch.setattr("app.browser_read.find_chromium", lambda: None)
    monkeypatch.setattr(real_hub, "extension_sockets", [])
    job = create_job(
        f"check the price of Acme Phone X on {fixture_server}/static-503",
        "every 30m", conversation_id="chat-b1-h2-job",
        db_path=database)
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state == "failed"
    assert "HTTP read failed" in (record.message or "")
    assert "browser" in (record.message or "").lower()
    assert ".pptx" not in (record.message or "")
    refreshed = get_job(job["id"], db_path=database)
    assert refreshed["last_artifacts"] == []
