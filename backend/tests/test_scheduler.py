"""Task 9 — Scheduler: job CRUD, due/not-due claiming, gates on
scheduled runs, run-now, background polling without a WebSocket."""
from __future__ import annotations

import asyncio
import time

import pytest

from app import db
from app.scheduler import (
    claim_due_jobs,
    create_job,
    delete_job,
    execute_job,
    get_job,
    list_jobs,
    parse_schedule,
    set_job_status,
)


# ---------------------------------------------------------------------------
# Schedule parsing
# ---------------------------------------------------------------------------

def test_parse_schedule_interval_daily_and_cron():
    parsed = parse_schedule("every 6h")
    assert parsed["schedule_kind"] == "interval" and parsed["interval_seconds"] == 6 * 3600
    assert parse_schedule("every 30m")["interval_seconds"] == 1800
    assert parse_schedule("every 1d")["interval_seconds"] == 86400
    daily = parse_schedule("daily 09:00")
    assert daily["schedule_kind"] == "cron" and daily["cron"] == "0 9 * * *"
    assert parse_schedule("0 9 * * *")["schedule_kind"] == "cron"
    assert parse_schedule("  every 2h  ")["interval_seconds"] == 7200


def test_parse_schedule_rejects_bad_input():
    for bad in ("bogus", "every 5s", "every 0h", "every 8d", "daily 25:00",
                "every", "0 9 * *", "0 9 * * * *"):
        with pytest.raises(ValueError):
            parse_schedule(bad)


def test_parse_schedule_rejects_too_frequent():
    with pytest.raises(ValueError, match="between 1 minute and 7 days"):
        parse_schedule("every 0m")


# ---------------------------------------------------------------------------
# Job CRUD (unit level, temp DB)
# ---------------------------------------------------------------------------

def test_job_crud_and_status(tmp_path):
    path = str(tmp_path / "sched.db")
    job = create_job("Open example.com and tell me the title", "every 6h",
                     allowed_domains=["example.com"], db_path=path)
    assert job["id"] and job["status"] == "active"
    assert job["schedule_kind"] == "interval"
    assert job["next_run_at"] is not None and job["next_run_at"] > time.time()
    assert job["allowed_domains"] == ["example.com"]
    assert get_job(job["id"], db_path=path)["instruction"].startswith("Open example.com")
    assert len(list_jobs(db_path=path)) == 1
    assert set_job_status(job["id"], "paused", db_path=path) is True
    assert get_job(job["id"], db_path=path)["status"] == "paused"
    with pytest.raises(ValueError):
        set_job_status(job["id"], "running", db_path=path)
    assert delete_job(job["id"], db_path=path) is True
    assert get_job(job["id"], db_path=path) is None
    assert delete_job(job["id"], db_path=path) is False


def test_create_job_validates_instruction_and_schedule(tmp_path):
    path = str(tmp_path / "sched2.db")
    with pytest.raises(ValueError):
        create_job("", "every 6h", db_path=path)
    with pytest.raises(ValueError):
        create_job("do it", "bogus", db_path=path)


# ---------------------------------------------------------------------------
# Claiming: due jobs claimed once, not-due and paused never claimed
# ---------------------------------------------------------------------------

def test_claim_due_jobs_only_due_and_active(tmp_path):
    path = str(tmp_path / "sched3.db")
    due = create_job("due job", "every 6h", db_path=path)
    future = create_job("future job", "every 6h", db_path=path)
    paused = create_job("paused job", "every 6h", db_path=path)
    set_job_status(paused["id"], "paused", db_path=path)
    # Push the due job's next_run into the past, the other's into the future.
    now = time.time()
    db.init_db(path)
    with db.get_connection(path) as conn:
        conn.execute("UPDATE scheduled_jobs SET next_run_at = ? WHERE id = ?", (now - 10, due["id"]))
        conn.execute("UPDATE scheduled_jobs SET next_run_at = ? WHERE id = ?", (now + 3600, future["id"]))
        conn.execute("UPDATE scheduled_jobs SET next_run_at = ? WHERE id = ?", (now - 10, paused["id"]))
        conn.commit()
    claimed = claim_due_jobs(now=now, db_path=path)
    assert [j["id"] for j in claimed] == [due["id"]]
    # Claimed once: next_run_at advanced, so a second claim finds nothing.
    assert claim_due_jobs(now=now, db_path=path) == []
    # last_run_at recorded at claim time.
    assert get_job(due["id"], db_path=path)["last_run_at"] is not None


