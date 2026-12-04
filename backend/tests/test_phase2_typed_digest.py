"""Phase 2 item 2.19 (S7-7/8): typed actions + digest-vs-alert.

- A daily_price routine run (condition not met) is a DIGEST:
  kind "scheduled_digest", result_kind "digest", feed-only
  (notified False, no toast), carrying the typed action from the
  structured presentation.
- A daily_price run whose condition fires is an ALERT
  (scheduled_completed, notified True) — the 2.5 first-tick firing
  is exactly such a run.
- A non-daily price routine run stays a quiet no-change row, and a
  daily title check stays an alert (not a digest).
"""
from __future__ import annotations

from app import db
from app.hub import hub as hub_singleton
from app.monitoring_scheduler import list_unread_events
from app.scheduler import _record_run_completion_sync, create_job


def _chat(path):
    db.init_db(path)
    return db.create_chat("Phase 2 chat", db_path=path)["id"]


def _daily_price_job(path, chat):
    return create_job(
        "Every morning at 9 AM IST, check the price of Onida 1.5 Ton AC "
        "on Flipkart https://www.flipkart.com/onida-ac/p/abc and tell me "
        "if it drops below ₹40,000",
        "daily 09:00", conversation_id=chat, db_path=path)


def _price_run(job_id, chat, path, *, price):
    rec = hub_singleton.new_task("check price", chat_id=chat)
    rec.state = "completed"
    rec.message = f"Onida AC is ₹{price:,} on Flipkart."
    rec.last_observation = {
        "status": "observed", "ok": True, "price": float(price),
        "currency": "INR", "product_name": "Onida AC",
        "page_title": "Onida AC",
        "text_excerpt": f"Onida AC ₹{price:,}",
        "url": "https://www.flipkart.com/onida-ac/p/abc",
        "condition": {"kind": "below_price", "threshold": 40000},
    }
    return _record_run_completion_sync(job_id, rec.task_id, db_path=path)


def _rows(path, kind):
    return [e for e in list_unread_events(db_path=path)
            if e.get("kind") == kind]


def test_daily_price_routine_run_is_a_digest(tmp_path, monkeypatch):
    path = str(tmp_path / "p219.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = _daily_price_job(path, chat)
    # Price above the threshold: the condition does not fire.
    result = _price_run(job["id"], chat, path, price=45990)
    assert result is not None and result["notified"] is False

    digests = _rows(path, "scheduled_digest")
    assert len(digests) == 1
    row = digests[0]
    assert row["title"] == "Daily price digest"
    assert row["result_kind"] == "digest"
    assert "₹45,990" in row["summary"]
    # Typed action from the structured presentation — the store link.
    assert row["action_label"] == "Open Flipkart"
    assert row["action_url"] == "https://www.flipkart.com/onida-ac/p/abc"
    # No alert row was posted for this routine run.
    assert _rows(path, "scheduled_completed") == []


def test_daily_price_condition_fired_is_an_alert_not_a_digest(tmp_path, monkeypatch):
    path = str(tmp_path / "p219b.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = _daily_price_job(path, chat)
    _price_run(job["id"], chat, path, price=45990)  # baseline digest
    result = _price_run(job["id"], chat, path, price=32990)  # drop fires
    assert result is not None and result["notified"] is True

    assert len(_rows(path, "scheduled_digest")) == 1  # only the baseline
    alerts = _rows(path, "scheduled_completed")
    assert len(alerts) == 1
    assert "₹32,990" in alerts[0]["summary"]
    assert "(was ₹45,990" in alerts[0]["summary"]
    assert alerts[0]["result_kind"] == "price"


def test_non_daily_price_routine_run_is_no_change_not_digest(tmp_path, monkeypatch):
    path = str(tmp_path / "p219c.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)
    _price_run(job["id"], chat, path, price=45990)  # baseline notifies
    result = _price_run(job["id"], chat, path, price=45990)  # unchanged
    assert result is not None and result["notified"] is False
    assert _rows(path, "scheduled_digest") == []
    assert len(_rows(path, "scheduled_no_change")) == 1


def test_daily_title_check_is_not_a_digest(tmp_path, monkeypatch):
    path = str(tmp_path / "p219d.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    chat = _chat(path)
    job = create_job(
        "Every morning at 9 AM IST, check the title of "
        "https://www.python.org and save the result.",
        "daily 09:00", conversation_id=chat, db_path=path)
    rec = hub_singleton.new_task(job["instruction"], chat_id=chat)
    rec.state = "completed"
    rec.message = "Website title: Welcome to Python.org"
    rec.last_observation = {
        "status": "observed", "ok": True,
        "page_title": "Welcome to Python.org",
        "text_excerpt": "Welcome to Python.org",
        "url": "https://www.python.org",
    }
    result = _record_run_completion_sync(job["id"], rec.task_id, db_path=path)
    assert result is not None and result["notified"] is True
    assert _rows(path, "scheduled_digest") == []
    assert len(_rows(path, "scheduled_completed")) == 1
