"""Phase 1.5 remainder (S7-3, High) — text_change condition + text_hash
+ second-run silence.

A title/website check names no condition in the objective
(``simple_search``, ``condition=None``), so before this fix no change
was ever evaluated and every run notified identically. The scheduler
now derives a ``text_change`` condition for non-price observation
jobs; ``build_observation`` records ``text_hash`` (SHA-256 of the
normalised text) and the evaluator compares hashes. The first run
baselines (notifies with the title); the second identical run is
``unchanged`` and, for a change-only job, silent; a genuinely changed
page notifies again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json

from app import db
from app.scheduler import _run_observation_job_direct, create_job
from app.task_types import build_observation, evaluate_observation_condition


def test_text_hash_is_sha256_of_normalised_text():
    obs = build_observation(
        None,
        {"text": "Welcome to Python.org", "page_title": "Welcome to Python.org",
         "url": "https://www.python.org"},
    )
    assert obs.text_hash == hashlib.sha256(
        b"Welcome to Python.org").hexdigest()
    # Whitespace differences do not change the hash.
    obs2 = build_observation(
        None, {"text": "Welcome   to\nPython.org", "url": "https://www.python.org"})
    assert obs2.text_hash == obs.text_hash
    obs3 = build_observation(
        None, {"text": "Welcome to Python.org — changed", "url": "https://www.python.org"})
    assert obs3.text_hash != obs.text_hash


def test_text_change_evaluates_by_hash():
    prev = build_observation(
        None, {"text": "Hello world", "url": "http://127.0.0.1/x"},
        condition={"kind": "text_change"}, previous=None).to_dict()
    assert prev["text_hash"]
    # Same text modulo whitespace: unchanged, no notify.
    same = build_observation(
        None, {"text": "Hello   world", "url": "http://127.0.0.1/x"},
        condition={"kind": "text_change"}, previous=prev)
    assert (same.condition_met, same.status, same.notify) == (False, "unchanged", False)
    # Different text: changed, notify.
    changed = build_observation(
        None, {"text": "Hello brave new world", "url": "http://127.0.0.1/x"},
        condition={"kind": "text_change"}, previous=prev)
    assert (changed.condition_met, changed.status, changed.notify) == (True, "changed", True)
    # Evaluator-level: hash decides even when the excerpt is identical
    # (both excerpts are the same 500-char prefix).
    from app.task_types import MonitoringObservation

    obs = MonitoringObservation(text_excerpt="x" * 500, text_hash="aaa")
    met, status, notify = evaluate_observation_condition(
        obs, {"kind": "text_change"},
        {"text_excerpt": "x" * 500, "text_hash": "aaa"})
    assert (met, status, notify) == (False, "unchanged", False)
    met, status, notify = evaluate_observation_condition(
        obs, {"kind": "text_change"},
        {"text_excerpt": "x" * 500, "text_hash": "bbb"})
    assert (met, status, notify) == (True, "changed", True)


def _outbox_rows(path, job_id):
    with db.get_connection(path) as conn:
        rows = conn.execute(
            "SELECT kind, summary, diff_data FROM notification_outbox "
            "WHERE ref_id=? ORDER BY rowid",
            (job_id,)).fetchall()
    return [(r["kind"], r["summary"], json.loads(r["diff_data"] or "{}"))
            for r in rows]


def test_second_identical_title_run_is_unchanged_and_silent(tmp_path, monkeypatch):
    """Two identical runs of the Python.org title job: run 1 notifies
    with the title, run 2 is unchanged and silent (change-only job).
    A third run with different text notifies again as changed."""
    path = str(tmp_path / "phase15.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    # Phase 1.6: this job asks to "save the result", so its runs
    # write the cumulative file — point the writer at tmp_path so
    # the test never touches backend/data/artifacts.
    monkeypatch.setattr(
        "app.cumulative_result.ARTIFACTS_DIR", tmp_path / "artifacts")
    job = create_job(
        "Every morning at 9 AM IST, check the title of "
        "https://www.python.org and save the result.",
        "daily 09:00", db_path=path)
    assert job["task_type"] == "observation"

    current = {"text": "Welcome to Python.org",
               "page_title": "Welcome to Python.org"}

    def fake_fetch(url):
        return {"text": current["text"], "page_title": current["page_title"],
                "url": url}

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback", fake_fetch)

    asyncio.run(_run_observation_job_direct(job, db_path=path))
    rows = _outbox_rows(path, job["id"])
    assert [k for k, _, _ in rows] == ["scheduled_completed"]
    # 1.5 acceptance (a): the title notification wording, plus the
    # 1.6 cumulative-artifact link (this job asks to "save the
    # result", so the notification links to the saved file — the
    # bare wording is pinned exactly by
    # test_short_notification_title_check in test_see_demo_fixes.py).
    assert rows[0][1].startswith(
        "🔔 Python.org — Daily title check / "
        "Website title: Welcome to Python.org")
    assert f"scheduled-{job['id']}.md" in rows[0][1]
    assert rows[0][2]["observation"]["status"] == "observed"
    assert rows[0][2]["observation"]["text_hash"]

    # Second identical run: unchanged + silent.
    asyncio.run(_run_observation_job_direct(job, db_path=path))
    rows = _outbox_rows(path, job["id"])
    assert [k for k, _, _ in rows] == [
        "scheduled_completed", "scheduled_no_change"]
    assert rows[1][2]["observation"]["status"] == "unchanged"
    assert rows[1][2]["observation"]["text_hash"] == \
        rows[0][2]["observation"]["text_hash"]

    # Finding (f): pin the obs_status == "unchanged" branch itself,
    # not just the silent outcome. This message carries no no-change
    # wording and no prices, and there is no previous price — so only
    # the status branch can return True.
    from app.scheduler import _is_no_change_run

    _plain_msg = "Website title: Welcome to Python.org"
    assert _is_no_change_run("completed", _plain_msg, None, [],
                             obs_status="unchanged") is True
    assert _is_no_change_run("completed", _plain_msg, None, [],
                             obs_status="changed") is False
    assert _is_no_change_run("completed", _plain_msg, None, [],
                             obs_status=None) is False

    # Third run, page changed: notifies again as changed.
    current["text"] = "Welcome to Python.org — new homepage copy"
    current["page_title"] = "Welcome to Python.org — new homepage copy"
    asyncio.run(_run_observation_job_direct(job, db_path=path))
    rows = _outbox_rows(path, job["id"])
    assert [k for k, _, _ in rows] == [
        "scheduled_completed", "scheduled_no_change", "scheduled_completed"]
    assert rows[2][2]["observation"]["status"] == "changed"
    assert "new homepage copy" in rows[2][1]
