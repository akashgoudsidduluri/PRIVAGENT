"""Stream 6 (B10 + remaining Medium/Low findings) — regression tests.

Covers, per finding:
* M3 — early returns in ``_run_task_impl`` stamp intent/is_browser_task.
* M4 — email-mission mirror writes route through ``update_email_mission``;
  cancel on an email mission says "Stopped" but only pauses it (never
  deletes behind a pronoun); list-watches never surfaces email mirrors
  as product watches.
* M5 — tick classifier retries once on a non-JSON LLM reply, then marks
  the record degraded and caps the verdict at uncertain; a greeting goes
  through the real parse/fallback path.
* M6/L2/L3 — base URLs derive from the configured base at runtime
  (frontend/extension parts are covered by the frontend + extension
  suites; the planner demo-inbox line is covered here).
* M8 — allow-list warning is surfaced by the status endpoint payload
  (``allowedDomainsConfigured``) the UI reads; fail-open default kept
  deliberately, see ``backend/app/allowlist.py``.
* M9 — operator token storage (sessionStorage, 12 h lifetime) is a
  frontend concern; the 47-site innerHTML audit is pinned by
  ``tests/test_no_innerhtml.py`` plus the audit table in the Stream 6
  report. This file pins the backend half of L1 instead (see below).
* M11 — OAuth pending state survives a backend restart (SQLite,
  encrypted, expiring); token persistence is documented in the report.
* L1 — ``?token=`` works only for artifact GETs; WebSocket auth uses
  the ``Authorization`` header or the ``privagent.v1`` subprotocol
  (token as a second offered protocol), never a query string.
* B10/L4 — xfail/xpass/skip audit dispositions (see the Stream 6
  report for the full table).
"""
from __future__ import annotations

import asyncio
import time

import pytest

from app import agentLoop, db
from app.agentLoop import REMINDER_JOB_PREFIX
from app.hub import TaskRecord


class _MockHub:
    """Minimal hub for driving _run_task_impl early returns."""

    extension_sockets: list = []
    tasks: dict = {}

    def __init__(self):
        self.tasks = {}
        self.extension_sockets = []

    def spawn(self, coro):
        return asyncio.create_task(coro)

    async def broadcast_progress(self, record):
        return None


