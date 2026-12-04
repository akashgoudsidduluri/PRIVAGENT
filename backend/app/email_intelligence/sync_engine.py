"""Synchronization and Execution Engine for Continuous Email Monitoring."""
from __future__ import annotations

import base64
import html as html_lib
import logging
import re
import time
from typing import Any, Optional

from app import db
from app.hub import hub
from .classifier import classify_email
from .cleanup_executor import evaluate_and_execute_cleanup
from .models import EmailItem, NotificationPolicy
from .neglect_detector import evaluate_email_neglect
from .controlled_mailbox import ControlledTestMailbox
from .privacy import redact_email_pii

logger = logging.getLogger(__name__)

# Local cap for a parsed body kept in memory for one tick (chars).
# The raw body is NEVER persisted: no raw-body column exists, and
# classification/storage only ever see the redacted form. Truncation
# is recorded on EmailItem.body_truncated.
MAX_BODY_CHARS = 20000

_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(raw: str) -> str:
    """Strip HTML tags + entities to plain text (local, on-device)."""
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = html_lib.unescape(text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _decode_part_data(data: str, charset: str = "utf-8") -> str:
    """Base64url-decode one Gmail part body; charset-aware, never raises."""
    if not data:
        return ""
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except Exception:
        return ""
    for enc in (charset or "utf-8", "utf-8", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def parse_gmail_message_body(full: dict[str, Any]) -> tuple[str, bool]:
    """Parse a Gmail ``messages.get(format=full)`` payload ON-DEVICE.

    Walks ``payload.parts`` recursively: text/plain parts first,
    else text/html stripped to text. Falls back to a top-level
    ``payload.body.data`` (single-part messages). Returns
    ``(body_text, truncated)`` with ``body_text`` capped at
    ``MAX_BODY_CHARS``. Returns ``("", False)`` when no body part exists
    (caller then falls back to the snippet).
    """
    payload = full.get("payload") or {}
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _walk(part: dict[str, Any]) -> None:
        mime = str(part.get("mimeType", "")).lower()
        body = part.get("body") or {}
        data = body.get("data") or ""
        headers = {h.get("name", "").lower(): h.get("value", "") for h in part.get("headers", [])}
        charset = "utf-8"
        ctype = headers.get("content-type", "")
        m = re.search(r"charset=([^\s;]+)", ctype, re.IGNORECASE)
        if m:
            charset = m.group(1).strip("\"'")
        if mime == "text/plain" and data:
            plain_parts.append(_decode_part_data(data, charset))
        elif mime == "text/html" and data:
            html_parts.append(_html_to_text(_decode_part_data(data, charset)))
        for sub in part.get("parts") or []:
            _walk(sub)

    _walk(payload)
    if not plain_parts and not html_parts:
        top = (payload.get("body") or {}).get("data") or ""
        if top:
            mime = str(payload.get("mimeType", "")).lower()
            decoded = _decode_part_data(top)
            text = _html_to_text(decoded) if mime == "text/html" else decoded
            if text.strip():
                plain_parts.append(text)
    text = "\n".join(p for p in plain_parts if p.strip()) or "\n".join(
        p for p in html_parts if p.strip()
    )
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > MAX_BODY_CHARS:
        return text[:MAX_BODY_CHARS], True
    return text, False


def parse_outlook_message_body(msg: dict[str, Any]) -> tuple[str, bool]:
    """Parse a Microsoft Graph message ON-DEVICE.

    ``body.content`` (text or HTML) is the full body; ``bodyPreview``
    is only a truncated preview and must never stand in for it.
    Returns ``(body_text, truncated)`` capped at ``MAX_BODY_CHARS``.
    """
    body = msg.get("body") or {}
    content = body.get("content") or ""
    if not content:
        return "", False
    if str(body.get("contentType", "")).lower() == "html":
        content = _html_to_text(content)
    content = content.strip()
    if len(content) > MAX_BODY_CHARS:
        return content[:MAX_BODY_CHARS], True
    return content, False


# --- Chat-driven in-place mission updates (Muse reference) -----------
# The email task is a normal agent chat task, not a separate pipeline:
# "change it to 5 mins" / "only notify, don't delete" / "stop it" must
# update the SAME scheduled task in place — no re-setup, no dashboard,
# no new mission. The router (agentLoop) already dispatches interval
# changes and pause/stop controls to mission_setup handlers; this
# helper is the sync-engine-side updater those handlers (and the chat)
# can call for frequency + notify-only policy + pause/stop/resume in
# ONE update, with the stored values read back and verified before the
# reply is composed — so the chat can never claim a change that did
# not persist. It deliberately does NOT switch accounts: "also check
# college mail" is a second account/provider and needs a second
# scheduled task (see the Muse-reference gaps note in the report).

_NOTIFY_ONLY_RE = re.compile(
    r"\b(?:only notify|notify only|just notify|alerts? only|"
    r"don'?t delete|do not delete|never delete|no delet\w*|"
    r"don'?t trash|do not trash)\b",
    re.IGNORECASE,
)
_ALLOW_DELETE_RE = re.compile(
    r"\b(?:you can delete|ok(?:ay)? to delete|go ahead and delete|"
    r"delete (?:them|unnecessary|promos?|unwanted))\b",
    re.IGNORECASE,
)
_PAUSE_RE = re.compile(
    # "stop it" / "pause email monitoring" — but NOT "stop deleting" /
    # "stop sending": a verb followed by another action word is about
    # that action, not about pausing this task.
    r"\b(?:pause|stop|halt|cancel)\b(?!\s+(?:delet|trash|send|shar|forward|notif))",
    re.IGNORECASE,
)
_RESUME_RE = re.compile(r"\b(?:resume|restart|start (?:it|again)|unpause)\b", re.IGNORECASE)
_OTHER_ACCOUNT_RE = re.compile(
    # A different mailbox ("college mail", Outlook, a second account).
    # Bare "also check" is NOT here: "also check every 5 minutes" is
    # a frequency change, not an account switch.
    r"\b(?:college mail|outlook|microsoft|365|second (?:account|mail)|"
    r"other (?:account|mail|inbox))\b",
    re.IGNORECASE,
)


# Pronoun/bare/object-light pause-resume ONLY, for the live-loop
# chat-update branch: "stop it", "pause", "resume", "resume email".
# A verb with a different object ("cancel my order", "stop the
# download", "stop deleting them") must NOT pause the email mission —
# that object belongs to another task. "stop deleting" is excluded by
# the same negative lookahead as _PAUSE_RE.
_UPDATE_PAUSE_RESUME_RE = re.compile(
    r"\b(?:pause|stop|halt|cancel)\b(?!\s+(?:delet|trash|send|shar|forward|notif))[^.]{0,25}?\b(?:it|that|this|them|email|mail|inbox|monitoring|task)\b"
    r"|^\s*(?:pause|stop|halt|cancel|resume|restart|unpause)\s*[.!?]*$"
    r"|\b(?:resume|restart|unpause)\b[^.]{0,25}?\b(?:it|that|this|them|email|mail|inbox|monitoring|task)\b",
    re.IGNORECASE,
)


def is_email_mission_chat_update(text: str) -> bool:
    """True when the text is an in-place update to an EXISTING email
    mission (frequency, notify-only/allow-delete policy, pause/stop/
    resume) — the chat forms the live loop routes to
    update_email_mission_from_chat instead of the model sink. The
    caller must check an active mission exists in THIS chat first:
    these phrasings ("stop it", "resume") are only email updates
    when there is an email task to update. A different-account ask
    ("also check college mail") is never an in-place update."""
    t = text or ""
    if not t.strip():
        return False
    if _OTHER_ACCOUNT_RE.search(t):
        return False
    # A fresh setup instruction re-binds the mission; it is not an
    # in-place update (the setup branch runs first in the loop).
    # Lazy import: mission_setup imports this module at top level.
    try:
        from .mission_setup import is_email_mission_setup_instruction

        if is_email_mission_setup_instruction(t):
            return False
    except Exception:
        pass
    if _parse_chat_frequency(t) is not None:
        return True
    if _NOTIFY_ONLY_RE.search(t) or _ALLOW_DELETE_RE.search(t):
        return True
    if _UPDATE_PAUSE_RESUME_RE.search(t):
        return True
    return False


# "change it to 5 mins" has no "every", so the setup parser
# (which requires "every N <unit>") returns None for it. Chat
# updates must understand the "to N <unit>" form too.
_TO_FREQUENCY_RE = re.compile(
    r"\bto\s+(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\b",
    re.IGNORECASE,
)


def _parse_chat_frequency(text: str) -> int | None:
    """Frequency seconds from chat phrasing: "every 5 mins" (setup
    parser) or "change it to 5 mins". Same clamp: min 60s, max 24h."""
    from .mission_setup import parse_frequency_seconds

    secs = parse_frequency_seconds(text)
    if secs is not None:
        return secs
    m = _TO_FREQUENCY_RE.search(text or "")
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("day"):
        secs = n * 86400
    elif unit.startswith("hour") or unit.startswith("hr"):
        secs = n * 3600
    elif unit.startswith("min"):
        secs = n * 60
    else:
        secs = n
    return max(60, min(secs, 86400))


def update_email_mission_from_chat(
    mission_id: str,
    instruction: str,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Apply a plain-chat update to an existing email mission in place.

    Handles, in one call: frequency ("change it to 5 mins"),
    notify-only policy ("only notify, don't delete"), allow-delete
    ("you can delete them"), and pause/stop/resume. Returns
    ``{"changed": [...], "reply": str, "mission": dict | None}``; the
    reply quotes values read back from the DB. An instruction naming
    a different account ("also check college mail") is refused
    in-place — that needs a second scheduled task, not a mutation of
    this mission's history.
    """
    import json as _json

    mission = db.get_email_mission(mission_id, db_path=db_path)
    if not mission:
        return {"changed": [], "mission": None,
                "reply": "There's no email monitoring task with that id to change."}
    text = instruction or ""
    if _OTHER_ACCOUNT_RE.search(text):
        return {"changed": [], "mission": mission,
                "reply": "That's a different mailbox, so it needs its own scheduled task — "
                         "I won't retarget this one (its history belongs to the current account). "
                         "Say 'scan my college mail every 10 minutes' to set the second one up."}

    updates: dict[str, Any] = {}
    changed: list[str] = []
    already: list[str] = []

    # Frequency — setup parser first, then the "to N <unit>" chat form.
    secs = _parse_chat_frequency(text)
    if secs is not None:
        if secs != mission.get("frequency_seconds"):
            updates["frequency_seconds"] = secs
            updates["next_run_at"] = time.time()
            changed.append(f"frequency → every {secs // 60} minutes" if secs % 60 == 0
                           else f"frequency → every {secs} seconds")
        else:
            already.append(f"already every {secs // 60} minutes" if secs % 60 == 0
                           else f"already every {secs} seconds")

    # Notify-only policy: dry_run + all cleanup allows off + revoke
    # deletion authorization, so the cleanup executor can only flag,
    # never trash. This matches the canonical dry-run switch in
    # mission_setup (policy_authorized=0, dry_run=1): going notify-only
    # revokes deletion, and only the authorize flow can grant it back.
    if _NOTIFY_ONLY_RE.search(text):
        clean_pol = dict(mission.get("cleanup_policy") or {})
        clean_pol.update({"allow_promotions": False, "allow_newsletters": False,
                          "allow_notifications": False})
        updates["dry_run"] = True
        updates["policy_authorized"] = 0
        updates["cleanup_policy_json"] = _json.dumps(clean_pol)
        changed.append("policy → notify-only (nothing will be deleted)")
    elif _ALLOW_DELETE_RE.search(text):
        # Restores the cleanup allows and turns dry-run off — but does
        # NOT grant authorization. policy_authorized is flipped only by
        # the authorize flow (mission_setup._is_authorize_short_instruction:
        # say 'authorize deletion'), so this reply must never claim
        # deletion is live until that flag is set.
        clean_pol = dict(mission.get("cleanup_policy") or {})
        clean_pol.update({"allow_promotions": True, "allow_newsletters": True,
                          "allow_notifications": True})
        updates["dry_run"] = False
        updates["cleanup_policy_json"] = _json.dumps(clean_pol)
        if mission.get("policy_authorized"):
            changed.append("policy → deletion allowed for unneeded mail")
        else:
            changed.append("policy → cleanup allows restored (deletion still "
                           "needs authorization — say 'authorize deletion')")

    # Pause / stop / resume. "stop it" pauses (keeps history + topics);
    # nothing here deletes the mission.
    if _PAUSE_RE.search(text) and not _RESUME_RE.search(text):
        if mission.get("status") != "paused":
            updates["status"] = "paused"
            changed.append("status → paused")
        else:
            already.append("already paused")
    elif _RESUME_RE.search(text):
        if mission.get("status") != "active":
            updates["status"] = "active"
            updates["next_run_at"] = time.time()
            changed.append("status → active")
        else:
            already.append("already active")

    if not updates:
        if already:
            return {"changed": [], "mission": mission,
                    "reply": f"Nothing to change — it's {'; '.join(already)}."}
        return {"changed": [], "mission": mission,
                "reply": "I didn't find anything to change in that — try 'check every 5 minutes', "
                         "'only notify, don't delete', or 'stop it'."}

    db.update_email_mission(mission_id, updates, db_path=db_path)
    updated = db.get_email_mission(mission_id, db_path=db_path) or {}
    # Read-back verification: every claimed change must be stored.
    verified: list[str] = []
    if "frequency_seconds" in updates and updated.get("frequency_seconds") == updates["frequency_seconds"]:
        verified.append("frequency")
    if "dry_run" in updates and bool(updated.get("dry_run")) == bool(updates["dry_run"]):
        verified.append("policy")
    if "policy_authorized" in updates and bool(updated.get("policy_authorized")) == bool(updates["policy_authorized"]):
        verified.append("authorization")
    if "cleanup_policy_json" in updates:
        import json as _verify_json

        try:
            _want = _verify_json.loads(updates["cleanup_policy_json"])
            _got = updated.get("cleanup_policy") or {}
            if all(_got.get(k) == v for k, v in _want.items()):
                verified.append("cleanup_policy")
        except Exception:
            pass
    if "status" in updates and updated.get("status") == updates["status"]:
        verified.append("status")
    _expected = {k for k in ("frequency_seconds", "dry_run", "policy_authorized", "cleanup_policy_json", "status") if k in updates}
    if len(verified) != len(_expected):
        return {"changed": [], "mission": updated,
                "reply": "I tried to update the task, but the stored values didn't change — "
                         "the update did not persist. Nothing was changed."}
    human = "; ".join(c for c in changed)
    return {"changed": changed, "mission": updated,
            "reply": f"Done — same task, updated in place: {human}. "
                     f"It stays in this chat and keeps its history."}

# Global test mailbox instance for sandbox demo/testing (None in production; set by tests or on demand)
_demo_mailbox: Optional[ControlledTestMailbox] = None


def get_demo_mailbox() -> ControlledTestMailbox:
    global _demo_mailbox
    if _demo_mailbox is None:
        _demo_mailbox = ControlledTestMailbox()
    return _demo_mailbox


def _get_connector_for_mission(mission: dict[str, Any]):
    """Return a live OAuth connector if configured, or a controlled test mailbox connector if demo.

    Raises RuntimeError for a real account whose OAuth is not
    configured: silently falling back to the demo mailbox would make
    the tick "succeed" against fake mail and report success.
    """
    from app.connectors.oauth import oauth_manager
    provider_name = mission.get("provider", "gmail").lower()
    connector_key = "gmail" if provider_name == "gmail" else "outlook"
    account_email = str(mission.get("account_email", "")).lower()

    # Exact demo addresses only. A substring test ("tester" in the
    # address) misroutes real accounts such as contester@gmail.com
    # to the demo mailbox.
    is_test_account = (
        account_email in ("tester.privagent@gmail.com", "demo.privagent@gmail.com", "api.tester@gmail.com")
        or provider_name in ("demo", "sandbox")
    )
    if is_test_account:
        box = _demo_mailbox or get_demo_mailbox()
        client = box.make_mock_client()
        if provider_name == "gmail":
            from app.connectors import GmailConnector
            return GmailConnector("sandbox-demo-token", client=client), "sandbox"
        from app.connectors import OutlookConnector
        return OutlookConnector("sandbox-demo-token", client=client), "sandbox"

    conn = oauth_manager.connector(connector_key)
    if getattr(conn, "configured", False):
        return conn, "live"
    raise RuntimeError(
        f"Email account {account_email or 'unknown'} is not connected: "
        f"{connector_key} OAuth is not configured. Connect the account before running the email sweep."
    )


def _post_delete_receipt(mission: dict, task_record, db_path=None) -> None:
    """Post the user's deletion receipt ('.' or 'deleted') to the
    mission's chat when a mail is moved to Trash. Only posts when the
    user asked for it (notification_policy.delete_receipt_text, set by
    the 'send . when you delete' chat instruction). A receipt failure
    must never break the tick."""
    try:
        pol = mission.get("notification_policy") or {}
        receipt = pol.get("delete_receipt_text")
        conv_id = mission.get("conversation_id")
        if not receipt or not conv_id:
            return
        db.add_message(conv_id, "agent", receipt, evidence="email_delete_receipt", task_id=task_record.task_id, db_path=db_path)
        db.touch_chat(conv_id, db_path=db_path)
    except Exception:
        return


async def run_email_mission_tick(mission_id: str, db_path: Optional[str] = None) -> dict[str, Any]:
    """Execute one synchronization, classification, cleanup, and neglect-detection tick."""
    db.init_db(db_path)
    mission = db.get_email_mission(mission_id, db_path=db_path)
    if not mission or mission.get("status") != "active":
        return {"status": "skipped", "reason": "mission not found or not active"}

    account_email = mission.get("account_email", "user@example.com")
    # Stream C: the hub instruction is persisted verbatim in
    # task_records.instruction (plaintext in db.save_task_record), so
    # it must never carry the raw account address. Provider only —
    # the account lives in the mission record, not in the task row.
    provider_label = str(mission.get("provider", "gmail")).lower()
    task_record = hub.new_task(
        f"Autonomous email scan [{provider_label}]",
        chat_id=mission.get("conversation_id"),
    )
    task_record.state = "running"
    task_record.message = "Connecting to email..."
    await hub.broadcast_progress(task_record)

    try:
        connector, mode = _get_connector_for_mission(mission)
    except RuntimeError as exc:
        # A real account with no live OAuth: fail honestly instead of
        # "succeeding" against the demo mailbox. The mission stays
        # active and retries next tick, once the account is connected.
        task_record.state = "failed"
        task_record.message = str(exc)
        await hub.broadcast_progress(task_record)
        logger.warning("Email tick for mission %s failed: %s", mission_id, exc)
        db.log_email_audit(mission_id, "sync_failed", {"error": str(exc)}, db_path=db_path)
        return {"status": "error", "reason": str(exc)}
    logger.info("Email tick for mission %s in mode: %s", mission_id, mode)

    # 1. Mailbox Sync
    task_record.message = "Synchronizing mailbox..."
    await hub.broadcast_progress(task_record)

    email_items: list[EmailItem] = []
    new_cursor = mission.get("sync_cursor") or ""

    if mode == "sandbox":
        box = _demo_mailbox or get_demo_mailbox()
        email_items = box.to_email_items()
        new_cursor = str(box.history_id)
    else:
        # Live connector incremental sync
        try:
            if mission.get("provider") == "gmail":
                resp = connector.list_messages(limit=50)
                msgs = resp.get("messages", [])

                # Reconcile Trash state: check which messages are currently in Trash
                try:
                    trash_resp = connector.list_messages(query="in:trash", limit=100)
                    live_trash_ids = {m["id"] for m in trash_resp.get("messages", [])}
                    with db.get_connection(db_path) as conn:
                        trashed_rows = conn.execute(
                            "SELECT message_id FROM email_classifications WHERE mission_id = ? AND action_taken = 'moved_to_trash'",
                            (mission_id,),
                        ).fetchall()
                        for tr in trashed_rows:
                            mid_val = tr["message_id"]
                            if mid_val not in live_trash_ids:
                                conn.execute(
                                    "UPDATE email_classifications SET action_taken = 'cleared_from_trash' WHERE mission_id = ? AND message_id = ?",
                                    (mission_id, mid_val),
                                )
                        conn.commit()
                except Exception as trash_err:
                    logger.debug("Trash reconciliation skipped: %s", trash_err)

                # Only download full message bodies for NEW, unclassified emails
                for m in msgs:
                    existing = db.get_email_classification_by_message_id(mission_id, m["id"], db_path=db_path)
                    if existing:
                        continue  # Already downloaded, classified, and stored in SQLite!

                    full = connector.get_message(m["id"])
                    headers = {h["name"].lower(): h["value"] for h in full.get("payload", {}).get("headers", [])}
                    # Stream C: parse payload.parts on-device — the
                    # snippet is NOT the body. text/plain first, else
                    # text/html stripped; base64url-decoded,
                    # charset-aware; capped at MAX_BODY_CHARS.
                    parsed_body, body_truncated = parse_gmail_message_body(full)
                    email_items.append(
                        EmailItem(
                            id=full["id"],
                            thread_id=full.get("threadId", full["id"]),
                            sender=headers.get("from", ""),
                            recipient=headers.get("to", ""),
                            subject=headers.get("subject", ""),
                            snippet=full.get("snippet", ""),
                            body_text=parsed_body or full.get("snippet", ""),
                            body_truncated=body_truncated,
                            received_at=float(full.get("internalDate", time.time() * 1000)) / 1000.0,
                            is_unread="UNREAD" in full.get("labelIds", []),
                            is_replied=False,
                            labels=full.get("labelIds", []),
                            raw_headers=headers,
                        )
                    )
                new_cursor = str(int(time.time()))
            else:
                # Outlook MS Graph — parse body.content on-device;
                # bodyPreview is only a truncated preview, never the body.
                vals = connector.list_messages(limit=50)
                for v in vals:
                    msg_id = v.get("id")
                    if msg_id and db.get_email_classification_by_message_id(mission_id, msg_id, db_path=db_path):
                        continue
                    # list_messages returns previews only; fetch the
                    # full message so body.content is available.
                    try:
                        full_msg = connector.get_message(msg_id) if msg_id else {}
                    except Exception:
                        full_msg = {}
                    merged = dict(v)
                    if isinstance(full_msg, dict) and full_msg:
                        merged.update(full_msg)
                    parsed_body, body_truncated = parse_outlook_message_body(merged)
                    email_items.append(
                        EmailItem(
                            id=v.get("id"),
                            thread_id=v.get("id"),
                            sender=v.get("from", {}).get("emailAddress", {}).get("address", ""),
                            subject=v.get("subject", ""),
                            snippet=v.get("bodyPreview", ""),
                            body_text=parsed_body or v.get("bodyPreview", ""),
                            body_truncated=body_truncated,
                            received_at=time.time(),
                            is_unread=v.get("isRead") is False,
                            is_replied=False,
                        )
                    )
                new_cursor = str(int(time.time()))
        except Exception as exc:
            logger.error("Live mailbox sync failed: %s", exc)
            task_record.state = "failed"
            task_record.message = f"Mailbox sync failed: {exc}"
            await hub.broadcast_progress(task_record)
            db.log_email_audit(mission_id, "sync_failed", {"error": str(exc)}, db_path=db_path)
            return {"status": "failed", "error": str(exc)}

    # 2. Classification & Processing
    task_record.message = "Analyzing incoming messages..."
    await hub.broadcast_progress(task_record)

    total_synced = len(email_items)
    new_unnecessary = 0
    new_important = 0
    new_trashed = 0
    new_dry_run = 0
    new_neglected = 0

    notif_policy = NotificationPolicy(**mission.get("notification_policy", {})) if mission.get("notification_policy") else NotificationPolicy()

    for email in email_items:
        # Check existing classification
        existing = db.get_email_classification_by_message_id(mission_id, email.id, db_path=db_path)

        if existing:
            # Check for state changes (e.g. user replied or marked read)
            if existing.get("is_replied") != int(email.is_replied) or existing.get("is_unread") != int(email.is_unread):
                existing["is_replied"] = int(email.is_replied)
                existing["is_unread"] = int(email.is_unread)
                db.save_email_classification(existing, db_path=db_path)
                if email.is_replied:
                    # User handled it! Resolve any pending notification
                    notifs = db.get_email_notifications(mission_id, status="sent", db_path=db_path)
                    for n in notifs:
                        if n.get("message_id") == email.id:
                            db.update_email_notification_status(n["id"], "resolved", db_path=db_path)
            cls_result_dict = existing
            category = existing.get("category", "uncertain")
        else:
            # Stream C: store ONLY the redacted subject/snippet/
            # reasoning. Sender/recipient stay as structured facts
            # (they are Fernet-encrypted at rest by
            # db.save_email_classification); the raw body is never
            # stored — body_text lives in memory for this tick only.
            task_record.message = f"Classifying: {redact_email_pii(email.subject)[:35]}..."
            await hub.broadcast_progress(task_record)

            cls = classify_email(email)
            category = cls.category
            cls_record = {
                "mission_id": mission_id,
                "message_id": email.id,
                "thread_id": email.thread_id,
                "sender": email.sender,
                "recipient": email.recipient,
                "subject": redact_email_pii(email.subject),
                "snippet": redact_email_pii(email.snippet),
                "received_at": email.received_at,
                "category": cls.category,
                "subcategory": cls.subcategory,
                "importance_score": cls.importance_score,
                "unnecessary_confidence": cls.unnecessary_confidence,
                # M5: persist the degraded flag on the record so a
                # capped uncertain verdict is distinguishable from a
                # confident one (and re-reads keep the flag).
                "classifier_degraded": 1 if cls.classifier_degraded else 0,
                "reasoning": redact_email_pii(cls.reasoning),
                "deadline": cls.deadline,
                "required_action": cls.required_action,
                "is_unread": email.is_unread,
                "is_replied": email.is_replied,
                "action_taken": "none",
                "raw_headers": email.raw_headers,
            }
            cls_result_dict = db.save_email_classification(cls_record, db_path=db_path)
            db.log_email_audit(
                mission_id,
                "classified",
                {
                    "message_id": email.id,
                    # Audit details pass through scrub_persistent in
                    # db.log_email_audit, but redact here too: a subject
                    # carrying a card/OTP must never sit in the log raw.
                    "subject": redact_email_pii(email.subject),
                    "category": cls.category,
                    "subcategory": cls.subcategory,
                    "confidence": cls.unnecessary_confidence,
                    "reasoning": redact_email_pii(cls.reasoning),
                },
                message_id=email.id,
                db_path=db_path,
            )

        if category == "unnecessary":
            new_unnecessary += 1
            # 3. Cleanup Evaluation
            if cls_result_dict.get("action_taken") not in ("moved_to_trash", "restored"):
                task_record.message = "Reviewing deletion eligibility..."
                await hub.broadcast_progress(task_record)

                from .models import EmailClassificationResult
                c_obj = EmailClassificationResult(
                    category=cls_result_dict["category"],
                    subcategory=cls_result_dict.get("subcategory", "unknown"),
                    importance_score=cls_result_dict.get("importance_score", 0.0),
                    unnecessary_confidence=cls_result_dict.get("unnecessary_confidence", 0.0),
                    reasoning=cls_result_dict.get("reasoning", ""),
                    deadline=cls_result_dict.get("deadline"),
                    required_action=cls_result_dict.get("required_action"),
                    # M5: keep the degraded flag on re-reads, so the
                    # cleanup evaluator sees the same verdict the
                    # classifier produced (a capped uncertain).
                    classifier_degraded=bool(cls_result_dict.get("classifier_degraded")),
                )
                decision = evaluate_and_execute_cleanup(mission, email, c_obj, connector, db_path=db_path)
                if decision.action == "moved_to_trash":
                    new_trashed += 1
                    cls_result_dict["action_taken"] = "moved_to_trash"
                    cls_result_dict["action_verified"] = 1 if decision.verified else 0
                    cls_result_dict["action_timestamp"] = time.time()
                    db.save_email_classification(cls_result_dict, db_path=db_path)
                    task_record.message = f"Moved to Trash: {redact_email_pii(email.subject)[:30]}..."
                    await hub.broadcast_progress(task_record)
                    # Deletion receipt: if the user asked for one ("."
                    # or "deleted") on every deletion, post it to the
                    # mission's chat. This runs in the background tick,
                    # where no LLM is present, so the receipt must be
                    # posted by code — the agent's chat promise alone
                    # cannot deliver it. Same pattern as the neglect
                    # notification below (db.add_message + touch_chat).
                    _post_delete_receipt(mission, task_record, db_path=db_path)
                elif decision.action == "dry_run_flagged":
                    new_dry_run += 1
                    cls_result_dict["action_taken"] = "dry_run_flagged"
                    cls_result_dict["action_verified"] = 1
                    cls_result_dict["action_timestamp"] = time.time()
                    db.save_email_classification(cls_result_dict, db_path=db_path)

        elif category == "important":
            new_important += 1
            # 4. Neglect Detection
            task_record.message = "Detecting important emails..."
            await hub.broadcast_progress(task_record)

            from .models import EmailClassificationResult
            c_obj = EmailClassificationResult(
                category=cls_result_dict["category"],
                subcategory=cls_result_dict.get("subcategory", "unknown"),
                importance_score=cls_result_dict.get("importance_score", 0.0),
                unnecessary_confidence=cls_result_dict.get("unnecessary_confidence", 0.0),
                reasoning=cls_result_dict.get("reasoning", ""),
                deadline=cls_result_dict.get("deadline"),
                required_action=cls_result_dict.get("required_action"),
                # M5: keep the degraded flag on re-reads, so the
                # neglect evaluator sees the same verdict the
                # classifier produced (a capped uncertain).
                classifier_degraded=bool(cls_result_dict.get("classifier_degraded")),
            )
            neglect = evaluate_email_neglect(email, c_obj, notif_policy)
            if neglect:
                new_neglected += 1
                # Deduplication: Check if notification already sent
                existing_notifs = [
                    n for n in db.get_email_notifications(mission_id, db_path=db_path)
                    if n.get("message_id") == email.id
                ]
                if not existing_notifs:
                    task_record.message = f"Preparing notification: {redact_email_pii(email.subject)[:30]}..."
                    await hub.broadcast_progress(task_record)

                    db.save_email_notification({
                        "mission_id": mission_id,
                        "message_id": email.id,
                        "sender": neglect["sender"],
                        # Redacted: encrypted at rest, but a decrypted
                        # read must still never carry a raw card/OTP.
                        "subject": redact_email_pii(neglect["subject"]),
                        "importance_reason": neglect["importance_reason"],
                        "neglect_reason": neglect["neglect_reason"],
                        "received_at": neglect["received_at"],
                        "deadline": neglect["deadline"],
                        "recommended_action": neglect["recommended_action"],
                    }, db_path=db_path)
                    cls_result_dict["notified"] = 1
                    db.save_email_classification(cls_result_dict, db_path=db_path)
                    db.log_email_audit(
                        mission_id,
                        "neglect_notified",
                        {
                            "message_id": email.id,
                            "subject": redact_email_pii(email.subject),
                            "deadline": neglect["deadline"],
                            "reason": neglect["neglect_reason"],
                        },
                        message_id=email.id,
                        db_path=db_path,
                    )

                    conv_id = mission.get("conversation_id")
                    if conv_id:
                        deadline_str = f"\n• **Deadline / Target:** {neglect['deadline']}" if neglect.get("deadline") else ""
                        notif_text = (
                            f"🔔 **Important Email Alert**\n\n"
                            f"• **From:** {neglect['sender']}\n"
                            f"• **Subject:** {redact_email_pii(neglect['subject'])}\n"
                            f"• **Alert:** {neglect['neglect_reason']}{deadline_str}\n"
                            f"• **Recommended Action:** {neglect['recommended_action']}"
                        )
                        db.add_message(conv_id, "agent", notif_text, evidence="email_notification", task_id=task_record.task_id, db_path=db_path)
                        db.touch_chat(conv_id, db_path=db_path)

                    # Phase 2 item 2.12 (P2-24 / S7-9): route the
                    # alert through the outbox too. The chat message
                    # above is not a notification surface — no toast,
                    # no feed row, no missed-event pull — so an alert
                    # the user never opens the chat for is never
                    # seen. The outbox row uses the 2.1 structured
                    # alert shape (result_kind, status, checked_at,
                    # email facts in diff_data); the dedup key makes
                    # a re-tick a no-op (the get_email_notifications
                    # check above is the in-process guard, the key is
                    # the restart-proof one). No action_label/url:
                    # there is no email deep-link route, and the
                    # 2.19 rule says no action means no link — the
                    # row still carries conversation_id so the
                    # frontend routes it to the right chat. This
                    # runs even when conv_id is None (the chat
                    # message is skipped then, but the outbox is the
                    # primary alert surface). All fields are already
                    # redacted. Best-effort: the alert above already
                    # landed, and a failure here must never break
                    # the tick.
                    try:
                        from app.monitoring_scheduler import (
                            broadcast_outbox_notification,
                            post_outbox_notification,
                        )

                        _note_id = post_outbox_notification(
                            "email_important_alert", mission_id,
                            "Important email needs attention",
                            f"From {neglect['sender']}: "
                            f"{redact_email_pii(neglect['subject'])} — "
                            f"{neglect['neglect_reason']}",
                            diff_data={
                                "message_id": email.id,
                                "sender": neglect["sender"],
                                "subject": redact_email_pii(
                                    neglect["subject"]),
                                "deadline": neglect.get("deadline"),
                                "recommended_action": neglect.get(
                                    "recommended_action"),
                                "task_id": task_record.task_id,
                            },
                            conversation_id=conv_id,
                            result_kind="email_alert",
                            status="changed",
                            checked_at=time.time(),
                            dedup_key=f"email_alert:{mission_id}:{email.id}",
                            db_path=db_path,
                        )
                        await broadcast_outbox_notification(
                            _note_id, db_path=db_path)
                    except Exception:
                        logger.warning(
                            "email alert outbox post failed for %s",
                            email.id, exc_info=True)

    # 5. Finalize Mission State & Next Run
    now = time.time()
    freq = mission.get("frequency_seconds", 300)
    db.update_email_mission(
        mission_id,
        {
            "last_sync_at": now,
            "next_run_at": now + freq,
            "sync_cursor": new_cursor,
        },
        db_path=db_path,
    )

    stats = db.get_email_dashboard_stats(mission_id, db_path=db_path)

    task_record.state = "completed"
    task_record.steps_done = 1
    task_record.message = (
        f"Email scan completed ({mode}): {stats.get('total_processed', 0)} messages, "
        f"{stats.get('moved_to_trash', 0)} in Trash, "
        f"{stats.get('dry_run_flagged', 0)} dry-run flagged, "
        f"{stats.get('neglected_awaiting_attention', 0)} needing attention."
    )
    await hub.broadcast_progress(task_record)

    db.log_email_audit(
        mission_id,
        "sync_completed",
        {
            "mode": mode,
            "total_synced": total_synced,
            "stats": stats,
        },
        db_path=db_path,
    )

    return {
        "status": "success",
        "mission_id": mission_id,
        "mode": mode,
        "stats": stats,
    }