# ---------------------------------------------------------------------------
# execute_job: creates a background task with the job's allow-list, and
# the task is pollable without a WebSocket client.
# ---------------------------------------------------------------------------

def test_execute_job_creates_background_task_with_allow_list(tmp_path, monkeypatch):
    path = str(tmp_path / "sched4.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job("Open example.com and tell me the title", "every 6h",
                     allowed_domains=["example.com"], db_path=path)

    from app.hub import hub as hub_singleton

    task_id = asyncio.run(execute_job(job, db_path=path))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.background is True
    # The job's allow-list — not the global one — was wired onto the task.
    assert record.allowed_domains == ["example.com"]
    # No extension is attached in tests, so the run stops honestly; the
    # important part is that it ran as a normal gated task and settled.
    # Stream D: an extension-disconnected browser run is "blocked",
    # not "failed" — the task did not fail, its dependency is missing.
    assert record.state in ("blocked", "failed", "completed", "awaiting_confirmation")
    # The job row records the run and its task id for polling.
    refreshed = get_job(job["id"], db_path=path)
    assert refreshed["last_task_id"] == task_id
    assert refreshed["last_run_at"] is not None


# ---------------------------------------------------------------------------
# HTTP API: scheduled endpoints
# ---------------------------------------------------------------------------

def test_scheduled_http_crud_and_validation(authed_client, tmp_path, monkeypatch):
    monkeypatch.setenv("PRIVAGENT_DB_PATH", str(tmp_path / "api.db"))
    res = authed_client.post("/api/scheduled", json={
        "instruction": "Check example.com daily", "schedule": "daily 09:00"})
    assert res.status_code == 201
    job_id = res.json()["id"]
    assert res.json()["schedule_kind"] == "cron"
    res = authed_client.get("/api/scheduled")
    assert res.status_code == 200
    assert len(res.json()["jobs"]) == 1
    # Bad schedule is a 422, not a 500.
    res = authed_client.post("/api/scheduled", json={
        "instruction": "Check example.com", "schedule": "bogus"})
    assert res.status_code == 422
    # Empty instruction is a 422.
    res = authed_client.post("/api/scheduled", json={
        "instruction": "", "schedule": "every 6h"})
    assert res.status_code == 422
    res = authed_client.delete(f"/api/scheduled/{job_id}")
    assert res.status_code == 200
    res = authed_client.delete(f"/api/scheduled/{job_id}")
    assert res.status_code == 404


def test_scheduled_http_accepts_conversation_id(authed_client, tmp_path, monkeypatch):
    # Stream D (Stream A §4): POST /api/scheduled accepts an optional
    # conversationId and stores it, so a direct API caller can name
    # the job's home chat.
    monkeypatch.setenv("PRIVAGENT_DB_PATH", str(tmp_path / "api.db"))
    res = authed_client.post("/api/scheduled", json={
        "instruction": "Check example.com daily", "schedule": "daily 09:00",
        "conversationId": "chat-api"})
    assert res.status_code == 201
    assert res.json()["conversation_id"] == "chat-api"


def test_scheduled_run_now_creates_pollable_task(authed_client, tmp_path, monkeypatch):
    monkeypatch.setenv("PRIVAGENT_DB_PATH", str(tmp_path / "api2.db"))
    res = authed_client.post("/api/scheduled", json={
        "instruction": "Open example.com and tell me the title",
        "schedule": "every 6h", "allowedDomains": ["example.com"]})
    assert res.status_code == 201
    job_id = res.json()["id"]
    res = authed_client.post(f"/api/scheduled/{job_id}/run-now")
    assert res.status_code == 200
    task_id = res.json()["taskId"]
    # Pollable without any WebSocket client attached.
    res = authed_client.get(f"/api/task/{task_id}")
    assert res.status_code == 200
    body = res.json()
    assert body["background"] is True
    assert body["allowedDomains"] == ["example.com"]
    # Unknown job id is a 404.
    res = authed_client.post("/api/scheduled/nope/run-now")
    assert res.status_code == 404


