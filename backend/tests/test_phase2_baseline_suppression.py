"""Phase 2 item 2.5 (P1-11 / S4-07, option B): baseline alerts
delivered or deferred.

A newly created below_price / daily_price watch does NOT fire at
creation; the first scheduled tick fires an already-satisfied
condition exactly once.
"""
from __future__ import annotations

import asyncio

from app import db
from app.change_detector import evaluate_observation
from app.monitoring_orchestration import orchestrate_monitor


def _objective(*, condition, target_url="http://127.0.0.1/x"):
    return {
        "raw": "watch the Aurora Wireless Earbuds below ₹3000 every 5 minutes",
        "primary_intent": "monitor_product",
        "entities": {"product": "Aurora Wireless Earbuds"},
        "interval_seconds": 300,
        "condition": condition,
        "target_url": target_url,
    }


def _events(database, mission_id):
    with db.get_connection(database) as conn:
        return conn.execute(
            "SELECT * FROM monitoring_events WHERE mission_id=?",
            (mission_id,)).fetchall()


def _row(database, mission_id):
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?",
            (mission_id,)).fetchone()
    return dict(row) if row else None


def _create_below_price_watch(tmp_path, monkeypatch, *, price=2850.0):
    path = str(tmp_path / "p225.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)

    def fake_fetch(url, timeout=None, **_kw):
        return {"text": "Aurora Wireless Earbuds ₹2,850 in stock",
                "product_name": "Aurora Wireless Earbuds",
                "price": price,
                "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback",
        fake_fetch)
    result = asyncio.run(orchestrate_monitor(
        _objective(condition={"kind": "absolute_price", "value": 3000,
                              "operator": "below"}),
        None, db_path=path))
    assert result.mission_id
    return path, result.mission_id


def test_below_price_watch_does_not_fire_at_creation(tmp_path, monkeypatch):
    path, mission_id = _create_below_price_watch(tmp_path, monkeypatch)
    # No event was created at creation, and no alert hash was
    # stored — the alert was deferred, not lost.
    assert _events(path, mission_id) == []
    assert _row(path, mission_id)["last_alert_hash"] is None
    # The baseline itself IS stored (price present -> verified).
    assert _row(path, mission_id)["last_state_hash"]
    assert _row(path, mission_id)["baseline_status"] == "verified"


def test_below_price_watch_fires_once_on_first_tick(tmp_path, monkeypatch):
    path, mission_id = _create_below_price_watch(tmp_path, monkeypatch)
    same_obs = {"text": "Aurora Wireless Earbuds ₹2,850 in stock",
                "product_name": "Aurora Wireless Earbuds",
                "price": 2850.0}
    # First scheduled tick: the already-satisfied condition fires.
    event = evaluate_observation(mission_id, same_obs, db_path=path)
    assert event is not None
    assert len(_events(path, mission_id)) == 1
    # Second tick at the same price: silent (dedup on price state).
    event2 = evaluate_observation(mission_id, same_obs, db_path=path)
    assert event2 is None
    assert len(_events(path, mission_id)) == 1


def test_daily_price_watch_does_not_fire_at_creation(tmp_path, monkeypatch):
    path = str(tmp_path / "p225d.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)

    def fake_fetch(url, timeout=None, **_kw):
        return {"text": "Aurora Wireless Earbuds ₹2,850 in stock",
                "product_name": "Aurora Wireless Earbuds",
                "price": 2850.0,
                "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback",
        fake_fetch)
    result = asyncio.run(orchestrate_monitor(
        _objective(condition={"kind": "daily_price"}),
        None, db_path=path))
    assert result.mission_id
    assert _events(path, result.mission_id) == []
    # First tick: the digest fires.
    event = evaluate_observation(
        result.mission_id,
        {"text": "Aurora Wireless Earbuds ₹2,850 in stock",
         "product_name": "Aurora Wireless Earbuds", "price": 2850.0},
        db_path=path)
    assert event is not None
