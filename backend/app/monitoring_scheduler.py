"""Bounded, non-blocking persistent mission scheduler (UTC cron / interval)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import time
import uuid

from . import db
from .hub import hub

logger = logging.getLogger(__name__)

# Stream C: India Standard Time is the user's timezone (UTC+5:30,
# no daylight saving). Contract §3/§6: store UTC in the DB, display
# IST in the UI with the offset stated. Every user-facing time in this
# stream goes through format_ist.
IST = timezone(timedelta(hours=5, minutes=30))


def _hour_12(dt: datetime) -> int:
    """12-hour clock hour without padding — portable across platforms.

    The no-pad-hour directive (percent, dash, capital I) is a
    Linux/glibc extension: on Windows it raises ``ValueError:
    Invalid format string``, which crashed every monitoring/alert
    render on a Windows laptop (the user-visible "Invalid format
    string" failure, 0 steps executed). Build the hour by hand
    instead of asking strftime for it.
    """
    return dt.hour % 12 or 12


def format_ist(ts: float | None) -> str | None:
    """Epoch seconds -> 'Fri 27 Nov 2026, 2:30 PM IST' (None stays None)."""
    if ts is None:
        return None
    dt = datetime.fromtimestamp(float(ts), IST)
    return f"{dt:%a %d %b %Y}, {_hour_12(dt)}:{dt:%M %p} IST"


def format_ist_short(ts: float | None) -> str | None:
    """Epoch seconds -> '27 Nov 2026, 2:30 PM IST' (None stays None)."""
    if ts is None:
        return None
    dt = datetime.fromtimestamp(float(ts), IST)
    return f"{dt:%d %b %Y}, {_hour_12(dt)}:{dt:%M %p} IST"


# Stream C: additive schema for the notification outbox + job outcomes
# + alert cooldown. db.py is NOT owned by this stream, so the columns
# / table are added idempotently here (PRAGMA check + ALTER TABLE) the
# first time any Stream C path touches a DB. Nothing existing is
# altered; a DB without these columns keeps working (callers read them
# defensively).
_STREAM_C_COLUMNS = {
    "monitoring_events": [("delivered_at", "REAL")],
    "monitoring_missions": [
        ("alert_cooldown_seconds", "INTEGER NOT NULL DEFAULT 60"),
        # Stream 5 (M10): slow-mission quarantine. consecutive_timeouts
        # counts back-to-back per-mission timeouts; quarantined_until
        # (epoch, NULL = not quarantined) is set when the count hits
        # MONITOR_QUARANTINE_AFTER_TIMEOUTS. claim_due excludes
        # quarantined missions, so a slow mission stops occupying a
        # slot; a success resets both.
        ("consecutive_timeouts", "INTEGER NOT NULL DEFAULT 0"),
        ("quarantined_until", "REAL"),
    ],
    "scheduled_jobs": [
        ("last_outcome", "TEXT"),
        ("last_error", "TEXT"),
        ("last_run_outcome_at", "REAL"),
    ],
    # Stream A: which chat a notification belongs to (NULL = unknown
    # origin, e.g. a pre-migration row or a monitor alert whose
    # mission lookup failed). The frontend drops frames whose chat
    # differs from the open chat; NULL still renders (back-compat).
    # Phase 2 item 2.1 (P2-16 / S7-7/8): additive structured-result
    # columns so the frontend renders from fields instead of parsing
    # URLs out of prose. Old rows have NULLs and default safely.
    "notification_outbox": [
        ("conversation_id", "TEXT"),
        ("result_kind", "TEXT"),
        ("action_label", "TEXT"),
        ("action_url", "TEXT"),
        ("checked_at", "REAL"),
        ("status", "TEXT"),
        # Phase 2 item 2.10 (E3 / A-12): durable dedup key
        # (job_id, run task_id). NULL on legacy rows; the partial
        # unique index below is what enforces exactly-once.
        ("dedup_key", "TEXT"),
    ],
}
_SCHEMA_DONE: set[str | None] = set()


def ensure_stream_c_schema(db_path: str | None = None) -> None:
    """Create the notification outbox table and add Stream C columns.

    Idempotent and safe to call on every entry point. The outbox holds
    notifications that are NOT monitoring events (e.g. a scheduled job
    blocked on confirmation/takeover) AND — Stream A — one durable
    row per monitoring alert (kind ``monitor``, ref_id = the event
    id), so a monitor alert has a notification-outbox row the
    reconnect pull returns even when no socket was ever connected.
    ``list_unread_events`` / ``count_unread_events`` deduplicate the
    outbox monitor row against its monitoring_events row, so one
    alert is never listed or counted twice.
    """
    # Stream D: the done-set must be keyed by the RESOLVED database
    # path, not the argument. db_path=None means "whatever
    # PRIVAGENT_DB_PATH says now", and that changes between tests (and
    # between a tmp DB and the real one). Keying on None marked the
    # schema done after the first database and silently skipped the
    # outbox table for every later one — broadcast_event's outbox post
    # then vanished into a swallowed exception.
    resolved = db._get_db_path(db_path)
    if resolved in _SCHEMA_DONE:
        return
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS notification_outbox (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, ref_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
            diff_data TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
            delivered_at REAL, acknowledged INTEGER NOT NULL DEFAULT 0,
            conversation_id TEXT, result_kind TEXT, action_label TEXT,
            action_url TEXT, checked_at REAL, status TEXT, dedup_key TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_unread ON notification_outbox(acknowledged, created_at DESC)")
        # Phase 2 item 2.10 (E3 / A-12): durable exactly-once key.
        # Partial index: legacy rows (dedup_key NULL) never collide.
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_dedup "
                     "ON notification_outbox(dedup_key) WHERE dedup_key IS NOT NULL")
        for table, columns in _STREAM_C_COLUMNS.items():
            try:
                existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            except Exception:
                continue
            for name, decl in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    _SCHEMA_DONE.add(resolved)


def post_outbox_notification(kind: str, ref_id: str, title: str, summary: str,
                             *, diff_data: dict | None = None,
                             conversation_id: str | None = None,
                             quiet: bool = False,
                             # Phase 2 item 2.1: structured-result
                             # columns (additive; None = old-style row).
                             result_kind: str | None = None,
                             action_label: str | None = None,
                             action_url: str | None = None,
                             checked_at: float | None = None,
                             status: str | None = None,
                             # Phase 2 item 2.10 (E3 / A-12): durable
                             # exactly-once key. When given, a second
                             # post with the same key is a no-op that
                             # returns the FIRST row's id — the
                             # in-memory _finalized_runs set is the
                             # fast path, this is the restart-proof one.
                             dedup_key: str | None = None,
                             db_path: str | None = None) -> str:
    """Persist a non-monitor notification (scheduled-job blocked, ...).

    Returns the outbox row id. Delivery follows the same rule as
    monitoring events: not delivered until a client acknowledges it or
    the missed-event pull returns it.

    Stream A: ``conversation_id`` is the chat the notification belongs
    to (the job's originating chat); ``quiet`` marks a no-change run
    as already acknowledged + delivered at write time, so it never
    toasts, never badges, and only shows in the Activity feed.
    """
    ensure_stream_c_schema(db_path)
    now = time.time()
    note_id = str(uuid.uuid4())
    with db.get_connection(db_path) as conn:
        if dedup_key is not None:
            cur = conn.execute(
                """INSERT OR IGNORE INTO notification_outbox
                   (id, kind, ref_id, title, summary, diff_data, created_at,
                    delivered_at, acknowledged, conversation_id,
                    result_kind, action_label, action_url, checked_at, status,
                    dedup_key)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (note_id, kind, ref_id, title, summary,
                 json.dumps(diff_data or {}), now,
                 now if quiet else None, 1 if quiet else 0,
                 conversation_id or None,
                 result_kind, action_label, action_url,
                 checked_at if checked_at is not None else now, status,
                 dedup_key),
            )
            if cur.rowcount == 0:
                existing = conn.execute(
                    "SELECT id FROM notification_outbox WHERE dedup_key=?",
                    (dedup_key,)).fetchone()
                if existing is not None:
                    return str(existing["id"])
            return note_id
        conn.execute(
            """INSERT INTO notification_outbox
               (id, kind, ref_id, title, summary, diff_data, created_at,
                delivered_at, acknowledged, conversation_id,
                result_kind, action_label, action_url, checked_at, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (note_id, kind, ref_id, title, summary,
             json.dumps(diff_data or {}), now,
             now if quiet else None, 1 if quiet else 0,
             conversation_id or None,
             result_kind, action_label, action_url,
             checked_at if checked_at is not None else now, status),
        )
    return note_id


async def broadcast_outbox_notification(note_id: str, *, db_path: str | None = None) -> None:
    """Push one outbox notification to live WS clients (best-effort).

    The row stays unread until acknowledged or pulled, so a closed
    frontend loses nothing — the pull is the durable channel.
    """
    from starlette.websockets import WebSocketDisconnect, WebSocketState

    ensure_stream_c_schema(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM notification_outbox WHERE id=?", (note_id,)
        ).fetchone()
    if row is None:
        return
    envelope = {
        "type": "SCHEDULED_JOB_BLOCKED" if row["kind"] == "scheduled_blocked" else "NOTIFICATION",
        "kind": row["kind"],
        "ref_id": row["ref_id"],
        "title": row["title"],
        "message": row["summary"],
        "event_id": row["id"],
        # Stream A: the originating chat. The frontend drops this
        # frame when it names a different chat than the open one.
        "chat_id": row["conversation_id"] if "conversation_id" in row.keys() else None,
        "conversation_id": row["conversation_id"] if "conversation_id" in row.keys() else None,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(row["created_at"]))),
        # Phase 2 item 2.1: structured-result fields for the frontend
        # (absent/None on old rows — the frontend defaults safely).
        "result_kind": row["result_kind"] if "result_kind" in row.keys() else None,
        "action_label": row["action_label"] if "action_label" in row.keys() else None,
        "action_url": row["action_url"] if "action_url" in row.keys() else None,
        "checked_at": row["checked_at"] if "checked_at" in row.keys() else None,
        "status": row["status"] if "status" in row.keys() else None,
    }
    for ws in list(hub.client_sockets):
        if getattr(ws, "client_state", None) == WebSocketState.DISCONNECTED or getattr(ws, "application_state", None) == WebSocketState.DISCONNECTED:
            hub.client_sockets.remove(ws) if ws in hub.client_sockets else None
            continue
        try:
            await ws.send_json(envelope)
        except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError, OSError):
            hub.client_sockets.remove(ws) if ws in hub.client_sockets else None
        except Exception:
            hub.client_sockets.remove(ws) if ws in hub.client_sockets else None


def list_unread_events(*, since: float | None = None, unread_only: bool = False,
                       limit: int = 100, db_path: str | None = None) -> list[dict]:
    """Unified missed-event pull: monitoring events + outbox rows.

    Sorted newest first. Each row carries kind ('monitor' | outbox
    kind), acknowledged, notification_sent/delivered_at. Callers that
    surface these rows should mark them read via mark_events_read, or
    delivered via mark_events_delivered.
    """
    ensure_stream_c_schema(db_path)
    events: list[dict] = []
    with db.get_connection(db_path) as conn:
        query = ("SELECT id, mission_id, task_id, detected_at, title, summary, diff_data,"
                 " notification_sent, acknowledged, state_hash FROM monitoring_events")
        clauses: list[str] = []
        params: list = []
        if since is not None:
            clauses.append("detected_at >= ?")
            params.append(since)
        if unread_only:
            clauses.append("acknowledged = 0")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY detected_at DESC LIMIT ?"
        params.append(limit)
        try:
            delivered = {r[1] for r in conn.execute("PRAGMA table_info(monitoring_events)").fetchall()}
            has_delivered = "delivered_at" in delivered
        except Exception:
            has_delivered = False
        for r in conn.execute(query, params).fetchall():
            d = dict(r)
            try:
                d["diff_data"] = json.loads(d.get("diff_data") or "{}")
            except Exception:
                d["diff_data"] = {}
            d["kind"] = "monitor"
            d["created_at"] = d.pop("detected_at")
            # Stream A: the watch's chat, so the frontend pull can
            # render this alert only in its own chat.
            try:
                mrow = conn.execute(
                    "SELECT conversation_id FROM monitoring_missions WHERE id=?",
                    (d.get("mission_id"),),
                ).fetchone()
                d["chat_id"] = mrow["conversation_id"] if mrow else None
            except Exception:
                d["chat_id"] = None
            if has_delivered:
                row2 = conn.execute("SELECT delivered_at FROM monitoring_events WHERE id=?", (d["id"],)).fetchone()
                d["delivered_at"] = row2["delivered_at"] if row2 else None
            else:
                d["delivered_at"] = None
            events.append(d)
        # Outbox rows (scheduled-job blocked, ...).
        query2 = ("SELECT id, kind, ref_id, title, summary, diff_data, created_at,"
                  " delivered_at, acknowledged, conversation_id, result_kind,"
                  " action_label, action_url, checked_at, status"
                  " FROM notification_outbox")
        clauses2: list[str] = []
        params2: list = []
        if since is not None:
            clauses2.append("created_at >= ?")
            params2.append(since)
        if unread_only:
            clauses2.append("acknowledged = 0")
        if clauses2:
            query2 += " WHERE " + " AND ".join(clauses2)
        query2 += " ORDER BY created_at DESC LIMIT ?"
        params2.append(limit)
        for r in conn.execute(query2, params2).fetchall():
            d = dict(r)
            try:
                d["diff_data"] = json.loads(d.get("diff_data") or "{}")
            except Exception:
                d["diff_data"] = {}
            # Stream A: an outbox row of kind "monitor" is the
            # durable notification record of a monitoring event
            # already listed above (same ref_id = event id). List
            # the alert once — skip the duplicate row.
            if d.get("kind") == "monitor" and any(
                e.get("id") == d.get("ref_id") for e in events
            ):
                continue
            d["mission_id"] = d.pop("ref_id")
            d["task_id"] = None
            # Stream A: the originating chat for the pull filter.
            d["chat_id"] = d.get("conversation_id") or None
            d["notification_sent"] = 1 if d.get("delivered_at") else 0
            d["state_hash"] = ""
            events.append(d)
    events.sort(key=lambda e: e.get("created_at") or 0, reverse=True)
    return events[:limit]


def mark_events_delivered(event_ids: list[str], *, db_path: str | None = None) -> None:
    """Mark events delivered: the missed-event pull returned them.

    Contract §3: an event is not 'delivered' until a client
    acknowledges it OR the pull returns it. This is the pull half.
    """
    if not event_ids:
        return
    ensure_stream_c_schema(db_path)
    now = time.time()
    with db.get_connection(db_path) as conn:
        for event_id in event_ids:
            try:
                conn.execute(
                    "UPDATE monitoring_events SET notification_sent=1, delivered_at=? WHERE id=?",
                    (now, event_id),
                )
            except Exception:
                try:
                    conn.execute(
                        "UPDATE monitoring_events SET notification_sent=1 WHERE id=?",
                        (event_id,),
                    )
                except Exception:
                    pass
            conn.execute(
                "UPDATE notification_outbox SET delivered_at=? WHERE id=?",
                (now, event_id),
            )


def mark_event_read(event_id: str, *, db_path: str | None = None) -> bool:
    """Mark one event (monitor or outbox) acknowledged/read."""
    ensure_stream_c_schema(db_path)
    with db.get_connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE monitoring_events SET acknowledged=1 WHERE id=?", (event_id,)
        )
        if cur.rowcount:
            return True
        cur = conn.execute(
            "UPDATE notification_outbox SET acknowledged=1 WHERE id=?", (event_id,)
        )
        return bool(cur.rowcount)


def count_unread_events(*, db_path: str | None = None) -> int:
    ensure_stream_c_schema(db_path)
    with db.get_connection(db_path) as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM monitoring_events WHERE acknowledged=0"
        ).fetchone()[0]
        # Stream A: outbox rows of kind "monitor" mirror a
        # monitoring event (same alert) — they are counted via the
        # events table above, never twice.
        m = conn.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE acknowledged=0 AND kind != 'monitor'"
        ).fetchone()[0]
    return int(n) + int(m)


# Stream 5 (M10): per-mission isolation for the monitoring loop.
# A single slow check used to occupy one of 5 slots indefinitely —
# 5 slow missions stalled every other watch, and the 10 s tick kept
# re-claiming only when a slot freed. Each mission now gets its own
# timeout (MONITOR_PER_MISSION_TIMEOUT_S, default 150 s — above the
# worst honest check: 10 s HTTP + a 2-attempt headless render at 40 s
# each + backoff, ~100 s), and a mission that times out
# MONITOR_QUARANTINE_AFTER_TIMEOUTS times in a row is quarantined
# for MONITOR_QUARANTINE_SECONDS (default 10 min): it stops
# occupying slots, its row shows the quarantine honestly
# (quarantined_until + last_failure_kind 'timeout'), and a later
# success re-admits it. Env overrides exist for tests and tuning.
import os as _os

MONITOR_PER_MISSION_TIMEOUT_S = float(_os.getenv("PRIVAGENT_MONITOR_PER_MISSION_TIMEOUT_S", "150"))
MONITOR_QUARANTINE_AFTER_TIMEOUTS = int(_os.getenv("PRIVAGENT_MONITOR_QUARANTINE_AFTER_TIMEOUTS", "3"))
MONITOR_QUARANTINE_SECONDS = float(_os.getenv("PRIVAGENT_MONITOR_QUARANTINE_SECONDS", "600"))

# In-flight guard (M10): mission ids whose check task is currently
# running in this process. claim_due skips them, so a mission whose
# next_run_at comes due again while its previous check is still
# running is never claimed twice — the 10 s tick cannot stack a
# second concurrent check of the same slow mission behind the first.
_IN_FLIGHT_MISSIONS: set[str] = set()


def mission_quarantine(mission_id: str, *, db_path: str | None = None) -> dict | None:
    """Quarantine state for one mission, or None when it has none.

    Returns ``{"quarantined": bool, "quarantined_until": float|None,
    "consecutive_timeouts": int}``. The UI/status surface reads this
    (``get_monitor_status`` returns the full row, which also carries
    ``quarantined_until``) — a quarantined mission is shown as
    quarantined, never as silently stalled.
    """
    ensure_stream_c_schema(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT consecutive_timeouts, quarantined_until FROM monitoring_missions WHERE id=?",
            (mission_id,),
        ).fetchone()
    if row is None:
        return None
    try:
        until = row["quarantined_until"]
    except (KeyError, IndexError, TypeError):
        until = None
    try:
        count = int(row["consecutive_timeouts"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        count = 0
    return {
        "quarantined": bool(until is not None and float(until) > time.time()),
        "quarantined_until": float(until) if until is not None else None,
        "consecutive_timeouts": count,
    }


def _record_monitor_timeout(mission_id: str, *, db_path: str | None = None) -> str:
    """Record one per-mission timeout. Returns ``"quarantined"`` when
    the mission just crossed the threshold, else ``"active"``.

    A timeout is NOT a failure for the 5-strike failure rule: a slow
    site is not a dead site, and counting timeouts as failures would
    kill a watch for being slow. Timeouts have their own counter and
    their own consequence (quarantine). The failure kind is stored
    as ``timeout`` so the row says why the mission is quarantined.
    """
    from .monitoring_spec import classify_failure, record_failure

    ensure_stream_c_schema(db_path)
    record_failure(mission_id, "timeout", "monitoring check timed out", db_path=db_path)
    now = time.time()
    with db.get_connection(db_path) as conn:
        try:
            row = conn.execute(
                "SELECT consecutive_timeouts FROM monitoring_missions WHERE id=?",
                (mission_id,),
            ).fetchone()
            prior = int(row["consecutive_timeouts"] or 0) if row else 0
        except Exception:
            prior = 0
        count = prior + 1
        if count >= MONITOR_QUARANTINE_AFTER_TIMEOUTS:
            until = now + MONITOR_QUARANTINE_SECONDS
            try:
                conn.execute(
                    "UPDATE monitoring_missions SET consecutive_timeouts=?, quarantined_until=?,"
                    " last_run_at=? WHERE id=?",
                    (count, until, now, mission_id),
                )
            except Exception:
                pass
            logger.warning(
                "monitor %s: quarantined after %d consecutive timeouts until %s",
                mission_id, count, format_ist(until))
            return "quarantined"
        try:
            conn.execute(
                "UPDATE monitoring_missions SET consecutive_timeouts=?, last_run_at=? WHERE id=?",
                (count, now, mission_id),
            )
        except Exception:
            pass
    return "active"


def _clear_monitor_timeout(mission_id: str, *, db_path: str | None = None) -> None:
    """A successful check clears the timeout counter and any
    quarantine — the mission is re-admitted to normal scheduling."""
    with db.get_connection(db_path) as conn:
        try:
            conn.execute(
                "UPDATE monitoring_missions SET consecutive_timeouts=0, quarantined_until=NULL"
                " WHERE id=?",
                (mission_id,),
            )
        except Exception:
            pass


# A watch is not killed by one bad tick. A transient failure (DNS,
# connect timeout, a site hiccup) keeps the mission active so it
# retries on its normal cadence; only a permanent refusal, or this
# many transient failures in a row, ends it — and the end is recorded
# as a monitoring event so the user can see the watch died, instead
# of it vanishing silently (claim_due only ever selects 'active').
MAX_CONSECUTIVE_MONITOR_FAILURES = 5


def _is_transient_refusal(reason: str | None) -> bool:
    """Only a DNS-resolution refusal is transient; every other URL
    refusal (malformed URL, disallowed scheme, private/internal
    host) is a stable fact about the URL."""
    return bool(reason) and "does not resolve" in reason


def _record_monitor_failure(mission_id: str, reason: str, *, permanent: bool = False,
                          kind: str | None = None, db_path: str | None = None) -> tuple[str, dict | None]:
    """Record one failed check tick. Returns (status, death_event).

    Transient: count rises, mission stays 'active' and retries next
    tick. Permanent, or MAX_CONSECUTIVE_MONITOR_FAILURES transient
    failures in a row: status becomes 'failed' and a monitoring
    event is recorded describing why the watch stopped.

    Stream A (§6): the failure kind is classified (see
    ``app.monitoring_spec.classify_failure``) and stored on the
    mission row (``last_failure_kind`` / ``last_failure_reason`` /
    ``last_failure_at``) so the user — and the UI — can say *why* a
    watch is failing instead of showing a bare count. Recording a
    failure never touches ``last_state_hash`` / ``last_state_json``:
    a failed tick must not overwrite a verified baseline. Kinds in
    ``PERMANENT_KINDS`` (authentication / permission / invalid
    target) stop the watch at once — retrying the same check
    cannot fix them."""
    from .monitoring_spec import PERMANENT_KINDS, classify_failure, record_failure

    failure_kind = kind or classify_failure(reason)
    if failure_kind in PERMANENT_KINDS:
        permanent = True
    record_failure(mission_id, failure_kind, reason, db_path=db_path)
    now = time.time()
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT consecutive_failures FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone()
        prior = int(row["consecutive_failures"] or 0) if row else 0
        count = 0 if permanent else prior + 1
        if permanent or count >= MAX_CONSECUTIVE_MONITOR_FAILURES:
            conn.execute(
                "UPDATE monitoring_missions SET status='failed', last_run_at=?, consecutive_failures=? WHERE id=?",
                (now, count, mission_id),
            )
            event = {
                "id": str(uuid.uuid4()), "mission_id": mission_id, "task_id": None,
                "detected_at": now, "title": "Monitoring stopped",
                "summary": f"Watch stopped after {count} consecutive failed check(s): {reason}",
                "diff_data": {"reason": reason}, "state_hash": "",
            }
            conn.execute(
                """INSERT INTO monitoring_events (id, mission_id, detected_at, title, summary, diff_data, state_hash)
                   VALUES (?,?,?,?,?,?,?)""",
                (event["id"], mission_id, now, event["title"], event["summary"],
                 json.dumps(event["diff_data"]), ""),
            )
            return "failed", event
        conn.execute(
            "UPDATE monitoring_missions SET last_run_at=?, consecutive_failures=? WHERE id=?",
            (now, count, mission_id),
        )
        return "active", None


def _record_monitor_success(mission_id: str) -> None:
    """A clean check resets the consecutive-failure count."""
    ensure_stream_c_schema()
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE monitoring_missions SET consecutive_failures=0 WHERE id=?", (mission_id,)
        )
        # Stream 5 (M10): a success also clears the timeout counter
        # and any quarantine — the mission proved it can complete,
        # so it is re-admitted to normal scheduling.
        try:
            conn.execute(
                "UPDATE monitoring_missions SET consecutive_timeouts=0, quarantined_until=NULL"
                " WHERE id=?",
                (mission_id,),
            )
        except Exception:
            pass
    # Stream A (§5): a tick that stored a real observation has a
    # verified baseline — even for watches created outside the
    # orchestration pipeline (which marks the baseline at creation).
    # Phase 2 item 2.2 (S4-08): a price condition whose stored state
    # has no price is NOT verified — the check succeeded, but a
    # price-less baseline can never fire, so it stays pending. The
    # failure counters above are still reset: the check itself ran.
    try:
        from .monitoring_spec import mark_baseline_verified

        _verified = True
        try:
            with db.get_connection() as _conn:
                _row = _conn.execute(
                    "SELECT condition_type, last_state_json "
                    "FROM monitoring_missions WHERE id=?",
                    (mission_id,)).fetchone()
            if _row is not None:
                _cond = _row["condition_type"] or ""
                if _cond in ("below_price", "price_drop", "daily_price",
                             "percent_discount", "price_below"):
                    _state = json.loads(_row["last_state_json"] or "{}") \
                        if _row["last_state_json"] else {}
                    if not isinstance(_state, dict) \
                            or _state.get("price") is None:
                        _verified = False
        except Exception:
            _verified = True
        if _verified:
            mark_baseline_verified(mission_id)
    except Exception:
        pass


def _cron_part(raw: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for chunk in raw.split(","):
        base, slash, step_text = chunk.partition("/")
        step = int(step_text) if slash and step_text.isdigit() else 1
        if slash and not step_text.isdigit() or step < 1:
            raise ValueError("unsupported cron step")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            pieces = base.split("-")
            if len(pieces) != 2 or not all(p.isdigit() for p in pieces):
                raise ValueError("invalid cron range")
            start, end = map(int, pieces)
        elif base.isdigit() and not slash:
            start = end = int(base)
        else:
            raise ValueError("invalid cron field")
        if start < low or end > high or start > end:
            raise ValueError("cron field out of range")
        values.update(range(start, end + 1, step))
    return values


def next_due_at(trigger: str, cron: str | None, interval: int, now: float) -> float | None:
    if trigger == "webhook":
        return None
    if trigger == "interval":
        if not 60 <= interval <= 604800:
            raise ValueError("interval must be between 60 seconds and 7 days")
        return now + interval
    if trigger != "cron" or not cron:
        raise ValueError("cron schedule requires five UTC fields")
    fields = cron.split()
    if len(fields) != 5:
        raise ValueError("cron schedule requires five UTC fields")
    minute, hour, day, month, weekday = (
        _cron_part(value, low, high) for value, low, high in zip(fields, (0, 0, 1, 1, 0), (59, 23, 31, 12, 7)))
    candidate = datetime.fromtimestamp(now, timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 24 * 60):
        cron_weekday = (candidate.weekday() + 1) % 7
        if (candidate.minute in minute and candidate.hour in hour and candidate.day in day
                and candidate.month in month and (cron_weekday in weekday or cron_weekday == 0 and 7 in weekday)):
            return candidate.timestamp()
        candidate += timedelta(minutes=1)
    raise ValueError("cron schedule has no occurrence in the next year")


def claim_due(now: float | None = None, limit: int = 5, db_path: str | None = None) -> list[dict]:
    current = time.time() if now is None else now
    db.init_db(db_path)
    ensure_stream_c_schema(db_path)
    claims: list[dict] = []
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Stream 5 (M10): quarantined missions are excluded — a slow
        # mission stops occupying claim slots until its quarantine
        # expires — and so are missions whose check is already
        # running in this process (the 10 s tick must not re-claim
        # a stuck mission and stack a second check behind the first).
        # The quarantined_until column may not exist on a DB whose
        # schema migration has not run yet; the filter degrades to
        # "no quarantine" instead of failing the whole claim.
        try:
            _cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(monitoring_missions)").fetchall()}
        except Exception:
            _cols = set()
        _quarantine_filter = (
            " AND (quarantined_until IS NULL OR quarantined_until<=?)"
            if "quarantined_until" in _cols else "")
        _qparams: list = [current]
        if _quarantine_filter:
            _qparams.append(current)
        rows = conn.execute("""SELECT * FROM monitoring_missions
            WHERE status='active' AND next_run_at IS NOT NULL AND next_run_at<=?"""
            + _quarantine_filter +
            """ ORDER BY next_run_at ASC LIMIT ?""", (*_qparams, limit)).fetchall()
        for row in rows:
            if row["id"] in _IN_FLIGHT_MISSIONS:
                continue
            next_at = next_due_at(row["trigger_type"], row["schedule_cron"], row["interval_seconds"], current)
            conn.execute("UPDATE monitoring_missions SET next_run_at=? WHERE id=?", (next_at, row["id"]))
            claims.append(dict(row))

        # Also claim due email intelligence missions (avoid duplicate claims if mirrored in monitoring_missions)
        rem_limit = max(0, limit - len(claims))
        claimed_ids = {c["id"] for c in claims}
        if rem_limit > 0:
            try:
                email_rows = conn.execute("""SELECT * FROM email_monitoring_missions
                    WHERE status='active' AND next_run_at IS NOT NULL AND next_run_at<=?
                    ORDER BY next_run_at ASC LIMIT ?""", (current, rem_limit)).fetchall()
                for erow in email_rows:
                    ed = dict(erow)
                    if ed["id"] in claimed_ids:
                        continue
                    freq = ed.get("frequency_seconds") or 300
                    next_at = current + freq
                    conn.execute("UPDATE email_monitoring_missions SET next_run_at=? WHERE id=?", (next_at, ed["id"]))
                    claims.append({
                        "id": ed["id"],
                        "target_url": f"email://{ed.get('account_email') or 'inbox'}",
                        "condition_type": "email_intelligence",
                        "conversation_id": ed.get("conversation_id"),
                        "frequency_seconds": freq,
                    })
            except Exception as exc:
                logger.error("Failed to claim email monitoring missions: %s", exc)
    return claims


async def execute_monitor(mission: dict, *, timeout_s: float | None = None,
                          cancel_token: Any = None) -> None:
    """Run one monitoring tick for *mission*.

    Stream 5 (B7/M10): *timeout_s* is the per-mission timeout —
    the check (HTTP + headless-browser fallback) is bounded by it,
    so one slow mission cannot occupy a slot forever; a timeout is
    recorded via :func:`_record_monitor_timeout` (quarantine after
    N consecutive timeouts), not as a failure strike. *cancel_token*
    (or the shared registry for the mission id) cancels the tick:
    a cancelled tick records nothing — no success, no failure, no
    event broadcast — and a late event that arrives after the cancel
    is discarded, never delivered. A cancelled tick is never
    reported as a successful check.
    """
    from .agentLoop import run_task
    from .cancellation import is_task_cancelled
    from .change_detector import evaluate_observation, broadcast_event
    target_url = mission["target_url"]
    mission_id = mission["id"]
    # The tick touches quarantine/failure columns; make sure they
    # exist even when this mission was never claimed through claim_due.
    ensure_stream_c_schema()

    def _cancelled() -> bool:
        if is_task_cancelled(mission_id):
            return True
        check = getattr(cancel_token, "is_cancelled", None)
        if callable(check):
            try:
                return bool(check())
            except Exception:
                return False
        return False

    if _cancelled():
        return

    if target_url.startswith("email://") or mission.get("condition_type") == "email_intelligence":
        from .email_intelligence import run_email_mission_tick
        try:
            await run_email_mission_tick(mission["id"])
        except asyncio.CancelledError:
            # Cancelled email tick: record nothing, deliver nothing.
            return
        except Exception as exc:
            if _cancelled():
                # A cancel that surfaced as an exception is still a
                # cancel, not a failure — never record it as one.
                return
            # Stream C (R-07): a broken email mission used to stay
            # 'active' forever — the exception only updated last_sync_at,
            # with no failure counting, no death event. Route it through
            # the same 5-strike rule as web watches (the mirrored
            # monitoring_missions row carries the same id).
            logger.warning("email monitor %s: tick failed: %s", mission["id"], exc)
            _status, death_event = _record_monitor_failure(mission["id"], str(exc))
            if death_event:
                from .change_detector import broadcast_event

                await broadcast_event(death_event)
            with db.get_connection() as conn:
                conn.execute("UPDATE email_monitoring_missions SET last_sync_at=? WHERE id=?", (time.time(), mission["id"]))
        return

    # Stream C (§7): a monitoring tick is background work and must
    # never use the user's live browser tab. The old code ran
    # run_task("Open {url} and observe…") whenever the extension was
    # connected — that navigates/focuses a tab in the user's Chrome
    # (ensureTabActive) and takes the global browser-action lock,
    # stalling interactive tasks. The tick now ALWAYS uses the
    # isolated observation path for http(s) URLs: plain HTTP first,
    # then headless Chromium in a fresh profile (check_monitor_http
    # → fetch_observation_with_browser_fallback), which sees the
    # rendered/JS content the HTTP fetch cannot, without touching
    # the user's browser at all. The extension path below is kept
    # only for non-http(s) targets (which have no isolated read).
    # A tick whose read fails is recorded honestly; when no browser
    # was available for a leg that needed one, the failure reason
    # names the Chrome requirement explicitly (browser_disconnected)
    # instead of a bare "unavailable".
    if target_url.startswith(("http://", "https://")):
        # Stream C (RC-LIVE-04): the fetch uses the ONE monitoring URL
        # gate (change_detector.validate_monitor_url) — the same gate
        # watch creation uses — so a URL the fetch accepts can always
        # be created, including the 127.0.0.1 fixture host.
        from .change_detector import validate_monitor_url
        from .monitor_check import check_monitor_http
        from .task_types import (
            TaskType,
            background_browser_decision,
            browser_requirement_text,
        )

        _decision = background_browser_decision(
            task_type=TaskType.OBSERVATION,
            active_user_task=hub.has_active_user_task(),
            extension_connected=hub.extension_ws is not None,
            chromium_available=True,  # the read itself reports when it is not
        )
        assert _decision.mode == "isolated"  # observations never use the user tab
        ok, reason = validate_monitor_url(target_url)
        if not ok:
            logger.warning("monitor %s: HTTP check refused (%s)", mission["id"], reason)
            # A DNS refusal is transient — the watch survives and
            # retries next tick. A structural refusal (private host,
            # bad scheme) ends it, with a recorded event.
            _status, death_event = _record_monitor_failure(
                mission["id"], reason or "URL refused",
                permanent=not _is_transient_refusal(reason),
            )
            if death_event:
                await broadcast_event(death_event)
            return
        try:
            # M10/B7: the isolated check is bounded per-mission AND
            # raced against cancellation. The to_thread call keeps
            # running in its worker thread past a timeout/cancel
            # (threads cannot be killed), but its result is discarded
            # here — it never broadcasts, never records success — and
            # the slot is freed at once, which is what ends the
            # head-of-line blocking. The cancel watcher polls the
            # shared registry too, so a cancel issued via the API
            # (loop cancel set) aborts the wait even when no token
            # object was passed in.
            async def _watch_cancel() -> bool:
                while True:
                    if _cancelled():
                        return True
                    await asyncio.sleep(0.05)

            _check_task = asyncio.ensure_future(
                asyncio.to_thread(check_monitor_http, mission["id"], target_url))
            _watch_task = asyncio.ensure_future(_watch_cancel())
            try:
                done, _pending = await asyncio.wait(
                    {_check_task, _watch_task},
                    timeout=timeout_s,
                    return_when=asyncio.FIRST_COMPLETED)
            finally:
                _watch_task.cancel()
            if _check_task in done:
                event = _check_task.result()
            elif _watch_task in done:
                # Cancelled mid-tick: abandon the check, record
                # nothing, deliver nothing.
                _check_task.cancel()
                return
            else:
                # Neither finished within timeout_s: the check is
                # too slow — abandon it and quarantine-count it.
                _check_task.cancel()
                raise asyncio.TimeoutError()
            if _cancelled():
                # Late result for a cancelled tick: discard, never
                # broadcast, never record as a successful check.
                return
            _record_monitor_success(mission["id"])
            if event:
                await broadcast_event(event)
        except asyncio.TimeoutError:
            logger.warning("monitor %s: check timed out after %ss", mission["id"], timeout_s)
            _record_monitor_timeout(mission["id"])
            return
        except asyncio.CancelledError:
            # Tick cancelled (mission cancel or loop shutdown):
            # record nothing — a cancelled tick is not a failure and
            # not a success, and no event is delivered for it.
            return
        except Exception as exc:
            logger.warning("monitor %s: HTTP check failed: %s", mission["id"], exc)
            _fail_reason = str(exc)
            try:
                from .browser_read import find_chromium

                _chromium = find_chromium()
            except Exception:
                _chromium = None
            if _chromium is None and hub.extension_ws is None:
                _fail_reason = (
                    f"{_fail_reason} [{browser_requirement_text()}]")
            _status, death_event = _record_monitor_failure(mission["id"], _fail_reason)
            if death_event:
                await broadcast_event(death_event)
        return

    record = hub.new_task(f"Open {target_url} and observe its public visible page text and price. Report only observed facts.",
                          chat_id=mission["conversation_id"])
    record.state = "planning"
    await hub.broadcast_progress(record)
    try:
        await run_task(record.task_id)
        if _cancelled() or is_task_cancelled(record.task_id):
            # Cancelled mid-step: discard the observation, never
            # evaluate or broadcast it as a tick result.
            return
        observation = record.last_observation
        if record.state != "completed" or not observation:
            raise RuntimeError("monitor observation was not verified")
        from urllib.parse import urlsplit
        observed_url = observation.get("url", "") if isinstance(observation, dict) else getattr(observation, "url", "")
        if urlsplit(observed_url).hostname != urlsplit(target_url).hostname:
            raise RuntimeError("monitor observed the wrong domain")
        text = observation.get("pageText", "") if isinstance(observation, dict) else getattr(observation, "page_text", "")
        interactive = observation.get("interactive", []) if isinstance(observation, dict) else getattr(observation, "interactive", [])
        names = [str(el.get("name", "") if isinstance(el, dict) else getattr(el, "name", "")) for el in interactive]
        # Phase 2 item 2.2 (S4-08): success is recorded AFTER the
        # observation is evaluated, so _record_monitor_success reads
        # the fresh stored state (with its price) when deciding
        # whether the baseline is verified — not the previous tick's.
        event = evaluate_observation(mission["id"], {"text": text, "elements": names}, task_id=record.task_id)
        _record_monitor_success(mission["id"])
        if event:
            await broadcast_event(event)
    except Exception as exc:
        _status, death_event = _record_monitor_failure(mission["id"], str(exc))
        if death_event:
            await broadcast_event(death_event)


async def _run_mission_guarded(mission: dict, stop: asyncio.Event) -> None:
    """Run one mission tick with M10 isolation (Stream 5).

    Marks the mission in-flight (so the next tick cannot re-claim
    it while this check runs), applies the per-mission timeout, and
    releases the slot on completion, timeout, or cancel. A timeout
    quarantines after N consecutive occurrences (see
    :func:`_record_monitor_timeout`); a cancel records nothing and
    delivers nothing; a loop-shutdown cancel propagates so the
    loop can exit.
    """
    mission_id = mission["id"]
    _IN_FLIGHT_MISSIONS.add(mission_id)
    try:
        from .cancellation import get_token, is_task_cancelled

        token = get_token(mission_id)
        await execute_monitor(
            mission, timeout_s=MONITOR_PER_MISSION_TIMEOUT_S,
            cancel_token=token)
    except asyncio.CancelledError:
        if stop.is_set():
            raise
        if is_task_cancelled(mission_id):
            return
        raise
    finally:
        _IN_FLIGHT_MISSIONS.discard(mission_id)


async def scheduler_loop(stop: asyncio.Event, tick_seconds: float = 10.0) -> None:
    running: set[asyncio.Task] = set()
    while not stop.is_set():
        # Stream C (R-02): the claim used to run unguarded — one
        # claim_due exception (DB locked/corrupt) propagated out of
        # the loop and ALL monitoring stopped silently for the rest of
        # the process. Mirror the scheduler loop: log and keep ticking.
        try:
            due = claim_due(limit=max(0, 5 - len(running)))
        except Exception as exc:  # noqa: BLE001 — the loop must survive a bad claim
            logger.warning("monitoring tick failed: %s", exc)
            due = []
        for mission in due:
            # M10: each mission runs guarded — its own timeout and
            # in-flight mark — instead of a bare execute_monitor
            # task that could occupy a slot indefinitely.
            task = asyncio.create_task(_run_mission_guarded(mission, stop))
            running.add(task)
            task.add_done_callback(running.discard)
        try:
            await asyncio.wait_for(stop.wait(), timeout=tick_seconds)
        except asyncio.TimeoutError:
            pass
    if running:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


@asynccontextmanager
async def monitoring_lifespan(_app):
    stop = asyncio.Event()
    task = asyncio.create_task(scheduler_loop(stop))
    try:
        yield
    finally:
        stop.set()
        await task