def test_scheduled_run_respects_allow_list_gate(tmp_path, monkeypatch):
    """A scheduled run with an allow-list that excludes the target
    domain must not navigate there: the gate is the same code path as
    interactive tasks (allowlist check in the planner/loop)."""
    path = str(tmp_path / "sched5.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    from app.hub import hub as hub_singleton
    from app.allowlist import url_allowed

    job = create_job("Open evil.com and tell me the title", "every 6h",
                     allowed_domains=["example.com"], db_path=path)
    task_id = asyncio.run(execute_job(job, db_path=path))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    # The task's effective allow-list excludes evil.com.
    assert not url_allowed("https://evil.com/", record.allowed_domains or [])
    assert url_allowed("https://example.com/", record.allowed_domains or [])


# ---------------------------------------------------------------------------
# Stream A: chat-scoped scheduled-job notifications.
#
# A job created in chat X posts its completion to chat X only, the
# outbox row + WS envelope carry that chat_id, the message is a short
# human price summary (never a raw tracking URL, never an artifact
# filename as the answer), and a no-change run posts nothing to chat.
# Mock provider only; temp DBs; no server started.
# ---------------------------------------------------------------------------

def _stream_a_chats(path):
    from app import db as _db

    _db.init_db(path)
    chat_x = _db.create_chat("Price watch chat", db_path=path)
    chat_y = _db.create_chat("LeetCode chat", db_path=path)
    return chat_x["id"], chat_y["id"]


def test_stream_a_completion_posts_to_origin_chat_only(tmp_path, monkeypatch):
    from app import db as _db
    from app.hub import hub as hub_singleton
    from app.monitoring_scheduler import list_unread_events
    from app.scheduler import _record_run_completion_sync

    path = str(tmp_path / "streamA1.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat_x, chat_y = _stream_a_chats(path)
    job = create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc?pid=XYZ123&lid=L1&utm_source=google "
        "every 30 minutes",
        "every 30m", conversation_id=chat_x, db_path=path)
    assert job["conversation_id"] == chat_x
    record = hub_singleton.new_task(job["instruction"], chat_id=chat_x)
    record.state = "completed"
    record.message = "Onida 1.5 Ton AC is ₹32,990 on Flipkart."
    result = _record_run_completion_sync(job["id"], record.task_id, db_path=path)
    assert result is not None and result["notified"] is True
    assert result["chat_id"] == chat_x
    # Chat X got the short message; chat Y got nothing.
    msgs_x = _db.get_messages(chat_x, db_path=path)
    assert any("₹32,990" in m["content"] for m in msgs_x)
    assert _db.get_messages(chat_y, db_path=path) == []
    # Outbox row carries the chat and a tracking-stripped link.
    notes = [e for e in list_unread_events(db_path=path)
             if e.get("kind") == "scheduled_completed"]
    assert len(notes) == 1
    assert notes[0]["chat_id"] == chat_x
    assert "pid=" not in notes[0]["summary"]
    assert "utm_" not in notes[0]["summary"]
    assert "flipkart.com" in notes[0]["summary"]


def test_stream_a_short_format_price_drop_and_artifact_link(tmp_path, monkeypatch):
    from app.hub import hub as hub_singleton
    from app.scheduler import _record_run_completion_sync, build_short_notification

    path = str(tmp_path / "streamA2.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat_x, _chat_y = _stream_a_chats(path)
    job = create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc?pid=XYZ123 every 30 minutes",
        "every 30m", conversation_id=chat_x, db_path=path)
    # Baseline run establishes ₹35,990.
    rec1 = hub_singleton.new_task(job["instruction"], chat_id=chat_x)
    rec1.state = "completed"
    rec1.message = "Onida 1.5 Ton AC is ₹35,990 on Flipkart."
    assert _record_run_completion_sync(job["id"], rec1.task_id, db_path=path)["notified"] is True
    # Drop run: short format with % change, message kept, artifact as
    # a download link — the filename never stands in for the answer.
    rec2 = hub_singleton.new_task(job["instruction"], chat_id=chat_x)
    rec2.state = "completed"
    rec2.message = "Onida 1.5 Ton AC is ₹32,990 on Flipkart."
    text = build_short_notification(
        job, "completed", rec2,
        [{"artifact_id": "a1", "filename": "check_for_this_ac.pptx"}],
        prev_price=35990)
    assert "₹32,990" in text and "(was ₹35,990, −8%)" in text
    assert "Onida 1.5 Ton AC" in text and "Flipkart" in text
    assert "every 30 minutes" not in text and "on Flipkart every" not in text
    assert "pid=" not in text
    assert text.split("📎")[0].strip().endswith(".") or "check_for_this" not in text.split("📎")[0]
    assert "/api/artifacts/a1/download" in text
    result = _record_run_completion_sync(job["id"], rec2.task_id, db_path=path)
    assert result["notified"] is True


def test_stream_a_no_change_run_posts_nothing_to_chat(tmp_path, monkeypatch):
    from app import db as _db
    from app.hub import hub as hub_singleton
    from app.monitoring_scheduler import count_unread_events, list_unread_events
    from app.scheduler import _record_run_completion_sync

    path = str(tmp_path / "streamA3.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat_x, _chat_y = _stream_a_chats(path)
    job = create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc every 30 minutes",
        "every 30m", conversation_id=chat_x, db_path=path)
    rec1 = hub_singleton.new_task(job["instruction"], chat_id=chat_x)
    rec1.state = "completed"
    rec1.message = "Onida 1.5 Ton AC is ₹32,990 on Flipkart."
    assert _record_run_completion_sync(job["id"], rec1.task_id, db_path=path)["notified"] is True
    before = len(_db.get_messages(chat_x, db_path=path))
    unread_before = count_unread_events(db_path=path)
    # Same price again: silent. No chat post, no unread notification.
    rec2 = hub_singleton.new_task(job["instruction"], chat_id=chat_x)
    rec2.state = "completed"
    rec2.message = "Onida 1.5 Ton AC is still ₹32,990 on Flipkart. No change."
    result = _record_run_completion_sync(job["id"], rec2.task_id, db_path=path)
    assert result is not None and result["notified"] is False
    assert len(_db.get_messages(chat_x, db_path=path)) == before
    assert count_unread_events(db_path=path) == unread_before
    # ...but the run IS recorded: a quiet outbox row for the Activity feed.
    with _db.get_connection(path) as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE kind='scheduled_no_change'"
        ).fetchone()[0]
    assert n == 1
    assert not [e for e in list_unread_events(unread_only=True, db_path=path)
                if e.get("kind") == "scheduled_no_change"]


