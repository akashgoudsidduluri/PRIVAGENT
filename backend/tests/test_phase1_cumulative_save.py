"""Phase 1.6 (S1-F2/S7-5) — cumulative "save the result".

An explicit save request persists the job's structured result as ONE
cumulative per-job Markdown file, updated in place each run — history
accumulates, no new document per tick — and the notification links
to it. A job without a save request produces ZERO artifacts.
"""
from __future__ import annotations

import asyncio
import json

from app import db
from app.scheduler import _run_observation_job_direct, create_job


def _artifacts_for_job(path, job_id):
    with db.get_connection(path) as conn:
        rows = conn.execute(
            "SELECT artifact_id, filename, filepath, file_format, metadata "
            "FROM artifacts ORDER BY rowid").fetchall()
    out = []
    for r in rows:
        meta = json.loads(r["metadata"] or "{}")
        if meta.get("job_id") == job_id:
            out.append(dict(r))
    return out


def _outbox_rows(path, job_id):
    with db.get_connection(path) as conn:
        rows = conn.execute(
            "SELECT kind, summary FROM notification_outbox "
            "WHERE ref_id=? ORDER BY rowid", (job_id,)).fetchall()
    return [(r["kind"], r["summary"]) for r in rows]


def _run_twice(path, job, monkeypatch, first, second):
    current = dict(first)

    def fake_fetch(url):
        return {"text": current["text"], "page_title": current["page_title"],
                "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback", fake_fetch)
    asyncio.run(_run_observation_job_direct(job, db_path=path))
    current.update(second)
    asyncio.run(_run_observation_job_direct(job, db_path=path))


def test_save_request_has_exactly_one_cumulative_artifact_after_two_runs(
        tmp_path, monkeypatch):
    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Every morning at 9 AM IST, check the title of "
        "https://www.python.org and save the result.",
        "daily 09:00", db_path=path)
    assert job["task_type"] == "observation"
    _run_twice(
        path, job, monkeypatch,
        {"text": "Welcome to Python.org",
         "page_title": "Welcome to Python.org"},
        {"text": "Welcome to Python.org — new copy",
         "page_title": "Welcome to Python.org — new copy"})

    arts = _artifacts_for_job(path, job["id"])
    assert len(arts) == 1, arts
    art = arts[0]
    assert art["artifact_id"] == f"scheduled-{job['id']}"
    assert art["file_format"] == "markdown"
    assert art["filename"] == f"scheduled-{job['id']}.md"
    content = (art_dir / art["filename"]).read_text(encoding="utf-8")
    # History accumulates: both runs' entries, in one file, in place.
    assert content.count("<!-- run: ") == 2
    assert "Welcome to Python.org" in content
    assert "Welcome to Python.org — new copy" in content
    assert "## Run " in content
    # The notification links to the cumulative artifact.
    rows = _outbox_rows(path, job["id"])
    assert any("/api/artifacts/scheduled-" in s for _, s in rows), rows
    assert any(f"scheduled-{job['id']}.md" in s for _, s in rows), rows


def test_cumulative_append_same_task_id_appends_once(tmp_path, monkeypatch):
    """Finding (a): re-running the same task id appends nothing —
    one marker, one artifact row, second call returns the row."""
    from app.cumulative_result import append_cumulative_result

    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16a.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Check the title of https://www.python.org every day and "
        "save the result.",
        "daily 09:00", db_path=path)
    row1 = append_cumulative_result(
        job, task_id="task-same", outcome="completed",
        answer="Website title: Welcome to Python.org", db_path=path)
    assert row1 is not None
    row2 = append_cumulative_result(
        job, task_id="task-same", outcome="completed",
        answer="Website title: Welcome to Python.org", db_path=path)
    assert row2 is not None
    assert row2["artifact_id"] == row1["artifact_id"]
    content = (art_dir / f"scheduled-{job['id']}.md").read_text(encoding="utf-8")
    assert content.count("<!-- run: task-same -->") == 1
    assert content.count("<!-- run: ") == 1
    assert len(_artifacts_for_job(path, job["id"])) == 1


