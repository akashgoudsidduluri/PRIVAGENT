"""Stream C tests: real email-body parsing, body-aware classification,
PII redaction at storage, and chat-driven in-place mission updates.

Mock provider only; temp DBs live under /tmp/streamC/ (never port 8000,
never a live Gmail account). Raw secrets used below are synthetic test
values (4111..., 849201, ...) — never real credentials.
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3

import pytest

from app import db
from app.email_intelligence.classifier import CLASSIFIER_PROMPT, classify_email
from app.email_intelligence.models import EmailItem
from app.email_intelligence.privacy import (
    prepare_sanitized_email_context,
    redact_email_pii,
)
from app.email_intelligence.sync_engine import (
    parse_gmail_message_body,
    parse_outlook_message_body,
    run_email_mission_tick,
    update_email_mission_from_chat,
)
from app.email_intelligence import ControlledTestMailbox
from app.privacy import scrub_persistent
from app.working_context import (
    WorkingContext,
    load_working_context,
    record_entity,
    save_working_context,
)

STREAMC_DIR = "/tmp/streamC"

CARD = "4111 2222 3333 4444"
CARD_CONT = "4111222233334444"
OTP = "849201"
AADHAAR = "1234 5678 9012"
PASSWORD = "hunter2secret"
PHONE = "98765 43210"


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _gmail_part(mime: str, text: str, charset: str = "utf-8") -> dict:
    return {
        "mimeType": mime,
        "headers": [{"name": "Content-Type", "value": f"{mime}; charset={charset}"}],
        "body": {"data": _b64(text)},
    }


@pytest.fixture
def streamc_db(tmp_path, monkeypatch):
    """Temp SQLite DB under /tmp/streamC/ (per-test file)."""
    os.makedirs(STREAMC_DIR, exist_ok=True)
    path = os.path.join(STREAMC_DIR, "streamc_test.db")
    if os.path.exists(path):
        os.remove(path)
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    return path


def _raw_db_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# 1. Gmail body parsing (payload.parts, recursive, base64url, charset)
# ---------------------------------------------------------------------------

def test_parse_gmail_multipart_prefers_plain_text():
    full = {
        "id": "m1",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [],
            "parts": [
                {
                    "mimeType": "multipart/alternative",
                    "parts": [
                        _gmail_part("text/html", "<p>HTML <b>interview</b> Friday</p>"),
                        _gmail_part(
                            "text/plain",
                            "Your interview is scheduled for Friday, December 5 at 2:00 PM.",
                        ),
                    ],
                },
                _gmail_part("text/plain", "Attachment note, ignore."),
            ],
        },
    }
    body, truncated = parse_gmail_message_body(full)
    assert truncated is False
    assert "Your interview is scheduled for Friday, December 5 at 2:00 PM." in body
    assert "<b>" not in body
    # Plain parts win over the HTML part.
    assert "HTML interview" not in body


def test_parse_gmail_html_only_falls_back_to_stripped_text():
    full = {
        "id": "m2",
        "payload": {
            "mimeType": "text/html",
            "body": {"data": _b64("<div>Deadline <b>Friday</b> 5 PM</div>")},
        },
    }
    body, truncated = parse_gmail_message_body(full)
    assert truncated is False
    assert body == "Deadline Friday 5 PM"


def test_parse_gmail_singlepart_body_data_and_truncation():
    long_text = "word " * 6000  # 30,000 chars
    full = {
        "id": "m3",
        "payload": {
            "mimeType": "text/plain",
            "body": {"data": _b64(long_text)},
        },
    }
    body, truncated = parse_gmail_message_body(full)
    assert truncated is True
    assert len(body) == 20000


def test_parse_gmail_no_body_returns_empty():
    body, truncated = parse_gmail_message_body({"id": "m4", "payload": {"headers": []}})
    assert body == ""
    assert truncated is False


# ---------------------------------------------------------------------------
# 2. Outlook body parsing (body.content, not bodyPreview)
# ---------------------------------------------------------------------------

def test_parse_outlook_html_content_not_preview():
    msg = {
        "id": "o1",
        "bodyPreview": "short preview…",
        "body": {
            "contentType": "html",
            "content": "<p>Your interview is scheduled for <b>Friday</b> at 2:00 PM.</p>",
        },
    }
    body, truncated = parse_outlook_message_body(msg)
    assert truncated is False
    assert body == "Your interview is scheduled for Friday at 2:00 PM."
    assert "short preview" not in body


def test_parse_outlook_text_content_and_truncation():
    msg = {"id": "o2", "body": {"contentType": "text", "content": "x" * 25000}}
    body, truncated = parse_outlook_message_body(msg)
    assert truncated is True
    assert len(body) == 20000


# ---------------------------------------------------------------------------
# 3. Body-only deadline classification (the core Stream C bug)
# ---------------------------------------------------------------------------

def test_body_only_interview_deadline_classified_important():
    # Subject + snippet carry NO signal: no interview/deadline keyword.
    email = EmailItem(
        id="body-only-1",
        sender="recruiting@example.com",
        subject="Hello from the team",
        snippet="Just saying hi, hope you are doing well.",
        body_text=(
            "Hi Akash, thanks for applying. "
            "Your interview is scheduled for Friday, December 5 at 2:00 PM. "
            "Please confirm by replying to this message."
        ),
    )
    result = classify_email(email)
    assert result.category == "important"
    assert result.subcategory == "recruitment"
    assert result.deadline is not None
    assert "December 5" in result.deadline
    assert "2:00 PM" in result.deadline


def test_sanitized_context_llm_view_never_carries_raw_body_secrets():
    email = EmailItem(
        id="body-secrets-1",
        sender="alerts@bank.example",
        subject="Transaction alert",
        snippet=f"Your card {CARD} was charged. OTP {OTP}.",
        body_text=(
            f"Card {CARD} charged. Your code is {OTP}. "
            f"Aadhaar {AADHAAR} linked. Password: {PASSWORD}. Call {PHONE}."
        ),
    )
    ctx = prepare_sanitized_email_context(email)
    # LLM view: short redacted excerpt only.
    assert len(ctx["snippet"]) <= 600
    for raw in (CARD, CARD_CONT, OTP, AADHAAR, PASSWORD, PHONE, "4111"):
        assert raw not in ctx["snippet"], raw
        assert raw not in ctx["local_body"], raw
        assert raw not in ctx["subject"], raw
    # Local view exists for on-device extraction, redacted, capped.
    assert len(ctx["local_body"]) <= 4000
    assert "[REDACTED_CARD]" in ctx["local_body"]
    assert "[REDACTED_OTP]" in ctx["local_body"]
    # What a prompt would actually contain: sender/subject/snippet only.
    prompt = (
        CLASSIFIER_PROMPT.replace("{sender}", ctx["sender"])
        .replace("{subject}", ctx["subject"])
        .replace("{snippet}", ctx["snippet"])
    )
    for raw in (CARD, OTP, AADHAAR, PASSWORD):
        assert raw not in prompt, raw


def test_sanitized_context_local_body_cap():
    email = EmailItem(
        id="long-body-1",
        sender="n@example.com",
        subject="Newsletter",
        snippet="weekly",
        body_text="lorem ipsum dolor sit amet " * 400,  # ~10k chars
    )
    ctx = prepare_sanitized_email_context(email)
    assert len(ctx["local_body"]) <= 4000
    assert ctx["body_truncated"] is True
    assert len(ctx["snippet"]) <= 600


def test_redact_email_pii_covers_bare_and_continuous_values():
    text = (
        f"card {CARD_CONT} otp {OTP} aadhaar {AADHAAR} "
        f"email alice@example.com phone {PHONE}"
    )
    scrubbed = redact_email_pii(text)
    for raw in (CARD_CONT, OTP, AADHAAR, "alice@example.com", PHONE):
        assert raw not in scrubbed, raw
    assert "[REDACTED_CARD]" in scrubbed
    assert "[REDACTED_OTP]" in scrubbed
    assert "[REDACTED_ID]" in scrubbed


# ---------------------------------------------------------------------------
# 4. Storage: redacted classification + working context, raw grep = 0
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_tick_stores_redacted_snippet_and_no_raw_pii_in_db(
    streamc_db, monkeypatch
):
    from app.email_intelligence import sync_engine

    mailbox = ControlledTestMailbox(account_email="tester.privagent@gmail.com")
    monkeypatch.setattr(sync_engine, "_demo_mailbox", mailbox)
    new_id = mailbox.add_incoming_message({
        "sender": "alerts@somebank.example",
        "subject": "Transaction alert",
        "snippet": f"Your card {CARD} was charged. OTP {OTP}.",
        "body_text": f"Card {CARD} charged. Code is {OTP}. Aadhaar {AADHAAR}.",
    })
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        db_path=streamc_db,
    )
    from app.hub import hub

    before_ids = set(hub.tasks)
    result = await run_email_mission_tick(mission["id"], db_path=streamc_db)
    assert result["status"] == "success"

    # Decrypted read must not carry the raw values.
    cls = db.get_email_classification_by_message_id(
        mission["id"], new_id, db_path=streamc_db
    )
    assert cls is not None
    for raw in (CARD, OTP, AADHAAR):
        assert raw not in (cls.get("snippet") or ""), raw
        assert raw not in (cls.get("subject") or ""), raw
        assert raw not in (cls.get("reasoning") or ""), raw

    # Raw DB bytes: grep for the raw values = 0 hits.
    raw = _raw_db_bytes(streamc_db)
    for value in (CARD.encode(), OTP.encode(), AADHAAR.encode()):
        assert value not in raw, value

    # The tick's own task record (in-memory hub) carries no account
    # email and no raw PII in its instruction/message. Only tasks
    # created by THIS tick are checked: the hub is process-wide and
    # other tests' ticks share it.
    new_tasks = [hub.tasks[tid] for tid in set(hub.tasks) - before_ids]
    assert new_tasks, "tick task record missing from hub"
    for task in new_tasks:
        assert task.instruction.startswith("Autonomous email scan"), task.instruction
        assert "tester.privagent@gmail.com" not in task.instruction
        assert "tester.privagent@gmail.com" not in (task.message or "")
        for value in (CARD, OTP, AADHAAR):
            assert value not in (task.message or ""), value


def test_working_context_save_scrubs_pii(streamc_db):
    ctx = WorkingContext(chat_id="chat-streamc-1")
    record_entity(ctx, "result", f"card {CARD} otp {OTP} call {PHONE}")
    save_working_context(ctx, db_path=streamc_db)
    with sqlite3.connect(streamc_db) as conn:
        row = conn.execute(
            "SELECT data FROM working_context WHERE chat_id = ?",
            ("chat-streamc-1",),
        ).fetchone()
    assert row is not None
    blob = row[0]
    for value in (CARD, OTP, PHONE, "4111"):
        assert value not in blob, value
    # The scrubbed blob still loads.
    loaded = load_working_context("chat-streamc-1", db_path=streamc_db)
    assert loaded.chat_id == "chat-streamc-1"
    assert loaded.entities, "entities lost by scrubbing"


def test_scrub_persistent_masks_bare_otp_aadhaar_and_keeps_urls():
    assert "849201" not in scrub_persistent("your code is 849201")
    assert "1234 5678 9012" not in scrub_persistent("aadhaar 1234 5678 9012")
    assert "4111222233334444" not in scrub_persistent("card 4111222233334444")
    kept = scrub_persistent("see https://example.com/orders/123456/details")
    assert "https://example.com/orders/123456/details" in kept


# ---------------------------------------------------------------------------
# 5. Chat-driven in-place mission updates (Muse reference)
# ---------------------------------------------------------------------------

def test_chat_update_frequency_in_place(streamc_db):
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=600,
        conversation_id="chat-streamc-1",
        db_path=streamc_db,
    )
    out = update_email_mission_from_chat(
        mission["id"], "change it to 5 mins", db_path=streamc_db
    )
    assert out["changed"], out["reply"]
    assert "5 minutes" in out["reply"]
    updated = db.get_email_mission(mission["id"], db_path=streamc_db)
    assert updated["id"] == mission["id"]  # SAME mission, not a new one
    assert updated["frequency_seconds"] == 300
    assert updated["status"] == "active"
    assert updated["account_email"] == "tester.privagent@gmail.com"


def test_chat_update_notify_only_then_stop_then_resume(streamc_db):
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        conversation_id="chat-streamc-1",
        # Start authorized + live-delete, so notify-only must REVOKE it.
        policy_authorized=True,
        dry_run=False,
        db_path=streamc_db,
    )
    out = update_email_mission_from_chat(
        mission["id"], "only notify, don't delete", db_path=streamc_db
    )
    assert out["changed"], out["reply"]
    updated = db.get_email_mission(mission["id"], db_path=streamc_db)
    assert bool(updated["dry_run"]) is True
    assert bool(updated["policy_authorized"]) is False
    assert updated["cleanup_policy"]["allow_promotions"] is False
    assert updated["cleanup_policy"]["allow_newsletters"] is False

    # "you can delete them" restores the allows but must NOT re-grant
    # authorization — only the authorize flow does that.
    out = update_email_mission_from_chat(
        mission["id"], "you can delete them", db_path=streamc_db
    )
    assert out["changed"], out["reply"]
    assert "authorize deletion" in out["reply"]
    updated = db.get_email_mission(mission["id"], db_path=streamc_db)
    assert bool(updated["dry_run"]) is False
    assert updated["cleanup_policy"]["allow_promotions"] is True
    assert bool(updated["policy_authorized"]) is False

    out = update_email_mission_from_chat(mission["id"], "stop it", db_path=streamc_db)
    assert db.get_email_mission(mission["id"], db_path=streamc_db)["status"] == "paused"
    # Same mission id throughout: history/topics are preserved.
    assert db.get_email_mission(mission["id"], db_path=streamc_db)["id"] == mission["id"]

    out = update_email_mission_from_chat(mission["id"], "resume", db_path=streamc_db)
    assert db.get_email_mission(mission["id"], db_path=streamc_db)["status"] == "active"


def test_chat_update_stop_deleting_does_not_pause(streamc_db):
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        db_path=streamc_db,
    )
    out = update_email_mission_from_chat(
        mission["id"], "stop deleting, only notify", db_path=streamc_db
    )
    updated = db.get_email_mission(mission["id"], db_path=streamc_db)
    assert updated["status"] == "active"
    assert bool(updated["dry_run"]) is True


def test_chat_update_also_check_frequency_is_not_account_switch(streamc_db):
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=600,
        db_path=streamc_db,
    )
    out = update_email_mission_from_chat(
        mission["id"], "also check every 5 minutes", db_path=streamc_db
    )
    assert out["changed"], out["reply"]
    assert db.get_email_mission(mission["id"], db_path=streamc_db)["frequency_seconds"] == 300


def test_chat_update_other_account_refused_in_place(streamc_db):
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=600,
        db_path=streamc_db,
    )
    out = update_email_mission_from_chat(
        mission["id"], "also check college mail", db_path=streamc_db
    )
    assert out["changed"] == []
    updated = db.get_email_mission(mission["id"], db_path=streamc_db)
    assert updated["frequency_seconds"] == 600
    assert updated["account_email"] == "tester.privagent@gmail.com"


def test_chat_update_nothing_to_change(streamc_db):
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        db_path=streamc_db,
    )
    out = update_email_mission_from_chat(
        mission["id"], "thanks, looks good", db_path=streamc_db
    )
    assert out["changed"] == []
    assert db.get_email_mission(mission["id"], db_path=streamc_db)["frequency_seconds"] == 300


def test_chat_update_already_at_frequency_says_so(streamc_db):
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=300,
        db_path=streamc_db,
    )
    out = update_email_mission_from_chat(
        mission["id"], "change it to 5 mins", db_path=streamc_db
    )
    assert out["changed"] == []
    assert "already every 5 minutes" in out["reply"]


# ---------------------------------------------------------------------------
# 5. Live-loop routing regressions (W3, 2026-12-03): the user's exact
# chat phrasings must reach the deterministic email handlers, not the
# model sink. "scan for internship mails every 10 mins" used to match
# NO trigger (SETUP_TRIGGER lacked bare "mails" — "mail" cannot match
# "mails" before the \b — and no "for <topic>" slot), so the LLM
# hallucinated "I'll set that up..." and the task completed with no
# mission created. "change it to 5 mins" has no "every", so the
# interval handler's setup-only parser returned None for it.
# ---------------------------------------------------------------------------

def test_setup_trigger_mails_and_topic_phrasings():
    from app.email_intelligence.mission_setup import is_email_mission_setup_instruction

    for text in (
        "scan for internship mails every 10 mins",
        "scan my mails every 10 mins",
        "check my mails every 10 mins",
        "scan internship mails every 10 mins",
        "check my mails every hour",
        "scan my inbox for internship mails every 10 mins",
    ):
        assert is_email_mission_setup_instruction(text) is True, text
    for text in (
        "check the price every 5 minutes",
        "monitor this product every 5 minutes",
        "scan for jobs every 10 minutes",
        "check my gmail for the interview invite",
        "check my gmail every second Tuesday",
        "check my email now",
    ):
        assert is_email_mission_setup_instruction(text) is False, text


def test_setup_trigger_matches_router_pattern():
    """The router's EMAIL_SCAN_MISSION_PATTERN must agree with the
    setup trigger, or the turn is classified as a browser task
    before the email branch ever sees it."""
    from app.email_intelligence.mission_setup import is_email_mission_setup_instruction
    from app.intent_router import TaskIntent, classify_intent

    for text in (
        "scan for internship mails every 10 mins",
        "scan my mails every 10 mins",
        "check my mails every 10 mins",
    ):
        assert classify_intent(text).intent is TaskIntent.NON_BROWSER, text
        assert is_email_mission_setup_instruction(text) is True, text


def test_interval_change_instruction_accepts_to_form():
    from app.email_intelligence.mission_setup import is_email_interval_change_instruction

    assert is_email_interval_change_instruction("change it to 5 mins") is True
    assert is_email_interval_change_instruction("check every 5 minutes") is True
    assert is_email_interval_change_instruction("check the price every 5 minutes") is False


@pytest.mark.asyncio
async def test_interval_change_accepts_change_it_to_5_mins(streamc_db):
    """'change it to 5 mins' must update the stored interval to 300s
    via the live-loop interval handler, not only via the sync-engine
    helper the loop never called."""
    from app.email_intelligence.mission_setup import handle_email_interval_change

    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=600,
        conversation_id="chat-streamc-1",
        db_path=streamc_db,
    )
    reply = await handle_email_interval_change(
        "change it to 5 mins", chat_id="chat-streamc-1", db_path=streamc_db
    )
    assert "300" in reply, reply
    updated = db.get_email_mission(mission["id"], db_path=streamc_db)
    assert updated["frequency_seconds"] == 300
    assert updated["id"] == mission["id"]  # same mission, not a new one


def test_chat_update_predicate_routes_live_phrasings():
    from app.email_intelligence.sync_engine import is_email_mission_chat_update

    for text in (
        "change it to 5 mins",
        "check every 5 minutes",
        "only notify, don't delete",
        "stop it",
        "resume",
        "pause it",
    ):
        assert is_email_mission_chat_update(text) is True, text
    for text in (
        "cancel my order",
        "stop the download",
        "also check college mail",
        "stop deleting them",
        "thanks, looks good",
        "scan for internship mails every 10 mins",  # setup, not update
    ):
        assert is_email_mission_chat_update(text) is False, text


@pytest.mark.asyncio
async def test_setup_without_account_points_at_connectors_not_tokens(streamc_db, monkeypatch):
    """With no mail account connected, the setup reply must point at
    Connectors (disconnect/reconnect once) and must NEVER tell the
    user to paste an access/refresh token in chat."""
    from app.email_intelligence.mission_setup import handle_email_intelligence_instruction

    monkeypatch.delenv("GOOGLE_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_REFRESH_TOKEN", raising=False)
    reply = await handle_email_intelligence_instruction(
        "scan for internship mails every 10 mins",
        chat_id="chat-streamc-1",
        db_path=streamc_db,
    )
    assert "Mail Account Not Connected" in reply
    assert "Connectors" in reply
    # Must not INSTRUCT pasting a token (the old step 2 did). The
    # "Never paste ..." guard line is required, not a violation.
    assert "paste a valid" not in reply.lower()
    assert "enter your oauth credentials" not in reply.lower()
    assert "never paste" in reply.lower()
    assert "disconnect" in reply.lower()
    assert db.list_email_missions(db_path=streamc_db) == []


def test_verifier_accepts_email_mission_setup_without_watch_id(streamc_db):
    """A successful email setup must verify as completed, not as
    'Monitoring incomplete: no watch was created' above its own
    success summary (live 2026-12-03). Email missions have no watch
    id and live in email_monitoring_missions, not monitoring_missions."""
    from app.completion_verifier import _verify_monitor_completion

    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        frequency_seconds=600,
        conversation_id="chat-streamc-1",
        db_path=streamc_db,
    )
    msg = (
        "### 📬 Autonomous Email Intelligence Mission Configured\n\n"
        "• **Connected Account:** `tester.privagent@gmail.com` (GMAIL)\n"
        "• **Monitoring Frequency:** Every 10 minutes (600 seconds)\n"
        "• **Monitoring Status:** **ACTIVE (Ticking in background)**"
    )
    out = _verify_monitor_completion(
        "scan for internship mails every 10 mins",
        msg,
        db_path=streamc_db,
        chat_id="chat-streamc-1",
    )
    assert out.state == "completed", out
    assert out.message == msg  # no failure prefix prepended
    assert "Monitoring incomplete" not in out.message


def test_verifier_rejects_email_setup_with_no_mission_row(streamc_db):
    """The carve-out must verify by re-read: a setup summary with no
    active mission row is still a failure, not a free pass."""
    from app.completion_verifier import _verify_monitor_completion

    msg = (
        "### 📬 Autonomous Email Intelligence Mission Configured\n\n"
        "• **Monitoring Frequency:** Every 10 minutes (600 seconds)"
    )
    out = _verify_monitor_completion(
        "scan for internship mails every 10 mins",
        msg,
        db_path=streamc_db,
        chat_id="chat-streamc-1",
    )
    assert out.state == "failed", out
    assert "no active email mission" in out.reason.lower()


# ---------------------------------------------------------------------------
# 6. Research-dispatch hijack (W3, live 2026-12-03): "change it to 5
# mins" in a chat whose last assistant message is the long email
# setup summary was classified EXPORT_EXISTING_PACKAGE (pdf) and died
# with "Failed to generate artifact in PDF format" while the email
# task never changed. The same applies to bare "resume"
# (RESUME_EXISTING_MISSION). Email turns must skip the research
# dispatch and reach the non-browser email chain.
# ---------------------------------------------------------------------------

def test_change_it_to_5_mins_is_classified_export_without_guard_context():
    """Precondition pin: the research classifier DOES claim this turn
    as a PDF export when the chat history holds the email summary —
    so without the agentLoop guard the turn never reaches the email
    chain. (The guard itself is verified by the run_task test below.)"""
    from app.intent_router import ResearchOperationType, classify_intent

    summary = (
        "### 📬 Autonomous Email Intelligence Mission Configured\n\n"
        "• **Connected Account:** `demo.privagent@gmail.com` (GMAIL)\n"
        "• **Monitoring Frequency:** Every 10 minutes (600 seconds)\n"
        "• **Monitoring Status:** **ACTIVE (Ticking in background)**"
    )
    ctx = {"conversation_history": [
        {"role": "user", "content": "Monitor my email using demo sandbox, scan for internship mails every 10 mins"},
        {"role": "assistant", "content": summary},
    ]}
    cl = classify_intent("change it to 5 mins", context=ctx)
    assert cl.operation_type == ResearchOperationType.EXPORT_EXISTING_PACKAGE
    assert cl.requested_format == "pdf"
    assert classify_intent("resume", context=ctx).operation_type == ResearchOperationType.RESUME_EXISTING_MISSION


@pytest.mark.asyncio
async def test_run_task_change_it_to_5_mins_updates_email_mission(tmp_path, monkeypatch):
    """End to end through run_task: with an active email mission in
    this chat, 'change it to 5 mins' must update THAT mission to 300s
    in place — never 'Failed to generate artifact in PDF format'."""
    from app.agentLoop import real_hub, run_task
    from app.hub import TaskRecord

    temp_db = str(tmp_path / "w3_guard.db")
    db.init_db(db_path=temp_db)
    chat = db.create_chat(title="W3 email retest", db_path=temp_db)
    chat_id = chat["id"]
    mission = db.create_email_mission(
        account_email="demo.privagent@gmail.com",
        frequency_seconds=600,
        conversation_id=chat_id,
        db_path=temp_db,
    )
    # Seed the chat history with the setup summary, as the live chat
    # had it — this is what made the classifier claim EXPORT.
    summary = (
        "### 📬 Autonomous Email Intelligence Mission Configured\n\n"
        "• **Connected Account:** `demo.privagent@gmail.com` (GMAIL)\n"
        "• **Monitoring Frequency:** Every 10 minutes (600 seconds)\n"
        "• **Monitoring Status:** **ACTIVE (Ticking in background)**"
    )
    db.save_message = getattr(db, "save_message", None)
    # Persist via the chat-message path the loop reads back.
    import app.db as _db

    with _db.get_connection(temp_db) as conn:
        conn.execute(
            "INSERT INTO messages (id, chat_id, role, content, task_id, created_at) "
            "VALUES (?, ?, 'user', ?, ?, ?)",
            ("m1", chat_id, "Monitor my email using demo sandbox, scan for internship mails every 10 mins", "t-setup", 1.0),
        )
        conn.execute(
            "INSERT INTO messages (id, chat_id, role, content, task_id, created_at) "
            "VALUES (?, ?, 'agent', ?, ?, ?)",
            ("m2", chat_id, summary, "t-setup", 2.0),
        )
        conn.commit()

    task_id = "task_w3_guard_1"
    record = TaskRecord(task_id=task_id, instruction="change it to 5 mins", state="created", chat_id=chat_id)
    real_hub.tasks[task_id] = record
    old_init_db = db.init_db
    original_get_conn = db.get_connection
    try:
        db.init_db = lambda *args, **kwargs: None
        db.get_connection = lambda p=None: original_get_conn(temp_db)
        await run_task(task_id)
    finally:
        db.get_connection = original_get_conn
        db.init_db = old_init_db
        real_hub.tasks.pop(task_id, None)

    assert "Failed to generate artifact" not in (record.message or ""), record.message
    updated = db.get_email_mission(mission["id"], db_path=temp_db)
    assert updated["frequency_seconds"] == 300, updated
    assert updated["id"] == mission["id"]
    assert record.state == "completed", record.message


# ---------------------------------------------------------------------------
# 7. Mirror-row divergence (W3, live 2026-12-03): "resume" after
# "stop it" was answered by the product-watch handler, which resumed
# only the monitoring_missions mirror row while the email mission
# stayed paused — a false confirmation, and no email tick could ever
# fire. Two fixes: (a) the chat-update branch accepts a PAUSED
# mission too (resume needs it); (b) watch actions on an
# email_intelligence mirror row go through the email mission, which
# syncs both rows.
# ---------------------------------------------------------------------------

def test_watch_action_on_email_mirror_syncs_both_rows(streamc_db):
    """Pause/resume/cancel via the watch handler on an email mirror
    must move the EMAIL mission row too — never the mirror alone."""
    from app.continuous_monitoring_companion import _apply_watch_action

    mission = db.create_email_mission(
        account_email="demo.privagent@gmail.com",
        frequency_seconds=300,
        conversation_id="chat-streamc-1",
        db_path=streamc_db,
    )
    mid = mission["id"]
    with db.get_connection(streamc_db) as conn:
        mirror = dict(conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mid,)
        ).fetchone())
    assert mirror["condition_type"] == "email_intelligence"

    out = _apply_watch_action("pause", mirror, streamc_db)
    assert "Paused the email monitoring task" in out, out
    assert db.get_email_mission(mid, db_path=streamc_db)["status"] == "paused"
    with db.get_connection(streamc_db) as conn:
        assert dict(conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mid,)
        ).fetchone())["status"] == "paused"

    out = _apply_watch_action("resume", mirror, streamc_db)
    assert "Resumed the email monitoring task" in out, out
    assert db.get_email_mission(mid, db_path=streamc_db)["status"] == "active"
    with db.get_connection(streamc_db) as conn:
        assert dict(conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mid,)
        ).fetchone())["status"] == "active"

    out = _apply_watch_action("cancel", mirror, streamc_db)
    assert "Stopped the email monitoring task" in out, out
    # Cancel only pauses the email task (email "stop" semantics);
    # the mission is NOT deleted behind a pronoun.
    assert db.get_email_mission(mid, db_path=streamc_db)["status"] == "paused"
    with db.get_connection(streamc_db) as conn:
        assert dict(conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mid,)
        ).fetchone())["status"] == "paused"


@pytest.mark.asyncio
async def test_run_task_stop_then_resume_email_mission(tmp_path):
    """End to end through run_task: 'stop it' pauses the SAME mission,
    then bare 'resume' — with NO active mission left — must resume
    THAT mission (not just its mirror row)."""
    from app.agentLoop import real_hub, run_task
    from app.hub import TaskRecord

    temp_db = str(tmp_path / "w3_resume.db")
    db.init_db(db_path=temp_db)
    chat = db.create_chat(title="W3 email resume", db_path=temp_db)
    chat_id = chat["id"]
    mission = db.create_email_mission(
        account_email="demo.privagent@gmail.com",
        frequency_seconds=300,
        conversation_id=chat_id,
        db_path=temp_db,
    )
    mid = mission["id"]

    async def _turn(text: str, task_id: str):
        record = TaskRecord(task_id=task_id, instruction=text, state="created", chat_id=chat_id)
        real_hub.tasks[task_id] = record
        old_init_db = db.init_db
        original_get_conn = db.get_connection
        try:
            db.init_db = lambda *args, **kwargs: None
            db.get_connection = lambda p=None: original_get_conn(temp_db)
            await run_task(task_id)
        finally:
            db.get_connection = original_get_conn
            db.init_db = old_init_db
            real_hub.tasks.pop(task_id, None)
        return record

    rec = await _turn("stop it", "task_w3_resume_1")
    assert rec.state == "completed", rec.message
    assert "paused" in (rec.message or "").lower(), rec.message
    assert db.get_email_mission(mid, db_path=temp_db)["status"] == "paused"

    rec = await _turn("resume", "task_w3_resume_2")
    assert rec.state == "completed", rec.message
    assert "resum" in (rec.message or "").lower() or "status → active" in (rec.message or ""), rec.message
    updated = db.get_email_mission(mid, db_path=temp_db)
    assert updated["status"] == "active", updated
    assert updated["frequency_seconds"] == 300
    with db.get_connection(temp_db) as conn:
        mirror = dict(conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mid,)
        ).fetchone())
    assert mirror["status"] == "active", mirror
