"""Phase 2 item 2.2 (P2-17 / S7-3/F3, S4-08/09): validate scheduled
observations like watch ticks.

- validate_observation rejects error-page text and near-empty reads.
- build_observation / _observe_job route through it.
- A price-less baseline is never marked verified (orchestration +
  tick success path).
- 404 is in the blocked classification.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

from app import db
from app.monitoring_spec import validate_observation
from app.task_types import build_observation


# --- validate_observation -------------------------------------------

def test_error_page_text_rejected():
    ok, _kind, reason = validate_observation({"text": "404 Not Found"})
    assert ok is False
    assert "error page" in reason
    ok, _kind, _r = validate_observation(
        {"text": "404 Not Found\nThe page you requested does not exist."})
    assert ok is False
    ok, _kind, _r = validate_observation({"text": "403 Forbidden"})
    assert ok is False


def test_short_text_is_a_valid_change_signal():
    # A 1-char text ("A" -> "B") is a legitimate change signal —
    # the detector's own tests pin it — so validate_observation
    # must not reject short-but-real text. The "x"-as-baseline
    # concern is handled at baseline sites (price-less baselines
    # never verify), not here.
    ok, _kind, _r = validate_observation({"text": "x"})
    assert ok is True
    ok, _kind, _r = validate_observation({"text": ""})
    assert ok is False
    # A title check on a minimal page: page_title counts as content.
    ok, _kind, _r = validate_observation(
        {"text": "", "page_title": "Welcome to Python.org"})
    assert ok is True
    # A short real text is fine.
    ok, _kind, _r = validate_observation({"text": "In stock now"})
    assert ok is True


def test_long_article_mentioning_errors_is_not_an_error_page():
    long_text = ("This guide explains HTTP status codes. When a server "
                 "returns 404 not found it means the resource is gone. "
                 "Browsers show a page not found message. ") * 6
    assert len(long_text) > 500
    ok, _kind, _r = validate_observation({"text": long_text})
    assert ok is True
    # ... but a page STARTING with the status is an error page.
    ok, _kind, _r = validate_observation(
        {"text": "404 Not Found" + "x" * 600})
    assert ok is False
    # A page starting with a lookalike number is not an error page.
    ok, _kind, _r = validate_observation({"text": "4040 items in stock today"})
    assert ok is True


def test_price_from_price_info_counts():
    ok, _kind, _r = validate_observation(
        {"text": "", "price_info": {"price": 8999.0, "currency": "INR"}})
    assert ok is True


# --- 404 blocked classification -------------------------------------

def test_404_is_blocked():
    from app.adaptive_retrieval import BlockedKind, detect_blocked

    assert detect_blocked(status=404) == BlockedKind.NOT_FOUND
    assert detect_blocked(status=200) is None


# --- build_observation / _observe_job --------------------------------

def test_build_observation_rejects_error_page():
    obs = build_observation(
        None, {"text": "404 Not Found", "url": "https://example.com/x"})
    assert obs.ok is False
    assert obs.status == "unavailable"
    assert "error page" in (obs.reason or "")


def test_build_observation_accepts_real_title_page():
    obs = build_observation(
        None, {"text": "Welcome to Python.org",
               "page_title": "Welcome to Python.org",
               "url": "https://www.python.org"})
    assert obs.ok is True
    assert obs.page_title == "Welcome to Python.org"


def test_observe_job_error_page_is_unavailable(monkeypatch):
    from app import scheduler

    def fake_fetch(url):
        return {"text": "404 Not Found", "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback",
        fake_fetch)
    job = {
        "id": "job-404",
        "instruction": "check the title of https://example.com/x",
        "objective": "check the title of https://example.com/x",
        "task_type": "observation",
    }
    obs, _answer, ok = asyncio.run(scheduler._observe_job(job))
    assert ok is False
    assert obs.ok is False
    assert obs.status == "unavailable"


# --- price-less baseline is never verified ---------------------------

def _mission_row(database, mission_id):
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?",
            (mission_id,)).fetchone()
    return dict(row) if row else None


def _insert_mission(database, *, condition_type="below_price",
                    condition_params=None, last_state_json=None):
    from app.monitoring_scheduler import ensure_stream_c_schema
    from app.monitoring_spec import ensure_monitoring_spec_schema

    ensure_stream_c_schema(database)
    ensure_monitoring_spec_schema(database)
    mission_id = str(uuid.uuid4())
    with db.get_connection(database) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, conversation_id, title, target_url, trigger_type,
                schedule_cron, interval_seconds, condition_type,
                condition_params, status, created_at, next_run_at,
                last_state_json)
               VALUES (?, 'chat-1', ?, ?, 'interval', NULL, ?, ?, ?, ?, ?, ?,
                       ?)""",
            (mission_id, "Watch", "http://127.0.0.1/x", 300,
             condition_type, json.dumps(condition_params or {}),
             "active", time.time(), time.time(),
             json.dumps(last_state_json or {})))
        conn.commit()
    return mission_id