def test_cumulative_append_concurrent_tasks_all_land_no_temp_left(
        tmp_path, monkeypatch):
    """Finding (a): concurrent appends with distinct task ids all
    land exactly once, the file stays complete, and no temp file is
    left behind (atomic write + lock)."""
    import threading

    from app.cumulative_result import append_cumulative_result

    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16a2.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Check the title of https://www.python.org every day and "
        "save the result.",
        "daily 09:00", db_path=path)
    errors: list[BaseException] = []

    def _append(i):
        try:
            append_cumulative_result(
                job, task_id=f"task-t{i}", outcome="completed",
                answer=f"Run {i}", db_path=path)
        except BaseException as exc:  # noqa: BLE001 — collected, re-raised below
            errors.append(exc)

    threads = [threading.Thread(target=_append, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    content = (art_dir / f"scheduled-{job['id']}.md").read_text(encoding="utf-8")
    assert content.count("<!-- run: ") == 8
    assert all(f"<!-- run: task-t{i} -->" in content for i in range(8))
    # Atomic write: no temp file survives, file decodes whole.
    assert list(art_dir.glob("*.tmp")) == []
    arts = _artifacts_for_job(path, job["id"])
    assert len(arts) == 1
    import json as _json

    assert _json.loads(arts[0]["metadata"])["runs"] == 8


def test_cumulative_append_failed_replace_leaves_file_intact(
        tmp_path, monkeypatch):
    """Finding (a): a crash between temp write and replace (simulated
    by a raising os.replace) leaves the previous file intact and no
    temp file behind — never half-written."""
    import os

    from app.cumulative_result import append_cumulative_result

    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16a3.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Check the title of https://www.python.org every day and "
        "save the result.",
        "daily 09:00", db_path=path)
    append_cumulative_result(
        job, task_id="task-first", outcome="completed",
        answer="First run", db_path=path)
    before = (art_dir / f"scheduled-{job['id']}.md").read_text(encoding="utf-8")

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated crash at replace")

    monkeypatch.setattr(os, "replace", _boom)
    import pytest

    with pytest.raises(RuntimeError, match="simulated crash at replace"):
        append_cumulative_result(
            job, task_id="task-second", outcome="completed",
            answer="Second run", db_path=path)
    after = (art_dir / f"scheduled-{job['id']}.md").read_text(encoding="utf-8")
    assert after == before
    assert list(art_dir.glob("*.tmp")) == []


def test_cumulative_orphan_file_repairs_missing_artifact_row(
        tmp_path, monkeypatch):
    """Finding (b): file exists with the run marker but no artifact
    row (crash between file write and db.save_artifact) — the next
    call repairs the row from the file instead of returning None."""
    from app.cumulative_result import append_cumulative_result

    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Check the title of https://www.python.org every day and "
        "save the result.",
        "daily 09:00", db_path=path)
    row = append_cumulative_result(
        job, task_id="task-orphan", outcome="completed",
        answer="Website title: Welcome to Python.org", db_path=path)
    assert row is not None
    # Simulate the crash window: file on disk, row gone.
    with db.get_connection(path) as conn:
        conn.execute("DELETE FROM artifacts WHERE artifact_id=?",
                     (f"scheduled-{job['id']}",))
        conn.commit()
    assert db.get_artifact(f"scheduled-{job['id']}", db_path=path) is None
    before = (art_dir / f"scheduled-{job['id']}.md").read_text(encoding="utf-8")
    repaired = append_cumulative_result(
        job, task_id="task-orphan", outcome="completed",
        answer="Website title: Welcome to Python.org", db_path=path)
    assert repaired is not None
    assert repaired["artifact_id"] == f"scheduled-{job['id']}"
    assert repaired["filename"] == f"scheduled-{job['id']}.md"
    assert repaired["file_format"] == "markdown"
    assert repaired["metadata"]["runs"] == 1
    assert repaired["metadata"]["cumulative"] is True
    # The file itself is untouched: still exactly one entry.
    after = (art_dir / f"scheduled-{job['id']}.md").read_text(encoding="utf-8")
    assert after == before
    assert after.count("<!-- run: ") == 1
    # And the row persists for the next call.
    again = append_cumulative_result(
        job, task_id="task-orphan", outcome="completed",
        answer="Website title: Welcome to Python.org", db_path=path)
    assert again is not None
    assert again["artifact_id"] == f"scheduled-{job['id']}"
    assert len(_artifacts_for_job(path, job["id"])) == 1


