"""Phase 1.7 (S1-F6) — run-now claims the in-flight guard.

``start_job`` claims the job in ``_IN_FLIGHT_JOBS`` (task id in
``_IN_FLIGHT_TASKS``), released on the run task's done-callback. A
second start while a run is in flight raises ``JobAlreadyRunning``
and the run-now endpoint answers 409 with the in-flight task id.
Two concurrent run-nows therefore produce exactly ONE execution
and exactly ONE ``scheduled_completed`` outbox row.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from app import db
from app.scheduler import JobAlreadyRunning, create_job, start_job


def _completed_count(path, job_id):
    with db.get_connection(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE ref_id=? "
            "AND kind='scheduled_completed'",
            (job_id,)).fetchone()[0]


def test_second_start_job_while_running_raises_with_task_id(tmp_path, monkeypatch):
    path = str(tmp_path / "phase17.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job("Check http://127.0.0.1:9/x every 2 minutes",
                     "every 2m", task_type="observation", db_path=path)

    async def slow_observe(job_arg, db_path=None):
        await asyncio.sleep(1.0)
        from app.task_types import MonitoringObservation

        obs = MonitoringObservation(
            status="observed", ok=True, url="http://127.0.0.1:9/x",
            text_excerpt="slow fixture page", title="slow fixture")
        return obs, "Checked slow fixture: slow fixture page. http://127.0.0.1:9/x", True

    monkeypatch.setattr("app.scheduler._observe_job", slow_observe)

    async def main():
        first_id, first = start_job(job, db_path=path)
        with pytest.raises(JobAlreadyRunning) as excinfo:
            start_job(job, db_path=path)
        assert excinfo.value.task_id == first_id
        assert excinfo.value.job_id == job["id"]
        await first
        # The guard is released when the run settles: a third start works.
        third_id, third = start_job(job, db_path=path)
        assert third_id != first_id
        await third

    asyncio.run(main())
    assert _completed_count(path, job["id"]) == 2


def test_two_concurrent_run_nows_produce_one_execution(
        authed_client, tmp_path, monkeypatch):
    """Acceptance, end to end: two run-nows on the same job while the
    first is still reading → one 200, one 409 naming the in-flight
    task, exactly one scheduled_completed outbox row."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = (b"<html><head><title>Guard fixture</title></head><body>"
                    b"<main><h1>Guard fixture page</h1>"
                    b"<p>Guard fixture page text, served locally.</p>"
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
        path = str(tmp_path / "phase17http.db")
        monkeypatch.setenv("PRIVAGENT_DB_PATH", path)

        def slow_fetch(fetch_url):
            time.sleep(3)
            return {"text": "Guard fixture page text, served locally.",
                    "page_title": "Guard fixture",
                    "url": fetch_url}

        monkeypatch.setattr(
            "app.monitor_check.fetch_observation_with_browser_fallback",
            slow_fetch)
        res = authed_client.post("/api/scheduled", json={
            "instruction": f"Check {url} every 2 minutes",
            "schedule": "every 2m"})
        assert res.status_code == 201, res.text
        job_id = res.json()["id"]
        assert res.json()["task_type"] == "observation"

        first = authed_client.post(f"/api/scheduled/{job_id}/run-now")
        assert first.status_code == 200, first.text
        first_task = first.json()["taskId"]
        # The first run is still inside its 3s read: the second
        # run-now must be refused, naming the in-flight task.
        second = authed_client.post(f"/api/scheduled/{job_id}/run-now")
        assert second.status_code == 409, second.text
        assert second.json()["detail"]["taskId"] == first_task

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
        assert _completed_count(path, job_id) == 1
        # Guard released after the run: a later run-now works again.
        third = authed_client.post(f"/api/scheduled/{job_id}/run-now")
        assert third.status_code == 200, third.text
    finally:
        server.shutdown()
        server.server_close()