def test_stream_a_migration_backfills_chat_from_watch(tmp_path, monkeypatch):
    """A pre-migration DB (scheduled_jobs without conversation_id)
    gains the column AND the chat of the watch whose URL the job
    targets; an unmatched job stays NULL, never guessed."""
    import sqlite3

    from app.scheduler import _ensure_scheduler_schema, get_job

    path = str(tmp_path / "streamA4.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE scheduled_jobs (id TEXT PRIMARY KEY, instruction TEXT NOT NULL,"
        " schedule TEXT NOT NULL, schedule_kind TEXT NOT NULL, cron TEXT,"
        " interval_seconds INTEGER, status TEXT NOT NULL DEFAULT 'active',"
        " next_run_at REAL, last_run_at REAL, last_task_id TEXT,"
        " allowed_domains TEXT NOT NULL DEFAULT '[]', long_horizon INTEGER NOT NULL DEFAULT 0,"
        " created_at REAL NOT NULL, updated_at REAL NOT NULL)")
    conn.execute(
        "CREATE TABLE monitoring_missions (id TEXT PRIMARY KEY, conversation_id TEXT,"
        " title TEXT NOT NULL, target_url TEXT NOT NULL, trigger_type TEXT NOT NULL DEFAULT 'interval',"
        " schedule_cron TEXT, interval_seconds INTEGER NOT NULL, condition_type TEXT NOT NULL DEFAULT 'text_change',"
        " condition_params TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'paused',"
        " last_run_at REAL, next_run_at REAL, last_state_hash TEXT, last_state_json TEXT,"
        " last_alert_hash TEXT, last_alert_at REAL, consecutive_failures INTEGER NOT NULL DEFAULT 0,"
        " created_at REAL NOT NULL)")
    conn.execute(
        "INSERT INTO monitoring_missions (id, conversation_id, title, target_url,"
        " interval_seconds, created_at) VALUES ('m1', 'chat-watch', 'Onida AC',"
        " 'https://www.flipkart.com/onida-ac/p/abc', 1800, 1)")
    conn.execute(
        "INSERT INTO scheduled_jobs (id, instruction, schedule, schedule_kind,"
        " interval_seconds, created_at, updated_at) VALUES ('j1',"
        " 'Check https://www.flipkart.com/onida-ac/p/abc every 30 minutes',"
        " 'every 30m', 'interval', 1800, 1, 1)")
    conn.execute(
        "INSERT INTO scheduled_jobs (id, instruction, schedule, schedule_kind,"
        " interval_seconds, created_at, updated_at) VALUES ('j2',"
        " 'Summarise my inbox daily', 'daily 09:00', 'cron', NULL, 1, 1)")
    conn.commit()
    conn.close()
    _ensure_scheduler_schema(path)
    assert get_job("j1", db_path=path)["conversation_id"] == "chat-watch"
    assert get_job("j2", db_path=path)["conversation_id"] is None


