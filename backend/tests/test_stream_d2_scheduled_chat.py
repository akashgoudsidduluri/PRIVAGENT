"""Stream D2 (Feature 2) — scheduled tasks created from chat.

Live failure, 2026-12-03: "Check https://example.com every 2 minutes"
in chat created NOTHING — the turn classified is_browser=True
(simple_search / NEW_BROWSER_TASK), skipped the NON_BROWSER chain that
owns the schedule branch, and died at the extension gate ("Blocked:
the Chrome extension is not connected") even though creating a
scheduled job needs no browser at all. The fix is a schedule
pre-check before the extension gate (same shape as the RESEARCH_TASK
intercept), guarded so a monitor-control objective never becomes a
bogus job.

These tests drive the real run_task with the extension disconnected
(no sockets) against a throwaway DB — no live server, no model calls
(the suite runs with the explicit mock provider).
"""
from __future__ import annotations

import pytest

from app import db
from app.agentLoop import real_hub, run_task
from app.hub import TaskRecord


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = str(tmp_path / "d2-scheduled.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    return path


async def _turn(instruction, chat_id, task_id):
    record = TaskRecord(
        task_id=task_id, instruction=instruction,
        state="created", chat_id=chat_id,
    )
    real_hub.tasks[task_id] = record
    try:
        db.add_message(chat_id, "user", instruction, task_id=task_id)
        await run_task(task_id)
    finally:
        real_hub.tasks.pop(task_id, None)
        real_hub.extension_sockets.clear()
    return record


def _jobs(database):
    with db.get_connection(database) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM scheduled_jobs ORDER BY created_at ASC").fetchall()]


def _missions(database):
    with db.get_connection(database) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM monitoring_missions ORDER BY created_at ASC").fetchall()]


@pytest.mark.asyncio
async def test_browser_classified_schedule_creates_job_without_extension(database):
    """A browser-classified "check X every N minutes" creates a real
    scheduled job with the extension disconnected — it must not die
    at the extension gate."""
    assert real_hub.extension_sockets == []
    chat = db.create_chat(title="d2", db_path=database)
    record = await _turn(
        "Check https://example.org every 2 minutes",
        chat["id"], "d2-task-1")
    assert record.state == "completed", record.message
    assert record.message.startswith("Scheduled (every 2 minutes)"), record.message
    jobs = _jobs(database)
    assert len(jobs) == 1
    job = jobs[0]
    assert job["status"] == "active"
    assert job["schedule"] == "every 2m"
    assert job["interval_seconds"] == 120
    assert job["conversation_id"] == chat["id"]
    assert job["task_type"] == "observation"
    assert "example.org" in (job["objective"] or job["instruction"])
    assert _missions(database) == []


@pytest.mark.asyncio
async def test_monitor_update_is_not_swallowed_as_scheduled_job(database):
    """Guard: "change it to every 45 mins" after a watch exists updates
    the ONE watch — it must never become a bogus scheduled job, even
    though detect_schedule_intent parses it as a schedule."""
    chat = db.create_chat(title="d2-watch", db_path=database)
    first = await _turn(
        "keep an eye on Noise ColorFit Pro 6, ping me if it drops below "
        "\u20b93000. check evry 20 mins",
        chat["id"], "d2-task-watch")
    assert "privagent-watch:" in first.message, first.message
    assert len(_missions(database)) == 1
    second = await _turn("change it to every 45 mins", chat["id"], "d2-task-update")
    assert _jobs(database) == []
    missions = _missions(database)
    assert len(missions) == 1
    assert missions[0]["interval_seconds"] == 2700
    assert "45" in second.message
