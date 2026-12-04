"""Phase 2 item 2.10 (E3 / A-12): durable exactly-once
notifications + non-price no-change suppression.

- A duplicate delivery attempt with the same dedup key inserts
  one outbox row (DB layer, restart-proof).
- An unchanged non-price run (same observation hash) is quiet,
  while first and failed runs notify.
- The observation hash is recorded in outbox diff_data.
"""
from __future__ import annotations

from app import db
from app.hub import hub as hub_singleton
from app.monitoring_scheduler import (
    list_unread_events,
    post_outbox_notification,
)
from app.scheduler import _record_run_completion_sync, create_job


def _chat(path):
    db.init_db(path)
    return db.create_chat("Phase 2 chat", db_path=path)["id"]


def test_duplicate_post_with_same_dedup_key_inserts_once(tmp_path, monkeypatch):
    path = str(tmp_path / "p210.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    first = post_outbox_notification(
        "scheduled_completed", "job-1", "Scheduled job completed", "Done.",
        db_path=path, dedup_key="scheduled:job-1:task-1")
    second = post_outbox_notification(
        "scheduled_completed", "job-1", "Scheduled job completed", "Done.",
        db_path=path, dedup_key="scheduled:job-1:task-1")
    assert second == first
    rows = [e for e in list_unread_events(db_path=path)
            if e.get("kind") == "scheduled_completed"]
    assert len(rows) == 1
    # A different run is a different key and does insert.
    third = post_outbox_notification(
        "scheduled_completed", "job-1", "Scheduled job completed", "Done.",
        db_path=path, dedup_key="scheduled:job-1:task-2")
    assert third != first
    rows = [e for e in list_unread_events(db_path=path)
            if e.get("kind") == "scheduled_completed"]
    assert len(rows) == 2


def test_duplicate_finalize_posts_one_outbox_row(tmp_path, monkeypatch):
    from app import scheduler as sched

    path = str(tmp_path / "p210b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)
    rec = hub_singleton.new_task(job["instruction"], chat_id=chat)
    rec.state = "completed"
    rec.message = "Onida 1.5 Ton AC is ₹32,990 on Flipkart."
    first = _record_run_completion_sync(job["id"], rec.task_id, db_path=path)
    assert first is not None and first["notified"] is True
    # Simulate a restart: the in-memory finalized set is empty, but
    # the DB dedup key still makes the re-finalize a no-op row-wise.
    sched._finalized_runs.discard(rec.task_id)
    second = _record_run_completion_sync(job["id"], rec.task_id, db_path=path)
    assert second is not None
    assert second["note_id"] == first["note_id"]
    rows = [e for e in list_unread_events(db_path=path)
            if e.get("kind") == "scheduled_completed"]
    assert len(rows) == 1


def test_unchanged_non_price_run_is_quiet_first_and_failed_notify(
        tmp_path, monkeypatch):
    path = str(tmp_path / "p210c.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = create_job(
        "Check https://example.com for changes every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)
    obs_hash = "a" * 64

    def _run(message, state="completed"):
        rec = hub_singleton.new_task(job["instruction"], chat_id=chat)
        rec.state = state
        rec.message = message
        rec.last_observation = {
            "status": "observed", "ok": True,
            "text_excerpt": "same text here.",
            "text_hash": obs_hash,
            "url": "https://example.com",
        }
        return _record_run_completion_sync(job["id"], rec.task_id, db_path=path)

    # First run notifies (baseline), even with a hash.
    first = _run("Checked https://example.com: same text here.")
    assert first is not None and first["notified"] is True
    # Second run, identical hash, status "observed" (not
    # "unchanged"), no price: quiet.
    second = _run("Checked https://example.com: same text here.")
    assert second is not None and second["notified"] is False
    quiet = [e for e in list_unread_events(db_path=path)
             if e.get("kind") == "scheduled_no_change"]
    assert len(quiet) == 1
    assert quiet[0]["diff_data"]["observation_hash"] == obs_hash
    assert db.get_messages(chat, db_path=path) and \
        len(db.get_messages(chat, db_path=path)) == 1
    # A failed run with the same hash still notifies.
    failed = _run("Could not check https://example.com: same text here.",
                  state="failed")
    assert failed is not None and failed["notified"] is True
    assert [e for e in list_unread_events(db_path=path)
            if e.get("kind") == "scheduled_failed"]


def test_hash_quiet_does_not_silence_price_change(tmp_path, monkeypatch):
    from app.scheduler import _is_no_change_run

    # Identical text hash but the price moved: not a no-change run.
    assert _is_no_change_run(
        "completed", "Checked it.", 32000, [32990],
        obs_hash="b" * 64, prev_hash="b" * 64) is False
    # Identical text hash, same price: quiet.
    assert _is_no_change_run(
        "completed", "Checked it.", 32990, [32990],
        obs_hash="b" * 64, prev_hash="b" * 64) is True
    # Identical text hash, no price at all: quiet.
    assert _is_no_change_run(
        "completed", "Checked it.", None, [],
        obs_hash="b" * 64, prev_hash="b" * 64) is True