@pytest.mark.asyncio
async def test_m3_reminder_early_return_stamps_intent(tmp_path, monkeypatch):
    """M3: a fired-reminder receipt returns before classification, but
    the record must still carry intent NON_BROWSER / is_browser_task
    False (previously: intent stayed None and is_browser_task raised
    AttributeError — the durable task_records row recorded no intent).
    """
    path = str(tmp_path / "m3.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    hub = _MockHub()
    monkeypatch.setattr(agentLoop, "real_hub", hub)
    chat = db.create_chat("M3 reminder chat", db_path=path)
    record = TaskRecord(
        task_id="m3-reminder-1",
        instruction=f"{REMINDER_JOB_PREFIX}call mum",
        chat_id=chat["id"],
    )
    hub.tasks[record.task_id] = record
    await agentLoop.run_task(record.task_id)
    assert record.state == "completed"
    assert record.intent == "NON_BROWSER"
    assert record.is_browser_task is False
    with db.get_connection(path) as conn:
        row = conn.execute(
            "SELECT intent FROM task_records WHERE task_id=?",
            (record.task_id,),
        ).fetchone()
    assert row is not None and row["intent"] == "NON_BROWSER"


# ---------------------------------------------------------------------------
# M5 — tick classifier retry + degraded record
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# M4 — email-mission mirror divergence
# ---------------------------------------------------------------------------

def _m4_email_mission(tmp_path, monkeypatch, *, frequency_seconds=600, chat_id="m4-chat"):
    """An email mission + its mirror row in a scratch DB. Returns (mission_id, db_path)."""
    path = str(tmp_path / "m4.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    mission = db.create_email_mission(
        "akash@example.com", provider="gmail",
        frequency_seconds=frequency_seconds,
        conversation_id=chat_id, db_path=path,
    )
    return mission["id"], path


def _m4_mirror_row(mission_id, db_path):
    with db.get_connection(db_path) as conn:
        return dict(conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone())


def _m4_product_watch(db_path, *, title="Price Watch: Test Headphones", interval=3600):
    import time as _time
    import uuid as _uuid

    watch_id = f"watch_{_uuid.uuid4().hex[:12]}"
    with db.get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO monitoring_missions (id, conversation_id, title, target_url,"
            " trigger_type, interval_seconds, condition_type, condition_params,"
            " status, next_run_at, created_at)"
            " VALUES (?, 'm4-chat', ?, 'https://example.com/p', 'interval', ?,"
            " 'below_price', '{\"threshold\": 5000}', 'active', ?, ?)",
            (watch_id, title, interval, _time.time(), _time.time()),
        )
        conn.commit()
    return watch_id


def test_m4_change_detector_refuses_email_mirror(tmp_path, monkeypatch):
    """M4: evaluating an email-mission mirror through the change
    detector must refuse — writing last_state_hash/next_run_at to the
    mirror without syncing email_monitoring_missions is the exact
    divergence update_email_mission exists to prevent."""
    from app.change_detector import evaluate_observation

    mission_id, path = _m4_email_mission(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="email missions are evaluated by the email tick"):
        evaluate_observation(mission_id, {"text": "some new inbox state"}, db_path=path)
    row = _m4_mirror_row(mission_id, path)
    assert row["last_state_hash"] is None
    assert row["last_state_json"] in (None, "", "{}")


def test_m4_relative_interval_routes_through_email_mission(tmp_path, monkeypatch):
    """M4: 'make that check twice as often' on the only active watch —
    an email mission — updates the EMAIL mission (600 -> 300 s) and
    the mirror stays in sync; the mirror row is never written
    directly."""
    from app.continuous_monitoring_companion import handle_continuous_monitoring_instruction

    mission_id, path = _m4_email_mission(tmp_path, monkeypatch)
    answer = asyncio.run(handle_continuous_monitoring_instruction(
        "make that check twice as often", chat_id="m4-chat", db_path=path,
    ))
    email = db.get_email_mission(mission_id, db_path=path)
    assert email is not None and email["frequency_seconds"] == 300, answer
    assert email["status"] == "active"
    mirror = _m4_mirror_row(mission_id, path)
    assert mirror["interval_seconds"] == 300
    assert "email monitoring task" in answer.lower()


def test_m4_list_watches_hides_email_mirror(tmp_path, monkeypatch):
    """M4: 'show my watches' lists product watches only — the email
    mirror never surfaces as a product watch."""
    from app.continuous_monitoring_companion import _handle_watch_list

    mission_id, path = _m4_email_mission(tmp_path, monkeypatch)
    watch_id = _m4_product_watch(path)
    answer = _handle_watch_list("show my watches", "m4-chat", path)
    assert answer is not None
    assert "Test Headphones" in answer
    assert watch_id in answer
    # The mirror itself never appears as a watch row (no mirror id,
    # no account address in a watch line); the note pointing at the
    # Email Intelligence dashboard is the only mention allowed.
    assert mission_id not in answer
    assert "akash@example.com" not in answer
    assert "email monitoring task" in answer.lower()


def test_m4_cancel_email_mission_says_stopped_but_only_pauses(tmp_path, monkeypatch):
    """M4: cancel on an email mission says 'Stopped' (email "stop"
    semantics: nothing further will be scanned) but only PAUSES it —
    the mission is NOT deleted behind a pronoun, and the reply says
    plainly that it is paused, not deleted (Stream C spec:
    test_watch_action_on_email_mirror_syncs_both_rows)."""
    from app.continuous_monitoring_companion import _apply_watch_action

    mission_id, path = _m4_email_mission(tmp_path, monkeypatch)
    row = _m4_mirror_row(mission_id, path)
    answer = _apply_watch_action("cancel", row, path)
    assert "Stopped the email monitoring task" in answer
    assert "paused, not deleted" in answer
    email = db.get_email_mission(mission_id, db_path=path)
    assert email is not None and email["status"] == "paused"
    mirror = _m4_mirror_row(mission_id, path)
    assert mirror["status"] == "paused"


def test_m4_stock_follow_up_never_targets_email_mirror(tmp_path, monkeypatch):
    """M4: a stock-alert follow-up in a chat whose only watch is the
    email mission must not write condition_params to the mirror — it
    reports that there is no product watch to attach it to."""
    from app.continuous_monitoring_companion import _handle_stock_follow_up

    mission_id, path = _m4_email_mission(tmp_path, monkeypatch)
    answer = _handle_stock_follow_up(
        "also tell me if it goes out of stock", "m4-chat", path, history=None,
    )
    assert answer is not None and "don't have a watch" in answer
    mirror = _m4_mirror_row(mission_id, path)
    assert mirror["condition_params"] in ("{}", None)


# ---------------------------------------------------------------------------
# M11 — OAuth in-flight state survives a backend restart
# ---------------------------------------------------------------------------

def _m11_exchange_transport():
    import httpx as _httpx

    def _respond(request):
        if "oauth2.googleapis.com/token" in str(request.url):
            return _httpx.Response(
                200, json={"access_token": "m11-new-access", "refresh_token": "m11-new-refresh"}
            )
        raise AssertionError(f"unexpected live call to {request.url}")

    return _httpx.MockTransport(_respond)


def _m11_manager(tmp_path, *, transport=None, monkeypatch=None):
    import httpx as _httpx

    from app.connectors.oauth import OAuthManager

    # D3: start() now requires stored client credentials (a stored
    # token alone cannot start an authorization). The credentials are
    # set via monkeypatch so they are undone when the test ends.
    if monkeypatch is not None:
        monkeypatch.setenv("PRIVAGENT_GOOGLE_OAUTH_CLIENT_ID", "m11-client")
        monkeypatch.setenv("PRIVAGENT_GOOGLE_OAUTH_CLIENT_SECRET", "m11-secret")
    manager = OAuthManager(
        client=_httpx.Client(transport=transport or _m11_exchange_transport()),
        pending_db_path=str(tmp_path / "m11.sqlite3"),
    )
    manager.set_tokens("google", access_token="m11-access", refresh_token="m11-refresh")
    return manager


def test_m11_pending_state_survives_restart(tmp_path, monkeypatch):
    """M11: start() on one manager instance, complete() on a FRESH
    instance (simulated backend restart) with the same SQLite path —
    the flow completes and the state row is consumed (single-use)."""
    import sqlite3
    from urllib.parse import parse_qs, urlparse

    manager1 = _m11_manager(tmp_path, monkeypatch=monkeypatch)
    try:
        url = manager1.start("google")
        state = parse_qs(urlparse(url).query)["state"][0]
        # The durable row exists, with an expiry in the future and an
        # encrypted (not plaintext) verifier.
        path = str(tmp_path / "m11.sqlite3")
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM oauth_pending_states WHERE state=?", (state,)
            ).fetchone()
        assert row is not None
        assert row["provider"] == "google"
        assert row["expires_at"] > time.time()
        assert row["verifier_enc"]
        # A fresh manager has no in-memory pending state at all.
        manager2 = _m11_manager(tmp_path, monkeypatch=monkeypatch)
        try:
            assert state not in manager2._pending
            manager2.complete("google", "auth-code-123", state)
            assert manager2._tokens.get("google") == "m11-new-access"
            assert manager2._refresh_tokens.get("google") == "m11-new-refresh"
            with sqlite3.connect(path) as conn:
                left = conn.execute(
                    "SELECT COUNT(*) FROM oauth_pending_states WHERE state=?", (state,)
                ).fetchone()[0]
            assert left == 0, "completed state must be consumed, not reusable"
        finally:
            manager2.disconnect("google")
    finally:
        manager1.disconnect("google")