def test_tick_success_does_not_verify_price_less_baseline(tmp_path, monkeypatch):
    from app.monitoring_scheduler import _record_monitor_success
    from app.monitoring_spec import get_baseline_status

    path = str(tmp_path / "p222.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    mission_id = _insert_mission(
        path, last_state_json={"text": "Aurora earbuds, no price listed",
                               "price": None})
    _record_monitor_success(mission_id)
    assert get_baseline_status(mission_id, db_path=path) == "pending"
    # ... while a stored price does verify.
    mission2 = _insert_mission(
        path, last_state_json={"text": "Aurora earbuds ₹2,850",
                               "price": 2850.0})
    _record_monitor_success(mission2)
    assert get_baseline_status(mission2, db_path=path) == "verified"


def test_orchestration_price_less_baseline_stays_pending(tmp_path, monkeypatch):
    from app.monitoring_orchestration import orchestrate_monitor
    from app.monitoring_spec import get_baseline_status

    path = str(tmp_path / "p222b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)

    def fake_fetch(url, timeout=None, **_kw):
        return {"text": "Aurora Wireless Earbuds. Great sound, no price listed.",
                "product_name": "Aurora Wireless Earbuds",
                "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback",
        fake_fetch)
    objective = {
        "raw": "watch the Aurora Wireless Earbuds below ₹3000 every 5 minutes",
        "primary_intent": "monitor_product",
        "entities": {"product": "Aurora Wireless Earbuds"},
        "interval_seconds": 300,
        "condition": {"kind": "absolute_price", "value": 3000, "operator": "below"},
        "target_url": "http://127.0.0.1/x",
    }
    result = asyncio.run(orchestrate_monitor(objective, None, db_path=path))
    assert result.mission_id
    assert result.baseline is not None
    assert result.baseline.get("price") is None
    assert get_baseline_status(result.mission_id, db_path=path) == "pending"


def test_orchestration_error_page_baseline_stays_pending(tmp_path, monkeypatch):
    from app.monitoring_orchestration import orchestrate_monitor
    from app.monitoring_spec import get_baseline_status

    path = str(tmp_path / "p222c.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)

    def fake_fetch(url, timeout=None, **_kw):
        return {"text": "404 Not Found", "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback",
        fake_fetch)
    objective = {
        "raw": "watch the Aurora Wireless Earbuds below ₹3000 every 5 minutes",
        "primary_intent": "monitor_product",
        "entities": {"product": "Aurora Wireless Earbuds"},
        "interval_seconds": 300,
        "condition": {"kind": "absolute_price", "value": 3000, "operator": "below"},
        "target_url": "http://127.0.0.1/x",
    }
    result = asyncio.run(orchestrate_monitor(objective, None, db_path=path))
    assert result.mission_id
    assert get_baseline_status(result.mission_id, db_path=path) == "pending"
