"""Phase 2 item 2.1 (P2-16 / S7-4/12/13): StructuredResult normalizer.

One test per REPORT.md §3 validation rule, plus the routing of
build_short_notification through the normalizer.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from app.task_types import (
    MonitoringObservation,
    build_observation,
    normalize_observation,
    render_presentation,
)


def _obs(**kw):
    base = {"status": "observed", "ok": True,
            "text_excerpt": "Welcome to Python.org",
            "page_title": "Welcome to Python.org",
            "url": "https://www.python.org"}
    base.update(kw)
    return MonitoringObservation(**base)


# Rule (1): empty -> unavailable, ok=False, notify=False.
def test_rule1_empty_observation_is_unavailable():
    obs = build_observation(None, {"text": ""})
    assert obs.ok is False and obs.status == "unavailable"
    result = normalize_observation(obs)
    assert result.status == "unavailable"
    assert result.ok is False
    assert result.notify is False
    assert result.reason == "no_data"
    assert result.values["price"] is None
    assert result.values["title"] is None


# Rule (2): change condition with no baseline -> baseline run, silent.
def test_rule2_change_condition_without_baseline_is_silent_baseline():
    obs = _obs(condition={"kind": "text_change"}, page_title=None,
               text_excerpt="some page text")
    result = normalize_observation(obs, previous=None)
    assert result.baseline_run is True
    assert result.status == "observed"
    assert result.condition["met"] is None
    assert result.notify is False
    # ... while the same change on a second run compares and notifies.
    prev = {"text_excerpt": "Welcome to Python.org",
            "text_hash": "a" * 64}
    obs2 = _obs(condition={"kind": "text_change"},
                text_excerpt="Welcome to Python.org — new release",
                text_hash="b" * 64)
    result2 = normalize_observation(obs2, previous=prev)
    assert result2.baseline_run is False
    assert result2.status == "changed"
    assert result2.notify is True


def test_rule2_scope_title_answer_and_price_state_still_notify():
    # Deliberate scoping (see normalizer docstring): a title-check
    # answer and a below_price baseline receipt ARE the result on
    # the first run; rule (2) forbids *change* alerts, not answers.
    title_obs = _obs(condition={"kind": "text_change"})
    title_result = normalize_observation(
        title_obs, previous=None, kind_hint="title")
    assert title_result.kind == "title"
    assert title_result.notify is True
    assert title_result.values["title"] == "Welcome to Python.org"
    price_obs = _obs(price=8999.0, currency="INR", product_name="AC",
                     text_excerpt=None, page_title=None,
                     condition={"kind": "below_price", "threshold": 9000})
    price_result = normalize_observation(price_obs, previous=None)
    assert price_result.condition["met"] is True
    assert price_result.notify is True


# Rule (3): price only from structured fields, never prose.
def test_rule3_price_never_from_prose():
    obs = _obs(price=8999.0, currency="INR", product_name="Logitech MX Master 3S",
               text_excerpt="Accessory cable now only ₹999! Logitech MX Master 3S ₹8,999",
               condition={"kind": "below_price", "threshold": 9000})
    result = normalize_observation(
        obs, previous={"price": 9999.0},
        display_name="Logitech MX Master 3S")
    assert result.values["price"] == 8999.0
    assert result.values["previous_price"] == 9999.0
    assert result.values["change_pct"] == pytest.approx(-10.0, abs=0.05)
    body = result.presentation["alert_body"]
    assert "₹8,999" in body
    assert "₹999" not in body.replace("₹8,999", "")
    assert "(was ₹9,999, −10%)" in body


def test_rule3_previous_price_from_baseline_only():
    # No previous dict -> no previous price, even though an old
    # outbox row might carry one; the normalizer never reads it.
    obs = _obs(price=5000.0, condition={"kind": "below_price", "threshold": 9000})
    result = normalize_observation(obs, previous=None)
    assert result.values["previous_price"] is None
    assert result.values["change_pct"] is None


# Rule (4): title only from the parsed page_title.
def test_rule4_title_from_page_title_not_display_name():
    obs = _obs()
    result = normalize_observation(
        obs, previous=None,
        display_name="Every morning at 9 AM IST, check the title of and save the result")
    assert result.values["title"] == "Welcome to Python.org"
    assert "Every morning" not in (result.values["title"] or "")
    assert result.presentation["alert_body"] == (
        "🔔 Python.org — Title check / Website title: Welcome to Python.org")


def test_build_short_notification_title_exact_via_normalizer():
    from app.scheduler import build_short_notification

    job = {
        "objective": "Every morning at 9 AM IST, check the title of "
                     "https://www.python.org and save the result.",
        "instruction": "check the title of https://www.python.org "
                       "and save the result.",
        "schedule": "daily 09:00",
        "schedule_kind": "cron",
    }
    record = SimpleNamespace(
        message="Website title: Welcome to Python.org",
        last_observation={"page_title": "Welcome to Python.org"},
    )
    text = build_short_notification(job, "completed", record, [])
    assert text == ("🔔 Python.org — Daily title check / "
                    "Website title: Welcome to Python.org")


def test_build_short_notification_price_uses_structured_not_prose():
    from app.scheduler import build_short_notification

    job = {
        "objective": "Check the price of Logitech MX Master 3S on Flipkart",
        "instruction": "Check the price of Logitech MX Master 3S on Flipkart "
                       "https://www.flipkart.com/mouse/p/abc",
        "schedule": "every 30m",
    }
    record = SimpleNamespace(
        message="Accessory cable now only ₹999!",
        last_observation={
            "status": "observed", "ok": True, "price": 8999.0,
            "currency": "INR", "product_name": "Logitech MX Master 3S",
            "site": "flipkart", "url": "https://www.flipkart.com/mouse/p/abc",
            "condition": {"kind": "below_price", "threshold": 9000},
        },
    )
    text = build_short_notification(
        job, "completed", record, [],
        previous={"price": 9999.0})
    assert "₹8,999" in text
    assert "₹999" not in text
    assert "(was ₹9,999, −10%)" in text


# Rule (5): artifact non-null only when row + file both exist.
def test_rule5_artifact_void_when_file_missing(tmp_path):
    real = tmp_path / "real.md"
    real.write_text("saved result")
    obs = _obs()
    ok_result = normalize_observation(
        obs, artifact={"artifact_id": "a1", "filename": "real.md",
                       "filepath": str(real)})
    assert ok_result.artifact is not None
    assert "/api/artifacts/a1/download" in ok_result.presentation["alert_body"]
    missing_result = normalize_observation(
        obs, artifact={"artifact_id": "a2", "filename": "gone.md",
                       "filepath": str(tmp_path / "gone.md")})
    assert missing_result.artifact is None
    assert "📎" not in missing_result.presentation["alert_body"]
    # Legacy caller attesting the row (no filepath): kept as-is.
    legacy_result = normalize_observation(
        obs, artifact={"artifact_id": "a3", "filename": "old.md"})
    assert legacy_result.artifact is not None


# Rule (6): notify=False results are still persisted quietly.
def test_rule6_change_baseline_run_persisted_quietly(tmp_path, monkeypatch):
    from app import db as _db
    from app.hub import hub as hub_singleton
    from app.monitoring_scheduler import list_unread_events
    from app.scheduler import _record_run_completion_sync, create_job

    path = str(tmp_path / "p221.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    _db.init_db(path)
    chat = _db.create_chat("Phase 2 chat", db_path=path)["id"]
    job = create_job(
        "Check https://example.com for changes every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)
    rec = hub_singleton.new_task(job["instruction"], chat_id=chat)
    rec.state = "completed"
    rec.message = "Checked example.com: some text here."
    rec.last_observation = {
        "status": "observed", "ok": True,
        "text_excerpt": "some text here.",
        "url": "https://example.com",
        "condition": {"kind": "text_change"},
    }
    result = _record_run_completion_sync(job["id"], rec.task_id, db_path=path)
    assert result is not None and result["notified"] is False
    # Quietly persisted: the outbox row exists with the structured
    # result, and nothing was posted to the chat.
    notes = [e for e in list_unread_events(db_path=path)
             if e.get("kind") == "scheduled_no_change"]
    assert len(notes) == 1
    assert notes[0]["result_kind"] == "website_change"
    assert notes[0]["status"] == "observed"
    diff = notes[0]["diff_data"]
    assert isinstance(diff, dict)
    assert diff["structured_result"]["baseline_run"] is True
    assert diff["structured_result"]["notify"] is False
    assert _db.get_messages(chat, db_path=path) == []


def test_outbox_columns_carry_structured_fields(tmp_path, monkeypatch):
    from app import db as _db
    from app.hub import hub as hub_singleton
    from app.monitoring_scheduler import list_unread_events
    from app.scheduler import _record_run_completion_sync, create_job

    path = str(tmp_path / "p221b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    _db.init_db(path)
    chat = _db.create_chat("Phase 2 chat", db_path=path)["id"]
    job = create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)
    rec = hub_singleton.new_task(job["instruction"], chat_id=chat)
    rec.state = "completed"
    rec.message = "Onida 1.5 Ton AC is ₹32,990 on Flipkart."
    rec.last_observation = {
        "status": "observed", "ok": True, "price": 32990.0,
        "currency": "INR", "product_name": "Onida 1.5 Ton AC",
        "site": "flipkart", "url": "https://www.flipkart.com/onida-ac/p/abc",
        "condition": {"kind": "below_price", "threshold": 35000},
    }
    result = _record_run_completion_sync(job["id"], rec.task_id, db_path=path)
    assert result is not None and result["notified"] is True
    notes = [e for e in list_unread_events(db_path=path)
             if e.get("kind") == "scheduled_completed"]
    assert len(notes) == 1
    assert notes[0]["result_kind"] == "price"
    assert notes[0]["status"] == "verified"  # below_price met -> verified
    assert notes[0]["checked_at"] is not None
    assert "₹32,990" in notes[0]["summary"]