def test_m11_expired_pending_state_is_rejected(tmp_path, monkeypatch):
    """M11: a persisted state past its 600 s expiry is rejected, and
    the expired row is cleaned up — a stale callback cannot complete."""
    import sqlite3
    from urllib.parse import parse_qs, urlparse

    manager1 = _m11_manager(tmp_path, monkeypatch=monkeypatch)
    try:
        url = manager1.start("google")
        state = parse_qs(urlparse(url).query)["state"][0]
        path = str(tmp_path / "m11.sqlite3")
        with sqlite3.connect(path) as conn:
            conn.execute(
                "UPDATE oauth_pending_states SET expires_at=? WHERE state=?",
                (time.time() - 1, state),
            )
            conn.commit()
        manager2 = _m11_manager(tmp_path, monkeypatch=monkeypatch)
        try:
            with pytest.raises(PermissionError, match="invalid or expired"):
                manager2.complete("google", "auth-code-123", state)
        finally:
            manager2.disconnect("google")
    finally:
        manager1.disconnect("google")


def test_m11_tokens_persist_across_restart_via_encrypted_store(monkeypatch):
    """M11 (token persistence, verified): set_tokens on the production
    manager persists to the encrypted secrets store; a fresh manager
    with the env mirror removed re-hydrates the same tokens from the
    store. Tokens DO survive a restart — only the in-flight pending
    state did not, before this fix."""
    from app.connectors.oauth import OAuthManager

    monkeypatch.delenv("PRIVAGENT_GOOGLE_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("PRIVAGENT_GOOGLE_REFRESH_TOKEN", raising=False)
    manager1 = OAuthManager()
    try:
        manager1.set_tokens(
            "google", access_token="m11-persist-access", refresh_token="m11-persist-refresh"
        )
        # Simulate a restart: drop the in-process env mirror; the
        # store is the only remaining copy.
        monkeypatch.delenv("PRIVAGENT_GOOGLE_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("PRIVAGENT_GOOGLE_REFRESH_TOKEN", raising=False)
        manager2 = OAuthManager()
        try:
            assert manager2._tokens.get("google") == "m11-persist-access"
            assert manager2._refresh_tokens.get("google") == "m11-persist-refresh"
        finally:
            manager2.disconnect("google")
    finally:
        manager1.disconnect("google")


def _m5_email(**overrides):
    """A neutral, non-protected, non-promo mail: nothing in it may trip
    the protected fast path or the keyword promo branch, so the verdict
    comes from the LLM path under test."""
    from app.email_intelligence.models import EmailItem

    base = {
        "id": "m5-mail-1",
        "sender": "news@example.com",
        "subject": "Weekly update",
        "snippet": "Here is your weekly update.",
        "body_text": "Hello there, here is your weekly update with nothing urgent.",
    }
    base.update(overrides)
    return EmailItem(**base)


def test_m5_greeting_then_json_retry_succeeds(monkeypatch):
    """M5: a greeting on the first LLM reply is retried once with a
    JSON-only re-prompt; valid JSON on the retry is a real verdict,
    not a degraded fallback. The test monkeypatches the provider
    call itself, so the PYTEST_CURRENT_TEST stub never hides the
    real parse path."""
    import json as _json

    from app.email_intelligence import classifier as cls_mod
    from app.email_intelligence.classifier import _classify_with_llm_or_fallback
    from app.email_intelligence.privacy import prepare_sanitized_email_context

    cls_mod._CLASSIFICATION_CACHE.clear()
    calls = []

    def _fake_llm(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return "Hello! How can I help you today?"
        return _json.dumps({
            "category": "unnecessary",
            "subcategory": "promotional",
            "importance_score": 0.05,
            "unnecessary_confidence": 0.95,
            "reasoning": "Marketing newsletter.",
            "deadline": None,
            "required_action": None,
            "recommended_action": "Eligible for Trash cleanup",
        })

    monkeypatch.setattr(cls_mod, "_invoke_llm_provider", _fake_llm)
    sanitized = prepare_sanitized_email_context(_m5_email())
    raw = _classify_with_llm_or_fallback(sanitized)
    assert len(calls) == 2, "expected one retry after the greeting"
    assert "JSON only" in calls[1], "retry must carry the JSON-only re-prompt"
    assert raw["category"] == "unnecessary"
    assert raw["classifier_degraded"] is False


def test_m5_greeting_twice_degrades_and_caps_uncertain(monkeypatch):
    """M5: a greeting on BOTH attempts (first + JSON-only retry) marks
    the record classifier_degraded:true and caps the verdict at
    uncertain with zero unnecessary-confidence — never trash-eligible."""
    from app.email_intelligence import classifier as cls_mod
    from app.email_intelligence.classifier import classify_email

    cls_mod._CLASSIFICATION_CACHE.clear()
    calls = []

    def _fake_llm(prompt):
        calls.append(prompt)
        return "Hi there! What can I do for you?"

    monkeypatch.setattr(cls_mod, "_invoke_llm_provider", _fake_llm)
    result = classify_email(_m5_email(id="m5-mail-2"))
    assert len(calls) == 2, "expected exactly one retry, then degrade"
    assert result.category == "uncertain"
    assert result.unnecessary_confidence == 0.0
    assert result.classifier_degraded is True


def test_m5_degraded_flag_persists_on_classification_record(tmp_path, monkeypatch):
    """M5: the degraded flag survives onto the persisted
    email_classifications row (classifier_degraded=1), so a later
    reader can tell a capped uncertain verdict from a confident one."""
    from app.email_intelligence import classifier as cls_mod
    from app.email_intelligence.classifier import classify_email

    path = str(tmp_path / "m5.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    cls_mod._CLASSIFICATION_CACHE.clear()
    monkeypatch.setattr(
        cls_mod, "_invoke_llm_provider", lambda prompt: "Hello! How can I help?"
    )
    result = classify_email(_m5_email(id="m5-mail-3"))
    assert result.classifier_degraded is True
    mission = db.create_email_mission(
        "news@example.com", provider="gmail", frequency_seconds=300,
        mission_id="m5-mission", db_path=path,
    )
    record = {
        "mission_id": mission["id"],
        "message_id": "m5-mail-3",
        "sender": "news@example.com",
        "recipient": "",
        "subject": "Weekly update",
        "snippet": "Here is your weekly update.",
        "received_at": 0.0,
        "category": result.category,
        "subcategory": result.subcategory,
        "importance_score": result.importance_score,
        "unnecessary_confidence": result.unnecessary_confidence,
        "classifier_degraded": 1 if result.classifier_degraded else 0,
        "reasoning": result.reasoning,
    }
    saved = db.save_email_classification(record, db_path=path)
    assert saved["classifier_degraded"] is True
    reread = db.get_email_classification_by_message_id(
        "m5-mission", "m5-mail-3", db_path=path
    )
    assert reread is not None and reread["classifier_degraded"] is True
    assert reread["category"] == "uncertain"


# ---------------------------------------------------------------------------
# L1 -- operator token in the URL query string
# ---------------------------------------------------------------------------

def test_l1_query_token_rejected_on_non_artifact_get(disable_auto_auth):
    """L1: ?token= works ONLY for artifact GETs (plain <a href> links
    cannot send a header). The same query token on any other /api/*
    GET is rejected with 401 -- the token must travel in the
    Authorization header there, so it never lands in logs, history,
    or Referer for ordinary API calls."""
    from fastapi.testclient import TestClient

    from app.main import app
    from conftest import TEST_TOKEN

    with TestClient(app) as client:
        rejected = client.get("/api/chats?" + "token=" + TEST_TOKEN)
        assert rejected.status_code == 401
        # Positive control: the artifact route still accepts it
        # (404 proves auth passed -- no such artifact).
        ok = client.get("/api/artifacts/nope/download?" + "token=" + TEST_TOKEN)
        assert ok.status_code == 404


# ---------------------------------------------------------------------------
# M6/L3 -- demo inbox URL derives from the configured public base
# ---------------------------------------------------------------------------

def _m6_blank_payload():
    from app.privacy import BrowserObservation, classify_and_redact

    obs = BrowserObservation.model_validate({
        "tabId": 1, "url": "about:blank", "title": "",
        "interactive": [], "scroll": {}, "dpr": 1,
    })
    return classify_and_redact(obs, instruction="check my demo inbox")[0]


def test_m6_demo_inbox_url_uses_configured_public_base(monkeypatch):
    """M6/L3: the deterministic demo-inbox plan navigates to
    {PRIVAGENT_PUBLIC_BASE_URL}/demo/inbox.html, not a hardcoded
    localhost:8000 — the VM demo backend runs on :8001."""
    from app.planner import try_deterministic_plan

    monkeypatch.setenv("PRIVAGENT_PUBLIC_BASE_URL", "http://127.0.0.1:8001")
    plan = try_deterministic_plan("check my inbox for the demo", _m6_blank_payload(), [])
    assert plan is not None
    assert plan.steps[0].action.params.url == "http://127.0.0.1:8001/demo/inbox.html"


def test_m6_demo_inbox_url_defaults_to_localhost_8000(monkeypatch):
    """M6/L3: without the env var the demo inbox keeps the laptop
    default, so existing demo tasks do not change."""
    from app.planner import try_deterministic_plan

    monkeypatch.delenv("PRIVAGENT_PUBLIC_BASE_URL", raising=False)
    plan = try_deterministic_plan("check my inbox for the demo", _m6_blank_payload(), [])
    assert plan is not None
    assert plan.steps[0].action.params.url == "http://localhost:8000/demo/inbox.html"


def test_m6_real_inbox_still_goes_to_gmail(monkeypatch):
    """M6/L3: the env var only moves the DEMO inbox; a real inbox
    request still navigates to Gmail."""
    from app.planner import try_deterministic_plan

    monkeypatch.setenv("PRIVAGENT_PUBLIC_BASE_URL", "http://127.0.0.1:8001")
    plan = try_deterministic_plan("check my inbox", _m6_blank_payload(), [])
    assert plan is not None
    assert plan.steps[0].action.params.url == "https://mail.google.com"