def test_run_now_observation_job_uses_direct_read_without_extension(
        authed_client, tmp_path, monkeypatch):
    """Stream D2 (Feature 2): run-now on an OBSERVATION job must take
    the direct isolated read (the same read as a scheduled tick), not
    run_task. run_task dies at the extension gate with no extension
    connected ("Blocked: the Chrome extension is not connected"),
    while the tick of the SAME job succeeds — seen live 2026-12-03.
    Uses a loopback fixture page, so no live site is hit."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = (b"<html><head><title>Run-now fixture</title></head><body>"
                    b"<main><h1>Run-now fixture page</h1>"
                    b"<p>Run-now fixture page text, served locally.</p>"
                    b"</main></body></html>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/notes"
        monkeypatch.setenv("PRIVAGENT_DB_PATH", str(tmp_path / "runnow.db"))
        res = authed_client.post("/api/scheduled", json={
            "instruction": f"Check {url} every 2 minutes",
            "schedule": "every 2m"})
        assert res.status_code == 201, res.text
        job_id = res.json()["id"]
        assert res.json()["task_type"] == "observation"
        res = authed_client.post(f"/api/scheduled/{job_id}/run-now")
        assert res.status_code == 200, res.text
        task_id = res.json()["taskId"]
        assert task_id
        # Pollable immediately, like the loop path.
        res = authed_client.get(f"/api/task/{task_id}")
        assert res.status_code == 200
        assert res.json()["background"] is True
        # The direct read completes without any extension connected.
        outcome = None
        for _ in range(60):
            time.sleep(0.5)
            jobs = authed_client.get("/api/scheduled").json()["jobs"]
            row = next(j for j in jobs if j["id"] == job_id)
            if row.get("last_outcome"):
                outcome = row
                break
        assert outcome is not None, "run-now never recorded an outcome"
        assert outcome["last_outcome"] == "completed", outcome
        assert "Run-now fixture" in (outcome.get("last_run_summary") or ""), outcome
    finally:
        server.shutdown()
        server.server_close()