def test_save_request_as_markdown_stays_markdown(tmp_path, monkeypatch):
    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Check the title of https://www.python.org every day and "
        "save the result as markdown.",
        "daily 09:00", db_path=path)
    current = {"text": "Welcome to Python.org",
               "page_title": "Welcome to Python.org"}

    def fake_fetch(url):
        return {"text": current["text"], "page_title": current["page_title"],
                "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback", fake_fetch)
    asyncio.run(_run_observation_job_direct(job, db_path=path))
    arts = _artifacts_for_job(path, job["id"])
    assert len(arts) == 1
    assert arts[0]["file_format"] == "markdown"
    assert arts[0]["filename"].endswith(".md")
    assert json.loads(arts[0]["metadata"])["requested_format"] == "markdown"


def test_save_request_as_pdf_records_both_formats_honestly(
        tmp_path, monkeypatch):
    """Finding (d): a job asking 'save the result as PDF' gets a
    Markdown file — the artifact row must never claim the FILE is a
    PDF: requested_format pdf, saved_format markdown, file .md."""
    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16d.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Check the title of https://www.python.org every day and "
        "save the result as PDF.",
        "daily 09:00", db_path=path)
    current = {"text": "Welcome to Python.org",
               "page_title": "Welcome to Python.org"}

    def fake_fetch(url):
        return {"text": current["text"], "page_title": current["page_title"],
                "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback", fake_fetch)
    asyncio.run(_run_observation_job_direct(job, db_path=path))
    arts = _artifacts_for_job(path, job["id"])
    assert len(arts) == 1
    art = arts[0]
    assert art["filename"].endswith(".md")
    assert art["file_format"] == "markdown"
    assert (art_dir / art["filename"]).read_text(
        encoding="utf-8").startswith("# Saved results")
    meta = json.loads(art["metadata"])
    assert meta["requested_format"] == "pdf"
    assert meta["saved_format"] == "markdown"
    # No field anywhere implies the file itself is a PDF.
    assert "pdf" not in art["file_format"]
    assert not art["filename"].endswith(".pdf")


def test_job_without_save_request_produces_zero_artifacts(tmp_path, monkeypatch):
    art_dir = tmp_path / "artifacts"
    monkeypatch.setattr("app.cumulative_result.ARTIFACTS_DIR", art_dir)
    path = str(tmp_path / "phase16c.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = create_job(
        "Every morning at 9 AM IST, check the title of https://www.python.org.",
        "daily 09:00", db_path=path)
    assert job["task_type"] == "observation"
    _run_twice(
        path, job, monkeypatch,
        {"text": "Welcome to Python.org",
         "page_title": "Welcome to Python.org"},
        {"text": "Welcome to Python.org — new copy",
         "page_title": "Welcome to Python.org — new copy"})

    with db.get_connection(path) as conn:
        n = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
    assert n == 0
    assert list(art_dir.glob("*")) == []
    # The runs still notified/recorded — only the file is absent.
    rows = _outbox_rows(path, job["id"])
    assert len(rows) == 2
    assert all("📎" not in summary for _, summary in rows)
    # Finding (c): the completed notification says so explicitly —
    # zero artifacts alone is silent about it.
    assert rows[0][0] == "scheduled_completed"
    assert "no file saved" in rows[0][1].lower()
