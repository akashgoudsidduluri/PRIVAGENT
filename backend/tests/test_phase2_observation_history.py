"""Phase 2 item 2.11 (P2-25 / S7-5/10): observation history +
direct-path checkpoint.

- GET /api/scheduled/{id}/runs returns the run series oldest
  first, with the baseline = the earliest run.
- The history is append-only: a second run never rewrites the
  first row; a re-finalize (restart) appends no second row.
- Non-observation runs write no history row.
- A direct-path observation run writes a minimal checkpoint with
  the retrieval legs, the outcome, and the result id read back
  from the history row (never invented).
"""
from __future__ import annotations

import asyncio

import pytest

from app import db
from app.hub import hub as hub_singleton
from app.scheduler import _record_run_completion_sync, create_job


def _chat(path):
    db.init_db(path)
    return db.create_chat("Phase 2 chat", db_path=path)["id"]


def _job(path, chat):
    return create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)


def _run(job_id, chat, path, *, price, title="Onida AC"):
    rec = hub_singleton.new_task("check price", chat_id=chat)
    rec.state = "completed"
    rec.message = f"Onida AC is ₹{price:,}"
    rec.last_observation = {
        "status": "observed", "ok": True, "price": float(price),
        "currency": "INR", "product_name": "Onida AC",
        "page_title": title,
        "text_excerpt": f"Onida AC ₹{price:,}",
        "url": "https://www.flipkart.com/onida-ac/p/abc",
        "condition": {"kind": "below_price", "threshold": 40000},
    }
    _record_run_completion_sync(job_id, rec.task_id, db_path=path)
    return rec.task_id


def test_runs_endpoint_returns_series_oldest_first_baseline_is_earliest(
        tmp_path, monkeypatch):
    from app.main import list_scheduled_job_runs

    path = str(tmp_path / "p211.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = _job(path, chat)
    _run(job["id"], chat, path, price=35990)
    _run(job["id"], chat, path, price=32990)

    resp = asyncio.run(list_scheduled_job_runs(job["id"]))
    assert resp["job_id"] == job["id"]
    runs = resp["runs"]
    assert len(runs) == 2
    assert [r["price"] for r in runs] == [35990.0, 32990.0]
    # Baseline is the EARLIEST run, not the latest.
    assert resp["baseline"]["price"] == 35990.0
    assert resp["baseline"]["id"] == runs[0]["id"]
    assert resp["baseline"]["result_id"] == runs[0]["result_id"]
    assert runs[0]["result_id"]
    # The stored series keeps the raw observation.
    assert runs[1]["observation"]["price"] == 32990.0


def test_history_is_append_only_and_re_finalize_adds_no_row(
        tmp_path, monkeypatch):
    from app import scheduler as sched

    path = str(tmp_path / "p211b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = _job(path, chat)
    task_a = _run(job["id"], chat, path, price=35990)
    _run(job["id"], chat, path, price=32990)

    first = db.list_observation_runs(job["id"], db_path=path)
    assert [r["price"] for r in first] == [35990.0, 32990.0]

    # Simulate a backend restart: the in-memory finalized set is
    # gone, so the finalizer runs again for the same task id. The
    # history must NOT gain a second row for that run.
    sched._finalized_runs.discard(task_a)
    _record_run_completion_sync(job["id"], task_a, db_path=path)
    after = db.list_observation_runs(job["id"], db_path=path)
    assert len(after) == 2
    assert [r["price"] for r in after] == [35990.0, 32990.0]
    assert after[0]["id"] == first[0]["id"]
    # Baseline helper reads the earliest run.
    assert db.get_observation_baseline(job["id"], db_path=path)["price"] == 35990.0


def test_non_observation_run_writes_no_history_row(tmp_path, monkeypatch):
    path = str(tmp_path / "p211c.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = _job(path, chat)
    rec = hub_singleton.new_task("do research", chat_id=chat)
    rec.state = "completed"
    rec.message = "Research done."
    _record_run_completion_sync(job["id"], rec.task_id, db_path=path)
    assert db.list_observation_runs(job["id"], db_path=path) == []
    assert db.get_observation_baseline(job["id"], db_path=path) is None


def test_runs_endpoint_404_for_unknown_job(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from app.main import list_scheduled_job_runs

    path = str(tmp_path / "p211d.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(list_scheduled_job_runs("no-such-job"))
    assert exc.value.status_code == 404


def test_direct_path_checkpoint_records_legs_and_result_id(
        tmp_path, monkeypatch):
    from app import scheduler as sched
    from app.task_types import MonitoringObservation

    path = str(tmp_path / "p211e.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = _job(path, chat)

    async def _fake_observe(j, db_path=None):
        obs = MonitoringObservation(
            status="observed", ok=True, price=32990.0, currency="INR",
            product_name="Onida AC", page_title="Onida AC",
            text_excerpt="Onida AC ₹32,990", rendered=False,
            url="https://www.flipkart.com/onida-ac/p/abc",
            condition={"kind": "below_price", "threshold": 40000})
        return obs, "Onida AC is ₹32,990", True

    monkeypatch.setattr(sched, "_observe_job", _fake_observe)
    task_id = asyncio.run(sched._run_observation_job_direct(job, db_path=path))
    assert task_id

    # One history row, from the finalizer.
    rows = db.list_observation_runs(job["id"], db_path=path)
    assert len(rows) == 1
    assert rows[0]["price"] == 32990.0

    # A minimal checkpoint exists for the direct run, with the
    # retrieval legs, the outcome, and the result id read back
    # from the history row — the same id, not an invented one.
    cp = db.get_task_checkpoint(task_id, db_path=path)
    assert cp is not None
    legs = {h["leg"]: h["used"] for h in cp["history"]
            if h.get("step") == "retrieve"}
    assert legs == {"http": True, "headless_chromium": False}
    outcome = [h for h in cp["history"] if h.get("step") == "outcome"]
    assert outcome and outcome[0]["status"] == "observed"
    assert outcome[0]["ok"] is True
    assert cp["working_memory"]["result_id"] == rows[0]["result_id"]
    assert cp["working_memory"]["observation_run_id"] == rows[0]["id"]
