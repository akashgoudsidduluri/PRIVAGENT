"""Phase 2 item 2.18 (S7-11): scrub notification text.

A failure notification must not carry the raw record message — a
failed read's message can quote PII or credential-shaped text from
the page or the error. The full text stays on the job row (the
timeline record) and the task record; only the notification
surface (outbox summary + chat copy + WS frame) is scrubbed.
"""
from __future__ import annotations

from types import SimpleNamespace

from app import db
from app.hub import hub as hub_singleton
from app.monitoring_scheduler import list_unread_events
from app.scheduler import (
    _record_run_completion_sync,
    build_short_notification,
    create_job,
)

# One message carrying every PII shape scrub_persistent redacts.
PII_MESSAGE = (
    "Could not check https://example.com: contact akash@example.com "
    "or call 9876543210. Your OTP is 849201 for card "
    "4111 2222 3333 4444. Password: mySecretPassword!"
)
PII_FRAGMENTS = [
    "akash@example.com", "9876543210", "849201",
    "4111 2222 3333 4444", "mySecretPassword!",
]


def _job_dict():
    return {
        "objective": "Check https://example.com every 30 minutes",
        "instruction": "Check https://example.com every 30 minutes",
        "schedule": "every 30m",
        "schedule_kind": "interval",
    }


def test_failed_notification_contains_no_raw_pii():
    record = SimpleNamespace(message=PII_MESSAGE, last_observation=None)
    text = build_short_notification(_job_dict(), "failed", record, [])
    assert "scheduled run failed" in text
    for frag in PII_FRAGMENTS:
        assert frag not in text, f"raw PII leaked into notification: {frag}"
    # The failure is still readable — the scrub redacts, it does not
    # swallow the message.
    assert "Could not check" in text


def test_blocked_notification_carries_no_message():
    record = SimpleNamespace(message=PII_MESSAGE, last_observation=None)
    text = build_short_notification(_job_dict(), "blocked", record, [])
    for frag in PII_FRAGMENTS:
        assert frag not in text
    assert "blocked waiting for you" in text


def test_structured_failed_notification_uses_reason_not_message():
    # A failed run WITH a structured observation renders from the
    # normalizer: reason code only, never the raw message.
    record = SimpleNamespace(
        message=PII_MESSAGE,
        last_observation={
            "status": "unavailable", "ok": False,
            "text_excerpt": "", "url": "https://example.com",
        },
    )
    text = build_short_notification(_job_dict(), "failed", record, [])
    for frag in PII_FRAGMENTS:
        assert frag not in text
    assert "no_data" in text


def test_failed_run_outbox_scrubbed_but_timeline_keeps_full_text(tmp_path, monkeypatch):
    path = str(tmp_path / "p218.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    chat = db.create_chat("Phase 2 chat", db_path=path)["id"]
    job = create_job(
        "Check https://example.com every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)
    rec = hub_singleton.new_task(job["instruction"], chat_id=chat)
    rec.state = "failed"
    rec.message = PII_MESSAGE
    result = _record_run_completion_sync(job["id"], rec.task_id, db_path=path)
    assert result is not None and result["notified"] is True

    # Notification surface: the outbox summary carries no raw PII.
    rows = [e for e in list_unread_events(db_path=path)
            if e.get("kind") == "scheduled_failed"]
    assert len(rows) == 1
    for frag in PII_FRAGMENTS:
        assert frag not in rows[0]["summary"], f"raw PII in outbox: {frag}"
    assert "scheduled run failed" in rows[0]["summary"]

    # Timeline records keep the full text: the job row's last_error
    # and the task record's message.
    from app.scheduler import get_job

    job_row = get_job(job["id"], db_path=path)
    assert job_row is not None
    assert PII_MESSAGE[:80] in (job_row.get("last_error") or "")
    assert rec.message == PII_MESSAGE
