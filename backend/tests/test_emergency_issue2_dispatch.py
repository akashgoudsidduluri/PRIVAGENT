"""Emergency patch (audit S2-F1/S2-F2/S2-F6, Issue 2 dispatch).

Dispatch-level proof through the real ``agentLoop`` chain
(``run_task`` -> ``_run_task_impl``), temp DB, mock provider:

* Issue 2 prompt in a chat with an active Gmail mission (600 s):
  Gmail stays 600 s, exactly one new product watch row (300 s,
  below Rs 9000) exists, and the reply names the watch id.
* Same prompt in a FRESH chat while the Gmail mission lives in
  another chat: the other chat's mission is untouched (no
  cross-chat fallback).
* Neighbour control: "change it to 5 mins" in the Gmail chat
  still updates Gmail to 300 s.
* Unit pin for S2-F6: ``resolve_follow_up`` must not extract a
  phantom product ("scan my mails") from Gmail history.
"""
import asyncio
import json

import pytest

from app import agentLoop, db
from app.hub import TaskRecord

ISSUE2 = (
    "Monitor the Logitech MX Master 3S price on Flipkart and alert me "
    "if it is below \u20b99,000. Check every 5 minutes."
)


def _fixture(tmp_path, monkeypatch, chat_id="issue2-chat"):
    path = str(tmp_path / "issue2.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    mission = db.create_email_mission(
        "tester@example.com",
        provider="gmail",
        frequency_seconds=600,
        conversation_id=chat_id,
        db_path=path,
    )
    assert mission and mission.get("status") == "active"
    return path


def _run_task(instruction, chat_id, task_id):
    record = TaskRecord(task_id=task_id, instruction=instruction, chat_id=chat_id)
    agentLoop.real_hub.tasks[task_id] = record
    try:
        asyncio.run(agentLoop.run_task(task_id))
    finally:
        agentLoop.real_hub.tasks.pop(task_id, None)
    return record


def _gmail_seconds(path, chat_id="issue2-chat"):
    from app.email_intelligence.mission_setup import get_email_mission_for_chat

    m = get_email_mission_for_chat(chat_id, db_path=path)
    assert m is not None
    return m["frequency_seconds"]


def _logitech_rows(path):
    with db.get_connection(path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM monitoring_missions WHERE title LIKE '%Logitech%'")]


def test_issue2_prompt_creates_watch_and_leaves_gmail(tmp_path, monkeypatch):
    path = _fixture(tmp_path, monkeypatch)
    record = _run_task(ISSUE2, "issue2-chat", "issue2-task-1")
    assert _gmail_seconds(path) == 600
    rows = _logitech_rows(path)
    assert len(rows) == 1
    assert rows[0]["interval_seconds"] == 300
    cond = json.loads(rows[0]["condition_params"] or "{}")
    assert cond.get("value") == 9000.0 or cond.get("threshold") == 9000.0, cond
    assert rows[0]["id"] in (record.message or ""), record.message


def test_issue2_prompt_in_fresh_chat_does_not_touch_other_chat_gmail(
    tmp_path, monkeypatch
):
    path = _fixture(tmp_path, monkeypatch)
    record = _run_task(ISSUE2, "fresh-chat", "issue2-task-2")
    assert _gmail_seconds(path) == 600
    rows = _logitech_rows(path)
    assert len(rows) == 1
    assert rows[0]["interval_seconds"] == 300
    assert rows[0]["id"] in (record.message or ""), record.message


def test_neighbour_change_it_still_updates_gmail(tmp_path, monkeypatch):
    path = _fixture(tmp_path, monkeypatch)
    record = _run_task("change it to 5 mins", "issue2-chat", "issue2-task-3")
    assert _gmail_seconds(path) == 300
    assert _logitech_rows(path) == []
    assert record.message, "neighbour turn produced no reply"


def test_resolve_follow_up_no_phantom_product_from_gmail_history():
    from app.semantic_intent import resolve_follow_up

    history = [{
        "role": "user",
        "content": "scan my mails every 60 minutes and delete promo mails",
    }]
    assert resolve_follow_up(
        "change it to 5 mins", {"conversation_history": history}
    ) is None


def test_get_active_email_mission_no_cross_chat_fallback(tmp_path, monkeypatch):
    from app.email_intelligence.mission_setup import get_active_email_mission

    path = _fixture(tmp_path, monkeypatch)
    assert get_active_email_mission("issue2-chat", db_path=path) is not None
    assert get_active_email_mission("some-other-chat", db_path=path) is None
    assert get_active_email_mission(None, db_path=path) is None
