"""Phase 2 item 2.6 (P1-12 / S4-06): compound baseline verdict.

On the baseline tick, compound legs are evaluated and the verdict
stored WITHOUT firing, so the next tick's prev_met check is
meaningful: a wobble-only tick after an already-met baseline stays
silent, while a genuine transition into met fires once.
"""
from __future__ import annotations

import json
import time
import uuid

from app import db
from app.change_detector import evaluate_observation


def _insert_compound_mission(database):
    from app.monitoring_scheduler import ensure_stream_c_schema
    from app.monitoring_spec import ensure_monitoring_spec_schema

    ensure_stream_c_schema(database)
    ensure_monitoring_spec_schema(database)
    mission_id = str(uuid.uuid4())
    params = {"operator": "and", "conditions": [
        {"kind": "availability", "condition_type": "availability",
         "condition_params": {}},
        {"kind": "absolute_price", "condition_type": "below_price",
         "condition_params": {"threshold": 5000.0}},
    ]}
    with db.get_connection(database) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, conversation_id, title, target_url, trigger_type,
                schedule_cron, interval_seconds, condition_type,
                condition_params, status, created_at, next_run_at)
               VALUES (?, 'chat-1', ?, ?, 'interval', NULL, ?, ?, ?, ?, ?, ?)""",
            (mission_id, "Phone watch", "http://127.0.0.1/x", 300,
             "compound", json.dumps(params),
             "active", time.time(), time.time()))
        conn.commit()
    return mission_id


def _row(database, mission_id):
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?",
            (mission_id,)).fetchone()
    return dict(row) if row else None


def _events(database, mission_id):
    with db.get_connection(database) as conn:
        return conn.execute(
            "SELECT * FROM monitoring_events WHERE mission_id=?",
            (mission_id,)).fetchall()


def _obs(*, price, text):
    return {"text": text, "price": price,
            "product_name": "Phone", "url": "http://127.0.0.1/x"}


def test_baseline_tick_stores_verdict_without_firing(tmp_path, monkeypatch):
    path = str(tmp_path / "p226.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    mission_id = _insert_compound_mission(path)
    # Baseline: ₹4000 (< ₹5000) and in stock — legs already met.
    event = evaluate_observation(
        mission_id, _obs(price=4000.0, text="Phone ₹4000 in stock. Colour black."),
        db_path=path)
    assert event is None
    assert _events(path, mission_id) == []
    assert _row(path, mission_id)["last_condition_met"] == 1


def test_wobble_only_tick_after_met_baseline_stays_silent(tmp_path, monkeypatch):
    path = str(tmp_path / "p226b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    mission_id = _insert_compound_mission(path)
    evaluate_observation(
        mission_id, _obs(price=4000.0, text="Phone ₹4000 in stock. Colour black."),
        db_path=path)
    assert _row(path, mission_id)["last_condition_met"] == 1
    before_hash = _row(path, mission_id)["last_state_hash"]
    # Wobble-only tick: same price, still in stock, text changed.
    event = evaluate_observation(
        mission_id, _obs(price=4000.0, text="Phone ₹4000 in stock. Colour blue."),
        db_path=path)
    assert event is None
    assert _events(path, mission_id) == []
    # The tick really evaluated a changed state (hash moved) and
    # still did not fire — the stored baseline verdict did the work.
    assert _row(path, mission_id)["last_state_hash"] != before_hash
    assert _row(path, mission_id)["last_condition_met"] == 1


def test_genuine_transition_after_unmet_baseline_fires_once(tmp_path, monkeypatch):
    path = str(tmp_path / "p226c.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    mission_id = _insert_compound_mission(path)
    # Baseline: ₹6000 (above threshold), in stock — not met.
    event = evaluate_observation(
        mission_id, _obs(price=6000.0, text="Phone ₹6000 in stock. Colour black."),
        db_path=path)
    assert event is None
    assert _row(path, mission_id)["last_condition_met"] == 0
    # Genuine transition: price drops below the threshold.
    event = evaluate_observation(
        mission_id, _obs(price=4000.0, text="Phone ₹4000 in stock. Colour black."),
        db_path=path)
    assert event is not None
    assert len(_events(path, mission_id)) == 1
    assert _row(path, mission_id)["last_condition_met"] == 1
    # Steady after firing: no re-fire at the same price.
    event2 = evaluate_observation(
        mission_id, _obs(price=4000.0, text="Phone ₹4000 in stock. Colour black."),
        db_path=path)
    assert event2 is None
    assert len(_events(path, mission_id)) == 1
