"""Phase 1.8 (S1-F3/S7-3) — empty observations are not completed.

``build_observation`` requires non-empty text (or a validated field
— a price, or the parsed page title) for ``ok=True``; a no-data
observation becomes ``unavailable`` / ``ok=False`` with reason
``no_data``, and a no-data run is never re-scored ``unchanged`` by
the change evaluator.
"""
from __future__ import annotations

import asyncio

from app import db
from app.scheduler import _run_observation_job_direct, create_job
from app.task_types import build_observation


def test_empty_observation_is_unavailable():
    # The observation is the second argument (the first is a price read).
    obs = build_observation(None, {"text": ""})
    assert obs.ok is False
    assert obs.status == "unavailable"
    assert obs.reason == "no_data"
    # Whitespace-only and absent text are the same no-data case.
    assert build_observation(None, {"text": "   \n "}).ok is False
    assert build_observation(None, {}).ok is False
    assert build_observation(None, {"text": ""}).status == "unavailable"


def test_empty_observation_with_previous_stays_unavailable():
    prev = build_observation(
        None, {"text": "Hello world", "url": "http://127.0.0.1/x"},
        condition={"kind": "text_change"}, previous=None).to_dict()
    obs = build_observation(
        None, {"text": "", "url": "http://127.0.0.1/x"},
        condition={"kind": "text_change"}, previous=prev)
    assert obs.ok is False
    assert obs.status == "unavailable"
    assert obs.reason == "no_data"
    # Never re-scored "unchanged" (which would silence the run).
    assert obs.condition_met is None


def test_validated_field_counts_as_data():
    # A parsed page title alone is data: the title answer can serve.
    titled = build_observation(
        None, {"text": "", "page_title": "Example Domain",
               "url": "http://127.0.0.1/x"})
    assert titled.ok is True
    assert titled.status == "observed"
    # A structured price alone is data too.
    priced = build_observation(
        None, {"text": "", "price_info": {"price": 99.0},
               "url": "http://127.0.0.1/x"})
    assert priced.ok is True
    assert priced.price == 99.0


def test_explicit_failed_observation_keeps_its_reason():
    obs = build_observation(
        None, {"ok": False, "reason": "connection reset",
               "url": "http://127.0.0.1/x"})
    assert obs.ok is False
    assert obs.status == "unavailable"
    assert obs.reason == "connection reset"


def test_empty_observation_job_run_is_not_completed(tmp_path, monkeypatch):
    """End to end: a job whose read returns no text records failed,
    not completed, with an honest outbox row."""
    path = str(tmp_path / "phase18.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    monkeypatch.setattr(
        "app.cumulative_result.ARTIFACTS_DIR", tmp_path / "artifacts")
    job = create_job(
        "Every morning at 9 AM IST, check the title of https://www.python.org.",
        "daily 09:00", db_path=path)
    assert job["task_type"] == "observation"
    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback",
        lambda url: {"text": "", "url": url})
    asyncio.run(_run_observation_job_direct(job, db_path=path))
    with db.get_connection(path) as conn:
        kinds = [r["kind"] for r in conn.execute(
            "SELECT kind FROM notification_outbox WHERE ref_id=? ORDER BY rowid",
            (job["id"],)).fetchall()]
    assert kinds == ["scheduled_failed"], kinds
    from app.scheduler import get_job

    assert get_job(job["id"], db_path=path)["last_outcome"] == "failed"
