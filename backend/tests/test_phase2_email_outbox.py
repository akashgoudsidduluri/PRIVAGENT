"""Phase 2 item 2.12 (P2-24 / S7-9): email alerts through the outbox.

An email-mission tick that raises a neglect alert must produce an
outbox row (not only a chat message) — with the 2.1 structured
alert shape, the mission's chat as conversation_id, and a dedup
key that makes a re-tick a no-op. The outbox row is posted even
when the mission has no conversation_id (the chat message is
skipped then, but the outbox is the primary alert surface).
"""
from __future__ import annotations

import pytest

from app import db
from app.email_intelligence import sync_engine
from app.email_intelligence.controlled_mailbox import ControlledTestMailbox
from app.email_intelligence.sync_engine import run_email_mission_tick
from app.monitoring_scheduler import list_unread_events


@pytest.fixture
def email_db(tmp_path, monkeypatch):
    path = str(tmp_path / "p212.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    return path


@pytest.fixture
def mailbox():
    return ControlledTestMailbox(account_email="tester.privagent@gmail.com")


def _outbox_alerts(path):
    return [e for e in list_unread_events(db_path=path)
            if e.get("kind") == "email_important_alert"]


@pytest.mark.asyncio
async def test_tick_posts_outbox_row_per_neglect_alert(email_db, mailbox, monkeypatch):
    monkeypatch.setattr(sync_engine, "_demo_mailbox", mailbox)
    chat = db.create_chat("Phase 2 chat", db_path=email_db)["id"]
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        conversation_id=chat,
        db_path=email_db,
    )
    result = await run_email_mission_tick(mission["id"], db_path=email_db)
    assert result["status"] == "success"

    notifs = db.get_email_notifications(mission["id"], db_path=email_db)
    assert len(notifs) >= 3
    alerts = _outbox_alerts(email_db)
    # One outbox row per neglect notification — no more, no fewer.
    assert len(alerts) == len(notifs)
    assert {a["diff_data"]["message_id"] for a in alerts} == {
        n["message_id"] for n in notifs}
    for alert in alerts:
        assert alert["conversation_id"] == chat
        assert alert["result_kind"] == "email_alert"
        assert alert["status"] == "changed"
        assert alert["checked_at"] is not None
        assert alert["diff_data"]["sender"]
        assert alert["diff_data"]["recommended_action"]
        # No fabricated action link (2.19 rule).
        assert alert.get("action_url") is None
    # The chat messages still land too (the outbox is in addition).
    msgs = db.get_messages(chat, db_path=email_db)
    assert any("Important Email Alert" in (m.get("content") or "")
               for m in msgs)


@pytest.mark.asyncio
async def test_second_tick_adds_no_duplicate_outbox_rows(email_db, mailbox, monkeypatch):
    monkeypatch.setattr(sync_engine, "_demo_mailbox", mailbox)
    chat = db.create_chat("Phase 2 chat", db_path=email_db)["id"]
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        conversation_id=chat,
        db_path=email_db,
    )
    await run_email_mission_tick(mission["id"], db_path=email_db)
    first = _outbox_alerts(email_db)
    assert first
    result2 = await run_email_mission_tick(mission["id"], db_path=email_db)
    assert result2["status"] == "success"
    second = _outbox_alerts(email_db)
    assert len(second) == len(first)
    assert {a["id"] for a in second} == {a["id"] for a in first}


@pytest.mark.asyncio
async def test_outbox_posted_without_conversation_id(email_db, mailbox, monkeypatch):
    monkeypatch.setattr(sync_engine, "_demo_mailbox", mailbox)
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        db_path=email_db,
    )
    assert mission.get("conversation_id") is None
    result = await run_email_mission_tick(mission["id"], db_path=email_db)
    assert result["status"] == "success"
    alerts = _outbox_alerts(email_db)
    assert alerts
    assert all(a["conversation_id"] is None for a in alerts)
