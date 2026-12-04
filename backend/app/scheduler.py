"""Lightweight scheduled tasks (Task 9).

An in-process, SQLite-backed scheduler: a job is an instruction plus
a human schedule (``"every 6h"``, ``"every 30m"``, ``"daily 09:00"``
UTC, or a 5-field cron). A background runner thread claims due jobs
and creates real tasks from them.

Honest limits, stated in code and docs:

* The runner is in-process. A backend restart loses nothing (jobs and
  ``next_run_at`` live in SQLite) but a job due during downtime runs
  late on the next tick, and two backend processes would double-claim
  (``BEGIN IMMEDIATE`` only serialises within one process). A real
  deployment should use the OS scheduler instead — see
  docs/MEMORY_LONG_HORIZON.md.
* A scheduled run is a normal task: it goes through the SAME gates as
  an interactive task — domain allow-list, confirmation gate,
  takeover, payment limits. A scheduled job can never silently buy,
  log in, or exfiltrate; it halts for the operator like any task.
  Scheduled jobs therefore always run with ``background=True`` and
  the operator's configured allow-list.
* Under pytest the lifespan does not start the loop (tests drive
  ``claim_due_jobs`` / ``execute_job`` directly).

Stream B (2026-11-27): the lifecycle is now closed. The schedule
definition (``schedule`` / ``schedule_kind`` / ``cron`` /
``interval_seconds``) is stored separately from the objective being
executed (``objective`` = the operator's wording, ``instruction`` =
the concrete executable instruction — see
:func:`concretise_schedule_instruction`). Every run records its
start (``execution_started_at``), completion
(``execution_completed_at``), outcome, error, a short run summary
and the artifacts it produced (``last_artifacts`` JSON) on the job
row, and posts a completion or failure notification to the outbox
(+ live WS broadcast; the missed-event pull delivers it after a
reconnect). ``start_job`` attaches the same finalizer to run-now
runs, so run-now is no longer a silent path. A restart runs
:func:`recover_interrupted_runs` before the loop starts: a run that
was in flight when the backend died is recorded as failed with the
cause (a claimed one-off job is re-queued to run on the next tick
instead of being lost).
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import re
import time
import uuid
from typing import Any, Optional

from . import config, db
from . import secrets as secrets_store
from .hub import hub

logger = logging.getLogger("navigator.scheduler")

_EVERY_RE = re.compile(r"^every\s+(\d+)\s*([mhd])$", re.IGNORECASE)
_DAILY_RE = re.compile(r"^daily\s+(\d{1,2}):(\d{2})$", re.IGNORECASE)
# Stream C: one-off schedules from NL ("in 2 minutes", "once in 2 hours").
# A once job runs a single time and never repeats.
_ONCE_RE = re.compile(r"^(?:once\s+)?in\s+(\d+)\s*(minutes?|mins?|hours?|hrs?)$", re.IGNORECASE)

# Stream C (R-06): how long a scheduled run may sit waiting for the
# operator (awaiting_confirmation / awaiting_takeover) before the run
# times out, records a blocked outcome, and notifies. Default 10
# minutes; override with PRIVAGENT_SCHEDULED_CONFIRM_TIMEOUT_S (the
# demo/test sets it small).
import os as _os

SCHEDULED_CONFIRM_TIMEOUT_S = float(_os.getenv("PRIVAGENT_SCHEDULED_CONFIRM_TIMEOUT_S", "600"))


# ---------------------------------------------------------------------------
# Stream B: scheduler lifecycle schema + instruction concretisation
# ---------------------------------------------------------------------------

# Columns added idempotently by _ensure_scheduler_schema (PRAGMA check +
# ALTER TABLE, same pattern as monitoring_scheduler.ensure_stream_c_schema).
# They live here — not in monitoring_scheduler — so the scheduler owns its
# own lifecycle columns and a DB created by either path converges.
_SCHEDULER_COLUMNS: list[tuple[str, str]] = [
    ("objective", "TEXT"),              # operator's wording; instruction is the executable form
    ("execution_started_at", "REAL"),   # run start (UTC epoch)
    ("execution_completed_at", "REAL"), # run completion (UTC epoch)
    ("last_artifacts", "TEXT"),         # JSON list of {artifact_id, filename, file_format, filepath, file_size_bytes}
    ("last_run_summary", "TEXT"),       # one-line human summary of the last run
    ("run_condition", "TEXT"),          # JSON condition; null/{} means "always run"
    # Stream A: the chat that created the job (see db.py). Runs post
    # back into this chat only; NULL = origin unknown.
    ("conversation_id", "TEXT"),
    # Stream C: the task type of the job's payload, decided ONCE at
    # creation from the structured objective (see app.task_types).
    # execute_job uses the stored value; pre-fix rows (NULL) derive
    # it deterministically with the same function. Without this the
    # run re-derived the type from raw text and a monitoring payload
    # could execute as a research mission (the live PPTX bug).
    ("task_type", "TEXT"),
]
_SCHEMA_DONE: set[str | None] = set()


def _ensure_scheduler_schema(db_path: str | None = None) -> None:
    """Add the Stream B lifecycle columns if the DB lacks them.

    The done-cache is keyed by the RESOLVED path (``db._get_db_path``),
    not the passed argument: callers usually pass None and the real
    path comes from PRIVAGENT_DB_PATH, which tests re-point per test —
    keying on None would migrate the first DB and silently skip the
    next one (the INSERT would then fail with "no column named
    objective").
    """
    resolved = db._get_db_path(db_path)
    if resolved in _SCHEMA_DONE:
        return
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        try:
            existing = {r[1] for r in conn.execute("PRAGMA table_info(scheduled_jobs)").fetchall()}
        except Exception:
            _SCHEMA_DONE.add(resolved)
            return
        for name, decl in _SCHEDULER_COLUMNS:
            if name not in existing:
                conn.execute(f"ALTER TABLE scheduled_jobs ADD COLUMN {name} {decl}")
        # Stream A migration: backfill conversation_id where the job's
        # target is a known watch URL — the watch's chat created the
        # job. Anything unmatched stays NULL (unknown origin) and is
        # never guessed; those runs notify without a chat post.
        if "conversation_id" not in existing:
            try:
                conn.execute(
                    "UPDATE scheduled_jobs SET conversation_id = ("
                    " SELECT m.conversation_id FROM monitoring_missions m"
                    " WHERE m.conversation_id IS NOT NULL AND m.conversation_id != ''"
                    " AND (instr(scheduled_jobs.instruction, m.target_url) > 0"
                    " OR instr(COALESCE(scheduled_jobs.objective, ''), m.target_url) > 0)"
                    " LIMIT 1) WHERE conversation_id IS NULL"
                )
                conn.commit()
            except Exception:
                pass
    _SCHEMA_DONE.add(resolved)


# A scheduled run has no operator present to answer questions, so the
# instruction it executes must be self-contained. Vague NL wordings
# ("give me a summary", "check my stuff") used to re-enter the
# conversational path at run time and come back as a clarifying
# question instead of a result (DEMO2 §Task 7b). Concretisation is
# deterministic and pattern-based — never model-generated — and runs at
# creation/edit time, never at run time.
_RUN_TIME_RULE = (
    " Execute this directly at run time. Do not ask clarifying questions;"
    " if some information is missing, state what is missing and complete"
    " as much as possible."
)
_SUMMARY_OF_RE = re.compile(
    r"\b(?:give|send|show|provide|make|prepare|create)\b.{0,40}?\b"
    r"(?:summary|summar(?:y|ise|ize)|digest|round[- ]?up)\b.{0,80}?\b"
    r"(?:of|for)\b.{0,40}?\b(?:my\s+)?(watches|jobs|missions|tasks|alerts|monitors)\b",
    re.IGNORECASE,
)


def concretise_schedule_instruction(instruction: str) -> tuple[str, str]:
    """Split a schedule's objective from its executable instruction.

    Returns ``(objective, executable_instruction)``. ``objective`` is
    the operator's wording verbatim; ``executable_instruction`` is the
    concrete instruction the run executes. A vague summary wording is
    rewritten to the deterministic summary operation (list watches
    with latest observations + jobs with statuses and last outcomes);
    every other instruction keeps its wording and gains the run-time
    rule that it must execute without asking questions.
    """
    objective = (instruction or "").strip()
    executable = objective
    if _SUMMARY_OF_RE.search(objective):
        executable = (
            "List my watches with their latest observations and list my scheduled jobs "
            "with their statuses and last outcomes, and present it as a short daily summary. "
            "Do not ask clarifying questions; if there are no watches or jobs, say so explicitly."
        )
    if "do not ask clarifying questions" not in executable.lower():
        executable = executable + _RUN_TIME_RULE
    return objective, executable


# Supported run conditions (``run_condition`` JSON on the job row).
# A condition is evaluated in execute_job before the run starts; when
# it is not met the run is skipped, the skip is recorded on the job
# row (outcome 'completed' + summary), and the next run proceeds on
# schedule. Unknown kinds fail closed: the run is recorded 'failed'
# with the cause instead of running unconditionally.
#   {"kind": "always"}                              — default, run
#   {"kind": "has_active_watches"}                  — run only if >=1 active watch exists
#   {"kind": "unread_events_at_least", "value": N}  — run only if >=N unread events exist
def evaluate_run_condition(condition: Any, *, db_path: str | None = None) -> tuple[bool, str]:
    """Return (may_run, reason). ``condition`` is the stored JSON value
    (dict, JSON string, or None)."""
    if condition is None or condition == "" or condition == {}:
        return True, "no condition"
    if isinstance(condition, str):
        try:
            condition = json.loads(condition)
        except (json.JSONDecodeError, TypeError):
            return False, f"run condition is not valid JSON: {condition!r}"
    if not isinstance(condition, dict):
        return False, f"run condition must be an object, got {type(condition).__name__}"
    kind = str(condition.get("kind") or "always")
    db.init_db(db_path)
    if kind == "always":
        return True, "condition 'always' met"
    if kind == "has_active_watches":
        with db.get_connection(db_path) as conn:
            try:
                n = conn.execute(
                    "SELECT COUNT(*) FROM monitoring_missions WHERE status='active'"
                ).fetchone()[0]
            except Exception:
                n = 0
        return (n > 0), f"active watches: {n}"
    if kind == "unread_events_at_least":
        try:
            need = int(condition.get("value", 1))
        except (TypeError, ValueError):
            return False, "run condition 'unread_events_at_least' needs an integer 'value'"
        from .monitoring_scheduler import count_unread_events

        n = count_unread_events(db_path=db_path)
        return (n >= need), f"unread events: {n} (need >= {need})"
    return False, f"unknown run condition kind: {kind!r}"


def parse_schedule(schedule: str) -> dict[str, Any]:
    """Parse a human schedule into the stored form.

    Returns ``{"schedule_kind", "cron", "interval_seconds"}``.
    Raises ValueError on anything unsupported — a job that cannot be
    parsed must never be created silently."""
    raw = (schedule or "").strip()
    match = _ONCE_RE.fullmatch(raw)
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        seconds = amount * 3600 if unit.startswith(("hour", "hr")) else amount * 60
        if not 60 <= seconds <= 7 * 86400:
            raise ValueError("one-off delay must be between 1 minute and 7 days")
        return {"schedule_kind": "once", "cron": None, "interval_seconds": seconds}
    match = _EVERY_RE.fullmatch(raw)
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        seconds = amount * {"m": 60, "h": 3600, "d": 86400}[unit]
        if not 60 <= seconds <= 7 * 86400:
            raise ValueError("interval must be between 1 minute and 7 days")
        return {"schedule_kind": "interval", "cron": None, "interval_seconds": seconds}
    match = _DAILY_RE.fullmatch(raw)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour > 23 or minute > 59:
            raise ValueError("daily time must be HH:MM in 24-hour UTC")
        return {"schedule_kind": "cron", "cron": f"{minute} {hour} * * *", "interval_seconds": None}
    # A raw 5-field cron is accepted as-is (validated by next_due_at).
    if len(raw.split()) == 5:
        from .monitoring_scheduler import next_due_at

        next_due_at("cron", raw, 0, time.time())  # raises on invalid cron
        return {"schedule_kind": "cron", "cron": raw, "interval_seconds": None}
    raise ValueError(
        "unsupported schedule: use 'in 5 minutes' (once), 'every 30m' / 'every 6h' / 'every 1d', "
        "'daily 09:00' (UTC), or a 5-field cron"
    )


def _next_run(parsed: dict[str, Any], now: float, *, initial: bool = False) -> float | None:
    from .monitoring_scheduler import next_due_at

    if parsed["schedule_kind"] == "once":
        # A one-off job runs once: at creation its next run is
        # now + delay; after the claim, next_run_at becomes None so
        # it is never claimed again.
        return now + int(parsed["interval_seconds"]) if initial else None
    if parsed["schedule_kind"] == "interval":
        return now + int(parsed["interval_seconds"])
    return next_due_at("cron", parsed["cron"], 0, now)


def _row_to_job(row: Any) -> dict[str, Any]:
    d = dict(row)
    try:
        d["allowed_domains"] = json.loads(d.get("allowed_domains") or "[]")
    except (json.JSONDecodeError, TypeError):
        d["allowed_domains"] = []
    d["long_horizon"] = bool(d.get("long_horizon"))
    # Stream A: pre-migration rows have no conversation_id column.
    d["conversation_id"] = d.get("conversation_id") or None
    # Stream B: objective / condition / artifacts are stored as
    # text; surface them parsed, defaulting to the executable
    # instruction / no condition / no artifacts on old rows.
    d["objective"] = d.get("objective") or d.get("instruction")
    # Stream C: pre-migration rows have no task_type column value.
    d["task_type"] = d.get("task_type") or None
    try:
        d["run_condition"] = json.loads(d.get("run_condition") or "null")
    except (json.JSONDecodeError, TypeError):
        d["run_condition"] = None
    try:
        d["last_artifacts"] = json.loads(d.get("last_artifacts") or "[]")
    except (json.JSONDecodeError, TypeError):
        d["last_artifacts"] = []
    return d


def _classify_job_task_type(instruction: str, objective_text: str | None) -> str | None:
    """Decide a job payload's task type once, at creation time.

    The schedule clause is stripped first (the payload is "check the
    price of X", not "check the price of X every 30 minutes" — the
    cadence is the job's schedule, not part of what it does), then
    the structured objective is built and routed through the single
    routing table (``app.task_types.classify_task_type``) in the
    ``"scheduled"`` execution context, where a monitor objective is
    an OBSERVATION, not a watch creation. Returns the TaskType value
    (e.g. ``"observation"``) or None when no usable classification
    exists — the run then falls back to the legacy ``run_task`` path,
    exactly as before.
    """
    try:
        from .objective import _strip_schedule_clause, build_objective
        from .task_types import classify_task_type

        payload = _strip_schedule_clause(objective_text or instruction or "")
        obj = build_objective(payload or instruction or "")
        decision = classify_task_type(
            obj, text=payload or instruction or "",
            execution_context="scheduled")
        return decision.task_type.value
    except Exception:
        return None


def create_job(
    instruction: str,
    schedule: str,
    *,
    allowed_domains: Optional[list[str]] = None,
    long_horizon: bool = False,
    objective: Optional[str] = None,
    task_type: Optional[str] = None,
    run_condition: Optional[dict[str, Any]] = None,
    # Stream A: the chat the job was created from. Threaded from
    # POST /api/chat/{id}/message via the agent loop (record.chat_id);
    # the run's completion is posted back into this chat only.
    conversation_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Create a scheduled job.

    Stream B: the stored ``instruction`` is the CONCRETE executable
    instruction (see :func:`concretise_schedule_instruction`); the
    operator's wording is kept separately as ``objective`` so the
    schedule definition and the objective stay distinguishable.
    ``run_condition`` (optional dict, see :func:`evaluate_run_condition`)
    makes the job conditional.
    """
    instruction = (instruction or "").strip()
    if not instruction or len(instruction) > config.MAX_INSTRUCTION_CHARS:
        raise ValueError("instruction must be 1-8000 characters")
    # REVIEW (Task 9 audit): a non-string entry (e.g. a number from a
    # hand-built JSON body) used to reach the DB and only fail later
    # inside effective_allowlist when the job ran — the job would then
    # never execute, silently. Reject it at creation.
    if allowed_domains is not None and (
        not isinstance(allowed_domains, list)
        or any(not isinstance(d, str) or not d.strip() for d in allowed_domains)
    ):
        raise ValueError("allowed_domains must be a list of non-empty domain strings")
    if run_condition is not None and not isinstance(run_condition, dict):
        raise ValueError("run_condition must be an object")
    parsed = parse_schedule(schedule)
    objective_text, executable = concretise_schedule_instruction(instruction)
    if objective is not None and str(objective).strip():
        objective_text = str(objective).strip()
    # Stream C: persist the payload's task type, decided now (see
    # _classify_job_task_type). An explicit caller-supplied value
    # wins; otherwise derive it. A None here means "unclassifiable"
    # and the run uses the legacy run_task path.
    if task_type is None:
        task_type = _classify_job_task_type(instruction, objective_text)
    now = time.time()
    job_id = uuid.uuid4().hex
    db.init_db(db_path)
    from .monitoring_scheduler import ensure_stream_c_schema

    ensure_stream_c_schema(db_path)
    _ensure_scheduler_schema(db_path)
    with db.get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO scheduled_jobs(id, instruction, objective, schedule, schedule_kind, cron, interval_seconds,"
            " status, next_run_at, created_at, updated_at, allowed_domains, long_horizon, run_condition, conversation_id, task_type)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id, executable, objective_text, schedule.strip(), parsed["schedule_kind"], parsed["cron"],
                parsed["interval_seconds"], "active", _next_run(parsed, now, initial=True), now, now,
                json.dumps(list(allowed_domains) if allowed_domains is not None else list(config.ALLOWED_DOMAINS)),
                1 if long_horizon else 0,
                json.dumps(run_condition) if run_condition is not None else None,
                (conversation_id or None),
                task_type,
            ),
        )
        conn.commit()
    return get_job(job_id, db_path=db_path) or {"id": job_id}


def get_job(job_id: str, *, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row else None


def list_jobs(*, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM scheduled_jobs ORDER BY created_at DESC").fetchall()
    return [_row_to_job(row) for row in rows]


def delete_job(job_id: str, *, db_path: Optional[str] = None) -> bool:
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        return conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,)).rowcount > 0


def set_job_status(job_id: str, status: str, *, db_path: Optional[str] = None) -> bool:
    # Stream C: 'cancelled' is a terminal job state (contract §6
    # vocabulary). A cancelled job is never claimed again; use
    # delete_job only when the row itself should disappear.
    if status not in {"active", "paused", "cancelled"}:
        raise ValueError("status must be 'active', 'paused' or 'cancelled'")
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE scheduled_jobs SET status = ?, updated_at = ? WHERE id = ?",
            (status, time.time(), job_id),
        )
        conn.commit()
        return cur.rowcount > 0


def update_job(job_id: str, *, instruction: str | None = None, schedule: str | None = None,
               run_condition: dict[str, Any] | None = None,
               db_path: Optional[str] = None) -> dict[str, Any] | None:
    """Edit a job's instruction and/or schedule (Stream C, task 6).

    A new schedule re-parses and recomputes next_run_at from now; a
    paused job keeps its paused status. Raises ValueError on a bad
    schedule or an empty instruction. Returns the updated job, or
    None when the job does not exist.

    Stream B: a new instruction is concretised like at creation
    (objective kept verbatim, instruction stored executable); a new
    run_condition replaces the old one.
    """
    db.init_db(db_path)
    _ensure_scheduler_schema(db_path)
    job = get_job(job_id, db_path=db_path)
    if job is None:
        return None
    if instruction is None:
        new_objective, new_instruction = job.get("objective"), job["instruction"]
    else:
        new_objective, new_instruction = concretise_schedule_instruction(instruction)
    if not new_instruction or len(new_instruction) > config.MAX_INSTRUCTION_CHARS:
        raise ValueError("instruction must be 1-8000 characters")
    if run_condition is not None and not isinstance(run_condition, dict):
        raise ValueError("run_condition must be an object")
    sets: list[str] = ["instruction = ?", "objective = ?", "updated_at = ?"]
    params: list[Any] = [new_instruction, new_objective, time.time()]
    if instruction is not None:
        # Stream C: a new payload is a new task type — re-derive it
        # instead of keeping the old row's type.
        sets.append("task_type = ?")
        params.append(_classify_job_task_type(new_instruction, new_objective))
    if schedule is not None:
        parsed = parse_schedule(schedule)
        sets += ["schedule = ?", "schedule_kind = ?", "cron = ?", "interval_seconds = ?",
                 "next_run_at = ?"]
        params += [schedule.strip(), parsed["schedule_kind"], parsed["cron"],
                   parsed["interval_seconds"], _next_run(parsed, time.time(), initial=True)]
    if run_condition is not None:
        sets += ["run_condition = ?"]
        params += [json.dumps(run_condition)]
    params.append(job_id)
    with db.get_connection(db_path) as conn:
        conn.execute(
            f"UPDATE scheduled_jobs SET {', '.join(sets)} WHERE id = ?",
            params,
        )
        conn.commit()
    return get_job(job_id, db_path=db_path)


def record_job_start(job_id: str, task_id: str, *, db_path: Optional[str] = None) -> None:
    """Record a run's start on the job row (Stream B).

    Sets ``execution_started_at`` / ``last_run_at`` / ``last_task_id``.
    The completion side is :func:`record_job_outcome`; together they
    separate "the job ran" from "the job finished, with this outcome".
    """
    from .monitoring_scheduler import ensure_stream_c_schema

    db.init_db(db_path)
    ensure_stream_c_schema(db_path)
    _ensure_scheduler_schema(db_path)
    now = time.time()
    with db.get_connection(db_path) as conn:
        conn.execute(
            "UPDATE scheduled_jobs SET execution_started_at=?, last_run_at=?,"
            " last_task_id=?, updated_at=? WHERE id=?",
            (now, now, task_id, now, job_id),
        )
        conn.commit()


def record_job_outcome(job_id: str, outcome: str, error: str | None = None,
                       *, artifacts: list[dict[str, Any]] | None = None,
                       summary: str | None = None,
                       db_path: Optional[str] = None) -> None:
    """Record a run's outcome on the job row (Stream C, R-06).

    outcome is one of: completed | failed | cancelled | blocked.
    'blocked' means the run timed out waiting for the operator
    (awaiting_confirmation / awaiting_takeover). The row's `status`
    stays the job's enabled state (active/paused/cancelled) — the
    outcome is what the LAST run did.

    Stream B: also records ``execution_completed_at``, the generated
    artifacts (``last_artifacts`` JSON) and a one-line run summary, so
    the job row alone answers "did it run, what happened, what did it
    produce".
    """
    from .monitoring_scheduler import ensure_stream_c_schema

    db.init_db(db_path)
    ensure_stream_c_schema(db_path)
    _ensure_scheduler_schema(db_path)
    now = time.time()
    with db.get_connection(db_path) as conn:
        try:
            conn.execute(
                "UPDATE scheduled_jobs SET last_outcome=?, last_error=?,"
                " last_run_outcome_at=?, last_run_at=?, execution_completed_at=?,"
                " last_artifacts=?, last_run_summary=?, updated_at=? WHERE id=?",
                (outcome, error, now, now, now,
                 json.dumps(artifacts or []), summary, now, job_id),
            )
        except Exception:
            # A DB without the outcome columns (pre-migration) still
            # records the run time.
            conn.execute(
                "UPDATE scheduled_jobs SET last_run_at=?, updated_at=? WHERE id=?",
                (now, now, job_id),
            )
        conn.commit()


async def _watch_stalled_run(job_id: str, task_id: str, timeout_s: float,
                             *, db_path: Optional[str] = None) -> bool:
    """Watch one scheduled run for an operator stall (Stream C, R-06).

    Polls the task record every 2 s. If it sits in
    awaiting_confirmation / awaiting_takeover for longer than
    timeout_s, the run is timed out: the task is cancelled (mirroring
    POST /api/task/{id}/cancel — wake the gates, clear the takeover),
    the job row records outcome 'blocked' with the cause, and a
    notification goes to the outbox + live WS clients. The job itself
    stays active and runs again at its next scheduled time — the
    timeout ends the RUN, not the job. Never stalls silently forever.
    Returns True when it timed out a stall, False when the run reached
    a terminal state on its own.
    """
    from .monitoring_scheduler import broadcast_outbox_notification, post_outbox_notification
    from .hub import TERMINAL_STATES

    waited = 0.0
    poll_s = 2.0
    while True:
        await asyncio.sleep(poll_s)
        record = hub.tasks.get(task_id)
        if record is None or record.state in TERMINAL_STATES:
            return False
        if record.state in ("awaiting_confirmation", "awaiting_takeover"):
            waited += poll_s
            if waited >= timeout_s:
                state = record.state
                reason = (
                    f"Scheduled run waited {int(waited)}s for the operator "
                    f"({state}) and timed out — no confirmation/takeover answer arrived."
                )
                try:
                    from .agentLoop import request_cancel

                    request_cancel(task_id)
                except Exception:
                    pass
                record.cancelled = True
                record.state = "cancelled"
                record.pending_confirmation = None
                record.confirm_decision = False
                record.confirm_event.set()
                record.takeover = None
                record.takeover_decision = False
                record.takeover_event.set()
                record.message = reason
                _mark_finalized(task_id)
                record_job_outcome(job_id, "blocked", reason, db_path=db_path)
                _job = get_job(job_id, db_path=db_path) or {}
                note_id = post_outbox_notification(
                    "scheduled_blocked", job_id,
                    "Scheduled job blocked",
                    build_short_notification(_job, "blocked", record, []),
                    diff_data={"task_id": task_id, "state": state},
                    conversation_id=_job.get("conversation_id"),
                    db_path=db_path,
                )
                try:
                    await broadcast_outbox_notification(note_id, db_path=db_path)
                except Exception:
                    pass
                logger.warning("scheduled job %s blocked: %s", job_id, reason)
                return True
        else:
            waited = 0.0


# ---------------------------------------------------------------------------
# Stream B: run finalization — one place records a run's outcome AND
# notifies, for BOTH the scheduler loop and run-now.
#
# DEMO2 §Task 7b: run-now called start_job directly, so the run
# produced a summary message on the background task and nothing else —
# the job row kept last_outcome null and no notification existed.
# The finalizer below is attached to every run task (see start_job)
# and is also awaited by execute_job, so every path that starts a run
# ends with a recorded outcome + an outbox notification (+ WS
# broadcast; the missed-event pull is the durable channel for a
# closed frontend). The _finalized set dedupes: whichever path runs
# first wins, the other is a no-op — so a run notifies exactly once.
# ---------------------------------------------------------------------------

_finalized_runs: set[str] = set()


def _mark_finalized(task_id: str) -> None:
    _finalized_runs.add(task_id)
    if len(_finalized_runs) > 5000:  # bounded; task ids are unique
        _finalized_runs.clear()


def _collect_run_artifacts(task_id: str, *, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    try:
        rows = db.list_task_artifacts(task_id, db_path=db_path)
    except Exception:
        return []
    return [
        {
            "artifact_id": r.get("artifact_id"),
            "filename": r.get("filename"),
            "file_format": r.get("file_format"),
            "filepath": r.get("filepath"),
            "file_size_bytes": r.get("file_size_bytes"),
        }
        for r in rows
    ]


def _run_summary_for(outcome: str, record: Any, artifacts: list[dict[str, Any]]) -> str:
    # Stream A: the agent's own message IS the answer. An artifact
    # filename must never substitute for it (live bug: the Flipkart
    # Onida AC runs reported only "check_for_this_...pptx"). The
    # message comes first; artifacts are appended as a download
    # reference, never a replacement.
    if outcome == "completed":
        msg = (record.message or "").strip().replace("\n", " ")[:200] if record is not None else ""
        msg = _clean_urls_in_text(msg)
        if artifacts:
            names = ", ".join(a["filename"] for a in artifacts[:3])
            extra = f" (+{len(artifacts) - 3} more)" if len(artifacts) > 3 else ""
            if msg:
                return f"Completed. {msg} [Artifacts: {names}{extra}]"
            return f"Completed; produced {len(artifacts)} artifact(s): {names}{extra}."
        return f"Completed. {msg}" if msg else "Completed."
    if outcome == "cancelled":
        return "Run cancelled."
    if outcome == "blocked":
        return "Run blocked waiting for the operator."
    err = (record.message or "").strip().replace("\n", " ")[:200] if record is not None else ""
    return f"Failed. {_clean_urls_in_text(err)}" if err else "Failed."


# ---------------------------------------------------------------------------
# Stream A: short human notification format + no-change suppression.
#
# A scheduled run's notification is a one-line human message, not a
# dump of the job definition: product name from the objective (never
# the URL, never an artifact filename), hostname only, current vs
# previous price + % change, one clean link with tracking params
# stripped. A run that finds no alert-worthy change notifies NOBODY:
# it is recorded on the job row + as a quiet outbox row (visible in
# the Activity feed) and nothing is posted to chat.
# ---------------------------------------------------------------------------

_PRICE_RE = re.compile(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_TRACKING_PARAMS = {
    "pid", "lid", "otracker", "iid", "ssid", "affid", "affextparam1",
    "affextparam2", "fbclid", "gclid", "gclsrc", "msclkid", "mcid",
    "yclid", "dclid", "vero_id", "vero_conv", "_ga", "ref", "tag",
    "ascsubtag", "smid", "cmpid", "cid",
}
_NO_CHANGE_RE = re.compile(
    r"\b(no change|unchanged|no price change|price (has |is )?not changed"
    r"|nothing changed|no (alert|update)|still the same)\b", re.IGNORECASE)
_CHANGE_WORDS = ("dropped", "increased", "went up", "went down",
                 "changed to", "price drop", "price rise", "alert")


def _extract_prices(text: str) -> list[int]:
    """₹ amounts in a message, as integer rupees (first = current)."""
    prices: list[int] = []
    for m in _PRICE_RE.finditer(text or ""):
        try:
            prices.append(int(round(float(m.group(1).replace(",", "")))))
        except ValueError:
            continue
    return prices


def _clean_tracking_url(url: str) -> str:
    """Strip tracking params (?pid, ?lid, ?otracker, ?iid, ?ssid,
    utm_*, fbclid, gclid, ...) — the link stays usable, the tracker
    goes. A URL with no query survives unchanged."""
    from urllib.parse import parse_qsl, urlsplit, urlunsplit, urlencode

    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(kept), parts.fragment))


def _first_url(*texts: str) -> str | None:
    for text in texts:
        if not text:
            continue
        m = _URL_RE.search(text)
        if m:
            return m.group(0).rstrip(").,")
    return None


def _product_title(objective: str, instruction: str) -> str:
    """Human product/task name from the operator's wording — never a
    URL, never an artifact filename. Schedule clauses, the site
    preposition ("on Flipkart", "from Amazon") and leading verbs are
    stripped; the remainder is capped at 80 chars."""
    text = (objective or instruction or "").strip()
    text = _URL_RE.sub(" ", text)
    text = re.sub(r"\b(every\s+\d+\s*(m|h|d|minutes?|hours?|days?)"
                  r"|daily\s+at\s+\d{1,2}:\d{2}|\bdaily\b|\bevery day\b"
                  r"|in\s+\d+\s*(minutes?|hours?|days?)"
                  r"|once\s+in\s+\d+\s*(minutes?|hours?|days?))\b",
                  " ", text, flags=re.IGNORECASE)
    text = re.sub(r"^(check|monitor|track|watch|look at|give me|send me|show me)\b"
                  r"\s+(the\s+)?(price\s+of\s+|price\s+for\s+)?", "",
                  text, flags=re.IGNORECASE)
    # "Onida 1.5 Ton AC on Flipkart" -> "Onida 1.5 Ton AC": drop a
    # site preposition + site name, but ONLY for a known store or a
    # hostname-like token — a generic strip would mangle titles like
    # "Flights from Delhi to Mumbai".
    _STORES = ("flipkart", "amazon", "myntra", "ajio", "snapdeal",
               "ebay", "walmart", "bestbuy", "target", "croma",
               "reliancedigital", "tatacliq", "nykaa", "meesho")
    for store in _STORES:
        text = re.sub(r"\s+\b(on|from|at|via)\s+" + store + r"\b",
                      " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+\b(on|from|at|via)\s+[\w-]+\.[\w.-]+", " ", text)
    # A URL stripped from "... on <url>" leaves a dangling
    # preposition ("Logitech MX Master 3S on") — drop it.
    text = re.sub(r"\s+\b(on|from|at|via)\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip(" .—-")
    return text[:80] or "Scheduled job"


def _clean_urls_in_text(text: str) -> str:
    """Replace every URL in free text with its tracking-stripped
    form, so no notification/chat string ever carries ?pid/utm_*
    params the agent pasted into its message."""
    return _URL_RE.sub(lambda m: _clean_tracking_url(m.group(0).rstrip(").,")), text or "")


def _previous_run_price(job_id: str, *, db_path: Optional[str] = None) -> int | None:
    """Current price recorded by the job's most recent run, if any
    (stored in the last outbox row's diff_data). None = no baseline
    yet — the next run notifies so a baseline exists."""
    try:
        with db.get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT diff_data FROM notification_outbox WHERE ref_id=? "
                "AND kind LIKE 'scheduled%' ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    try:
        price = json.loads(row["diff_data"] or "{}").get("price")
        return int(price) if price is not None else None
    except (ValueError, TypeError):
        return None


def _is_no_change_run(outcome: str, message: str, prev_price: int | None,
                      cur_prices: list[int], obs_status: str | None = None,
                      obs_hash: str | None = None,
                      prev_hash: str | None = None) -> bool:
    """True when a completed run found nothing alert-worthy: the
    message says so explicitly, or the observed price equals the
    previous run's price with no change language. Failed/blocked/
    cancelled runs are always alert-worthy; a first run (no previous
    price) always notifies so a baseline is established.

    S7-3: the observation's own status decides first — a run the
    change evaluator scored ``unchanged`` is silent (for a
    change-only job this is the second-run silence), and a run
    scored ``changed`` always notifies.

    Phase 2 item 2.10 (E3 / A-12): a non-price run whose
    observation hash equals the previous run's hash is quiet too —
    the same text observed twice is no change even when the
    evaluator never scored it ``unchanged`` (e.g. a condition-less
    check). A price move vetoes the hash rule: identical text with
    a changed price still notifies.
    """
    if outcome != "completed":
        return False
    if obs_status == "unchanged":
        return True
    if obs_status == "changed":
        return False
    low = (message or "").lower()
    if any(w in low for w in _CHANGE_WORDS):
        return False
    if _NO_CHANGE_RE.search(message or ""):
        return True
    if obs_hash is not None and prev_hash is not None:
        if prev_price is not None and cur_prices \
                and cur_prices[0] != prev_price:
            return False
        if obs_hash == prev_hash:
            return True
    if prev_price is not None and cur_prices and cur_prices[0] == prev_price:
        return True
    return False


def build_short_notification(job: dict[str, Any], outcome: str, record: Any,
                             artifacts: list[dict[str, Any]],
                             prev_price: int | None = None, *,
                             previous: dict[str, Any] | None = None,
                             structured: Any = None) -> str:
    """One-line human notification for a scheduled run.

    Phase 2 item 2.1 (P2-16 / S7-4/12/13): the notification is
    rendered from a StructuredResult, never by slicing prose or
    regexing a price out of a message. When the run carries a
    structured observation (``record.last_observation``) the
    normalizer decides kind/status/notify and the presentation
    (alert body + typed action) is used verbatim. The legacy
    message-derived branches below run ONLY for records with no
    structured observation at all (older callers / message-only
    records); they keep the pinned Stream-A price format, minus
    the deleted 160-char prose slice.
    """
    from urllib.parse import urlsplit

    from .task_types import normalize_observation

    objective = job.get("objective") or job.get("instruction") or ""
    title = _product_title(str(objective), str(job.get("instruction") or ""))
    msg = (record.message or "").strip().replace("\n", " ") if record is not None else ""
    msg = _clean_urls_in_text(msg)
    url = _first_url(str(job.get("instruction") or ""), str(objective), msg)
    host = ""
    if url:
        try:
            host = urlsplit(_clean_tracking_url(url)).hostname or ""
        except ValueError:
            host = ""
    host_label = ""
    if host:
        bare = host[4:] if host.startswith("www.") else host
        host_label = bare.split(".")[0].title() if "." in bare else bare.title()
    artifact_links = ""
    if artifacts:
        links = ", ".join(
            f"{a['filename']} (/api/artifacts/{a['artifact_id']}/download)"
            for a in artifacts[:3] if a.get("artifact_id"))
        if links:
            artifact_links = f" 📎 {links}"
    # --- Structured path (2.1): the observation decides. ---
    _last_obs = getattr(record, "last_observation", None) if record is not None else None
    if structured is None and isinstance(_last_obs, dict):
        sched = str(job.get("schedule") or "")
        is_daily = (
            sched.strip().lower().startswith("daily")
            or job.get("schedule_kind") == "cron"
            or bool(re.search(
                r"\b(daily|every\s+day|everyday|every\s+(morning|afternoon|evening|night)"
                r"|each\s+(morning|afternoon|evening|night))\b",
                objective, re.IGNORECASE))
        )
        kind_hint = None
        if (_last_obs.get("page_title") or "").strip() and "title" in str(objective).lower():
            kind_hint = "title"
        structured = normalize_observation(
            _last_obs, previous=previous,
            artifact=artifacts[0] if artifacts else None,
            display_name=title,
            title_label="Daily title check" if is_daily else "Title check",
            kind_hint=kind_hint,
            url=url,
        )
    if structured is not None:
        # The structured presentation already carries the artifact
        # link when its file exists (rule 5); the legacy multi-
        # artifact suffix is used only when the normalizer voided
        # the artifact (missing file) but other artifacts exist.
        body = structured.presentation.get("alert_body") or f"🔔 {title} — completed."
        if structured.artifact is None and artifact_links and "📎" not in body:
            body += artifact_links
        return body
    # --- Legacy path: no structured observation on the record. ---
    prices = _extract_prices(msg)
    if outcome == "completed" and prices and prev_price is not None and host_label:
        cur = prices[0]
        pct = (cur - prev_price) / prev_price * 100 if prev_price else 0.0
        sign = "−" if pct < 0 else "+"
        change = f" (was ₹{prev_price:,}, {sign}{abs(pct):.0f}%)" if cur != prev_price else " (unchanged)"
        link = f" Open {host_label} ↗ {_clean_tracking_url(url)}" if url else ""
        return f"🔔 {title} — {host_label}: ₹{cur:,}{change}.{link}{artifact_links}"
    if outcome == "completed" and prices and host_label:
        link = f" Open {host_label} ↗ {_clean_tracking_url(url)}" if url else ""
        return f"🔔 {title} — {host_label}: ₹{prices[0]:,}.{link}{artifact_links}"
    if outcome == "completed":
        body = f"🔔 {title} — completed."
        if msg:
            body += f" {msg}"
        return body + artifact_links
    if outcome == "cancelled":
        return f"🔔 {title} — scheduled run cancelled."
    if outcome == "blocked":
        return f"🔔 {title} — scheduled run blocked waiting for you.{artifact_links}"
    # Phase 2 item 2.18 (S7-11): the failure notification must not
    # carry the raw record message — a failed read's message can
    # quote PII or credential-shaped text from the page or the
    # error (email, phone, card, OTP, password). Scrub it here;
    # the full text stays on the job row (record_job_outcome error)
    # and the task record — those are the timeline records. The
    # structured path needs no scrub: its body is built from
    # structured fields + a reason code only. The blocked branch
    # above carries no message at all.
    from .privacy import scrub_persistent

    err = scrub_persistent(msg) if msg else ""
    return f"🔔 {title} — scheduled run failed.{(' ' + err) if err else ''}"


def _record_run_completion_sync(job_id: str, task_id: str, *,
                                db_path: Optional[str] = None) -> dict[str, Any] | None:
    """Synchronously record one run's outcome + post its notification.

    Returns ``{"outcome": ..., "note_id": ..., "notified": bool,
    "chat_id": ...}`` or None when this task was already finalized
    (exactly-once notification). The WS broadcast is the caller's job
    (async); the outbox row is the durable part and is written here.

    Stream A: the completion is delivered to the ORIGINATING chat
    only — ``db.add_message(chat_id, ...)`` like
    ``change_detector.broadcast_event`` does for missions — and the
    outbox row + WS envelope carry the same chat_id, so no other chat
    ever sees it. A completed run that found no alert-worthy change
    (same price as last run, or an explicit "no change" message)
    notifies NOBODY: the outcome is recorded on the job row and as a
    quiet outbox row (``scheduled_no_change``, pre-acknowledged, so
    it shows only in the Activity feed), with no chat post and no
    broadcast (``notified`` False).
    """
    if task_id in _finalized_runs:
        return None
    _mark_finalized(task_id)
    from .monitoring_scheduler import post_outbox_notification

    record = hub.tasks.get(task_id)
    state = (record.state if record is not None else "failed")
    if state in ("completed", "failed", "cancelled"):
        outcome = state
    elif state in ("awaiting_confirmation", "awaiting_takeover"):
        outcome = "blocked"
    else:
        outcome = "failed"
    error = None
    if outcome in ("failed", "blocked") and record is not None and record.message:
        error = record.message[:500]
    job = get_job(job_id, db_path=db_path) or {}
    msg = (record.message or "") if record is not None else ""
    # Phase 1.6 (S1-F2/S7-5): an explicit "save the result" persists
    # the run's structured result into the job's ONE cumulative
    # Markdown file, updated in place — before artifacts are
    # collected, so the notification links to it. Jobs without a
    # save request never reach the writer and produce zero artifacts.
    # A writer failure must never break the run's notification.
    _prev_obs = getattr(record, "last_observation", None) if record is not None else None
    from .cumulative_result import append_cumulative_result, save_requested

    if save_requested(job):
        try:
            append_cumulative_result(
                job, task_id=task_id, outcome=outcome, answer=msg,
                observation=_prev_obs if isinstance(_prev_obs, dict) else None,
                db_path=db_path)
        except Exception:
            logger.warning("scheduled job %s cumulative save failed",
                           job_id, exc_info=True)
    artifacts = _collect_run_artifacts(task_id, db_path=db_path)
    summary = _run_summary_for(outcome, record, artifacts)
    record_job_outcome(job_id, outcome, error, artifacts=artifacts,
                       summary=summary, db_path=db_path)
    chat_id = job.get("conversation_id") or None
    cur_prices = _extract_prices(msg)
    prev_price = _previous_run_price(job_id, db_path=db_path)
    # Stream C: carry the structured observation forward so the next
    # run can evaluate a change condition against it (price + text).
    # Old rows have no observation; _previous_run_observation handles
    # that. The field is additive — nothing else reads diff_data
    # positionally.
    _obs_diff = {"observation": _prev_obs} if isinstance(_prev_obs, dict) else {}
    _obs_status = _prev_obs.get("status") if isinstance(_prev_obs, dict) else None
    # Phase 2 item 2.1: normalize the run's observation once. The
    # previous run's observation is the stored baseline (rule 3);
    # the structured price wins over any ₹-amount in prose. The
    # structured result is persisted in diff_data either way (rule
    # 6: notify=False results are still persisted quietly).
    _structured = None
    _prev_obs_baseline = None
    _is_daily = False
    if isinstance(_prev_obs, dict):
        try:
            from .task_types import normalize_observation as _normalize

            _prev_obs_baseline = _previous_run_observation(
                job_id, db_path=db_path)
            _job_objective = str(job.get("objective") or job.get("instruction") or "")
            _sched = str(job.get("schedule") or "")
            _is_daily = (
                _sched.strip().lower().startswith("daily")
                or job.get("schedule_kind") == "cron"
                or bool(re.search(
                    r"\b(daily|every\s+day|everyday|every\s+(morning|afternoon|evening|night)"
                    r"|each\s+(morning|afternoon|evening|night))\b",
                    _job_objective, re.IGNORECASE))
            )
            _structured = _normalize(
                _prev_obs, previous=_prev_obs_baseline,
                artifact=artifacts[0] if artifacts else None,
                display_name=_product_title(
                    _job_objective, str(job.get("instruction") or "")),
                title_label="Daily title check" if _is_daily else "Title check",
                kind_hint=("title" if (_prev_obs.get("page_title") or "").strip()
                           and "title" in _job_objective.lower() else None),
                url=_first_url(str(job.get("instruction") or ""),
                               str(job.get("objective") or "")),
            )
            _obs_diff["structured_result"] = _structured.to_dict()
            if _structured.values.get("price") is not None:
                cur_prices = [int(_structured.values["price"])]
            if _structured.values.get("previous_price") is not None:
                prev_price = int(_structured.values["previous_price"])
        except Exception:
            logger.warning("scheduled job %s structured normalize failed",
                           job_id, exc_info=True)
            _structured = None
    _structured_action = (_structured.presentation.get("action")
                          if _structured is not None else None) or {}
    # Phase 2 item 2.11 (P2-25 / S7-5/10): append one history row
    # per observation run. The finalizer is the single place both
    # paths (tick and run-now) funnel through, so exactly one row
    # lands per run; the in-memory _finalized guard above already
    # stops a second finalize in-process, and record_observation_run
    # ignores a duplicate task_id across a restart. Fields come
    # from the 2.1 StructuredResult when present, else the raw
    # observation. Non-observation runs (no observation dict)
    # write nothing — there is no series to keep. Best-effort:
    # a history failure must never break the notification below.
    if isinstance(_prev_obs, dict):
        try:
            _hist_price = (_structured.values.get("price")
                           if _structured is not None else _prev_obs.get("price"))
            _hist_prev = (_structured.values.get("previous_price")
                          if _structured is not None else None)
            _hist_title = (_structured.values.get("title")
                           if _structured is not None
                           else _prev_obs.get("page_title"))
            db.record_observation_run(
                job_id, task_id, outcome,
                status=(_structured.status if _structured is not None
                        else _prev_obs.get("status")),
                kind=(_structured.kind if _structured is not None else None),
                price=(_hist_price if isinstance(_hist_price, (int, float)) else None),
                previous_price=(_hist_prev if isinstance(_hist_prev, (int, float)) else None),
                text_hash=(_prev_obs.get("text_hash")
                           if isinstance(_prev_obs.get("text_hash"), str) else None),
                page_title=str(_hist_title) if _hist_title else None,
                result_id=(_structured.result_id if _structured is not None else None),
                observation=_prev_obs, db_path=db_path,
            )
        except Exception:
            logger.warning("scheduled job %s observation history failed",
                           job_id, exc_info=True)
    _is_change_baseline = bool(
        _structured is not None and outcome == "completed"
        and _structured.baseline_run and _structured.kind == "website_change"
        and _structured.notify is False)
    # Phase 2 item 2.10: the observation hash is the no-change
    # signal for non-price runs (2.1 already persists it in the
    # structured result; this top-level key is the explicit record).
    _obs_hash = _prev_obs.get("text_hash") if isinstance(_prev_obs, dict) else None
    _prev_hash = _prev_obs_baseline.get("text_hash") \
        if isinstance(_prev_obs_baseline, dict) else None
    # Phase 2 item 2.19 (S7-7/8): a daily_price routine run is a
    # DIGEST, not an alert — the price was read and the condition
    # did not fire (price above the below_price threshold, or a
    # plain daily receipt). It goes to the feed only (quiet, no
    # toast, no chat message) under its own kind, so the frontend
    # can badge it DIGEST. A run whose condition DID fire stays an
    # alert (the 2.5 first-tick firing is exactly such a run), as
    # does any non-daily run and any non-price kind.
    _is_digest = bool(
        outcome == "completed" and _is_daily
        and _structured is not None and _structured.kind == "price"
        and (_structured.condition or {}).get("met") is not True)
    if _is_no_change_run(outcome, msg, prev_price, cur_prices,
                         obs_status=_obs_status,
                         obs_hash=_obs_hash, prev_hash=_prev_hash) \
            or _is_change_baseline or _is_digest:
        # A digest carries the structured alert body (price + link
        # to the store), not the agent-message summary a no-change
        # row carries.
        _quiet_text = summary
        _quiet_kind = "scheduled_no_change"
        _quiet_title = "Scheduled check — no change"
        _quiet_result_kind = _structured.kind if _structured is not None else None
        if _is_digest:
            _quiet_text = build_short_notification(
                job, outcome, record, artifacts, prev_price,
                previous=_prev_obs_baseline, structured=_structured)
            _quiet_kind = "scheduled_digest"
            _quiet_title = "Daily price digest"
            _quiet_result_kind = "digest"
        note_id = post_outbox_notification(
            _quiet_kind, job_id, _quiet_title,
            _quiet_text,
            diff_data={"task_id": task_id, "outcome": outcome,
                       "price": cur_prices[0] if cur_prices else None,
                       "observation_hash": _obs_hash,
                       "artifacts": [a["filename"] for a in artifacts],
                       **_obs_diff},
            conversation_id=chat_id, quiet=True, db_path=db_path,
            dedup_key=f"scheduled:{job_id}:{task_id}",
            result_kind=_quiet_result_kind,
            action_label=_structured_action.get("label"),
            action_url=_structured_action.get("url"),
            checked_at=_structured.observed_at if _structured is not None else None,
            status=_structured.status if _structured is not None else None,
        )
        logger.info("scheduled job %s run %s: %s — silent",
                    job_id, task_id,
                    "daily price digest" if _is_digest else "completed, no change")
        return {"outcome": outcome, "note_id": note_id, "notified": False, "chat_id": chat_id}
    if outcome == "completed":
        kind, title = "scheduled_completed", "Scheduled job completed"
    elif outcome == "cancelled":
        kind, title = "scheduled_cancelled", "Scheduled job cancelled"
    elif outcome == "blocked":
        kind, title = "scheduled_blocked", "Scheduled job blocked"
    else:
        kind, title = "scheduled_failed", "Scheduled job failed"
    text = build_short_notification(
        job, outcome, record, artifacts, prev_price,
        previous=_prev_obs_baseline, structured=_structured)
    # Finding (c): a completed run that saved no file says so
    # explicitly in the notification body — zero artifacts alone is
    # silent about it. Title untouched (pinned exactly elsewhere).
    if outcome == "completed" and not save_requested(job) and not artifacts:
        text += " No file saved."
    note_id = post_outbox_notification(
        kind, job_id, title, text,
        diff_data={"task_id": task_id, "outcome": outcome,
                   "price": cur_prices[0] if cur_prices else None,
                   "observation_hash": _obs_hash,
                   "artifacts": [a["filename"] for a in artifacts],
                   **_obs_diff},
        conversation_id=chat_id,
        db_path=db_path,
        dedup_key=f"scheduled:{job_id}:{task_id}",
        result_kind=_structured.kind if _structured is not None else None,
        action_label=_structured_action.get("label"),
        action_url=_structured_action.get("url"),
        checked_at=_structured.observed_at if _structured is not None else None,
        status=_structured.status if _structured is not None else None,
    )
    # Durable channel: post into the originating chat, like
    # broadcast_event does for missions. Best-effort — a missing chat
    # must never break the outbox row above.
    if chat_id:
        try:
            db.add_message(
                chat_id, "agent", text,
                evidence=f"scheduled job {job_id} run {task_id}",
                task_id=task_id, db_path=db_path,
            )
        except Exception:
            pass
    logger.info("scheduled job %s run %s: %s", job_id, task_id, outcome)
    return {"outcome": outcome, "note_id": note_id, "notified": True, "chat_id": chat_id}


async def _finalize_scheduled_run(job: dict[str, Any], task_id: str, *,
                                  db_path: Optional[str] = None) -> dict[str, Any] | None:
    """Record a run's outcome + notify (async wrapper).

    The sync part runs first (exactly-once); the WS broadcast follows
    best-effort. A closed frontend loses nothing — the outbox row is
    returned by the missed-event pull on reconnect.
    """
    result = _record_run_completion_sync(job["id"], task_id, db_path=db_path)
    if result is None:
        return None
    # Stream A: a no-change run has no live broadcast (notified False)
    # — its quiet outbox row is the only record.
    if not result.get("notified", True):
        return result
    try:
        from .monitoring_scheduler import broadcast_outbox_notification

        await broadcast_outbox_notification(result["note_id"], db_path=db_path)
    except Exception:
        pass
    return result


def _attach_run_finalizer(job: dict[str, Any], task_id: str,
                          task: "asyncio.Task", *, db_path: Optional[str] = None) -> None:
    """Attach the outcome finalizer to a run task (Stream B).

    Fires when the task settles, whichever path started it
    (scheduler loop or run-now). The sync record + outbox write run
    inline in the callback; the WS broadcast is scheduled on the
    running loop. If execute_job already finalized the run, this is a
    no-op via the _finalized set.
    """
    def _on_done(_t: "asyncio.Task") -> None:
        try:
            result = _record_run_completion_sync(job["id"], task_id, db_path=db_path)
        except Exception:
            return
        if result is None or not result.get("notified", True):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            from .monitoring_scheduler import broadcast_outbox_notification

            loop.create_task(broadcast_outbox_notification(result["note_id"], db_path=db_path))
        except Exception:
            pass

    task.add_done_callback(_on_done)


def claim_due_jobs(now: Optional[float] = None, limit: int = 5, *, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Atomically claim due jobs and advance their next run. A claimed
    job is never claimed twice by this process; a job whose execution
    crashes keeps its advanced next_run_at (it runs again on schedule,
    not in a tight loop).

    Stream 5 (M10, same rule as monitoring missions): a job whose
    run task is still in flight in this process is not re-claimed —
    its next_run_at was already advanced at claim time, but a short
    interval could still make it due again while the previous run
    runs, and the tick must not stack a second run behind the first.
    """
    current = time.time() if now is None else now
    db.init_db(db_path)
    claims: list[dict[str, Any]] = []
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM scheduled_jobs WHERE status='active' AND next_run_at IS NOT NULL"
            " AND next_run_at <= ? ORDER BY next_run_at ASC LIMIT ?",
            (current, limit),
        ).fetchall()
        for row in rows:
            job = _row_to_job(row)
            if job["id"] in _IN_FLIGHT_JOBS:
                continue
            parsed = {
                "schedule_kind": job["schedule_kind"],
                "cron": job.get("cron"),
                "interval_seconds": job.get("interval_seconds"),
            }
            conn.execute(
                "UPDATE scheduled_jobs SET next_run_at = ?, last_run_at = ? WHERE id = ?",
                (_next_run(parsed, current), current, job["id"]),
            )
            claims.append(job)
    # Task 10: audit — every claim (job id + schedule kind only; the
    # instruction text is never written to the audit log).
    if claims:
        try:
            from .audit import append_event

            for job in claims:
                append_event("scheduler_claim",
                             f"scheduled job {job['id']} claimed ({job['schedule_kind']})",
                             actor="system")
        except Exception:
            pass
    return claims


# Stream 5 (M10): job ids whose run task is currently executing in
# this process. claim_due_jobs skips them; scheduler_loop marks them.
# (Module-level, like _finalized_runs below.)
_IN_FLIGHT_JOBS: set[str] = set()

#: Phase 1.7 (S1-F6): job id -> hub task id of the run started by
#: :func:`start_job` (None while the claim is held but the record is
#: not created yet). The run-now endpoint reports this task id in its
#: 409 refusal. Only start_job writes here; the scheduler loop's
#: pre-mark lives in _IN_FLIGHT_JOBS alone (see execute_job's
#: handover) so a loop run is never mistaken for a second run-now.
_IN_FLIGHT_TASKS: dict[str, str | None] = {}


class JobAlreadyRunning(RuntimeError):
    """Raised by :func:`start_job` when the job already has a run in
    flight. Carries the in-flight run's hub task id when one exists
    (None when the loop claimed the job but no task exists yet)."""

    def __init__(self, job_id: str, task_id: str | None = None):
        super().__init__(f"scheduled job {job_id} is already running"
                         + (f" (task {task_id})" if task_id else ""))
        self.job_id = job_id
        self.task_id = task_id


def _previous_run_observation(job_id: str, *, db_path: Optional[str] = None) -> dict[str, Any] | None:
    """The previous run's observation for a job, if any (stored in
    the last scheduled outbox row's diff_data). None = no baseline
    yet — the next run notifies so a baseline exists."""
    try:
        with db.get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT diff_data FROM notification_outbox WHERE ref_id=? "
                "AND kind LIKE 'scheduled%' ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    try:
        data = json.loads(row["diff_data"] or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or "observation" not in data:
        # Old rows stored only a price.
        price = data.get("price")
        return {"price": price} if price is not None else None
    return data.get("observation") or None


async def _observe_job(job: dict[str, Any], *,
                      db_path: Optional[str] = None):
    """Direct isolated read for a scheduled *observation* job.

    Stream C/D2: the read half of :func:`_run_observation_job_direct`
    -- static HTTP first, headless-Chromium render second, never the
    user's browser tab. Returns ``(obs, answer, ok)`` or None when
    the direct path does not apply (not an observation job, no
    usable URL, search URL) -- the caller then falls back to the
    normal ``run_task`` path. Performs the read only: it creates no
    task record and records no outcome, so both the scheduled tick
    and run-now can share it.
    """
    task_type = job.get("task_type") or _classify_job_task_type(
        job.get("instruction") or "", job.get("objective") or "")
    if task_type != "observation":
        return None
    try:
        from .objective import _strip_schedule_clause, build_objective

        payload = _strip_schedule_clause(job.get("objective") or job.get("instruction") or "")
        obj = build_objective(payload or job.get("instruction") or "")
    except Exception:
        return None
    if obj is None:
        return None
    url = (obj.target_url or "").strip() or _first_url(
        job.get("instruction") or "", job.get("objective") or "")
    if not url:
        return None
    from .task_types import (
        BROWSER_DISCONNECTED,
        browser_requirement_text,
        build_observation,
    )

    title = _product_title(job.get("objective") or "", job.get("instruction") or "")
    previous = _previous_run_observation(job["id"], db_path=db_path)
    # Explicit first-run flag (Finding (e)): build_observation only
    # evaluates a condition against a previous observation, so on a
    # first run condition_met is None because nothing was evaluated
    # — not because evaluation failed. The derived-condition
    # baseline exemption below is keyed off this flag, not off the
    # None.
    is_first_run = previous is None
    condition = getattr(obj, "condition", None)
    is_price = obj.primary_intent == "price_check"
    if not is_price and not condition:
        # S7-3: a title/website check names no condition in the
        # objective (simple_search, condition=None) yet it IS a
        # change check: without a derived text_change condition no
        # change is ever evaluated and every run notifies identically.
        # The first run still baselines (previous is None, so
        # build_observation leaves status "observed" and the title
        # answer notifies); from the second run on, changed /
        # unchanged and no-change suppression engage.
        condition = {"kind": "text_change"}
        condition_derived = True
    else:
        condition_derived = False
    if is_price:
        from .continuous_monitoring_companion import _format_price_answer, _is_search_url

        if _is_search_url(url):
            return None
        from .monitor_check import read_price_once

        res = await asyncio.to_thread(read_price_once, url)
        obs = build_observation(res, url=url, title=title,
                                condition=condition, previous=previous)
        answer = _format_price_answer(res, title or None)
        if not res.get("ok"):
            # Honest unavailability: name the browser requirement
            # when no browser was available at all, so the failure
            # is actionable instead of a bare "unavailable".
            try:
                from .browser_read import find_chromium

                chromium = find_chromium()
            except Exception:
                chromium = None
            if chromium is None and not hub.extension_sockets:
                obs.status = BROWSER_DISCONNECTED
                answer = (f"{answer}\n\n{browser_requirement_text()}")
        ok = bool(res.get("ok") and res.get("price") is not None)
    else:
        from .monitor_check import fetch_observation_with_browser_fallback

        try:
            raw = await asyncio.to_thread(
                fetch_observation_with_browser_fallback, url)
        except Exception as exc:
            try:
                from .browser_read import find_chromium

                chromium = find_chromium()
            except Exception:
                chromium = None
            obs = build_observation(
                {"ok": False, "reason": str(exc), "url": url},
                url=url, title=title, condition=condition,
                previous=previous)
            if chromium is None and not hub.extension_sockets:
                obs.status = BROWSER_DISCONNECTED
                answer = (f"Could not check {title}: {exc}\n\n"
                          f"{browser_requirement_text()}")
            else:
                answer = f"Could not check {title}: {exc}"
            ok = False
            raw = None
        if raw is not None:
            obs = build_observation(
                None, raw, url=url, title=title,
                condition=condition, previous=previous)
            if obs.condition_met is None and condition and not (condition_derived and is_first_run):
                # An EXPLICIT condition that could not be evaluated
                # (no comparable previous observation). A DERIVED
                # text_change condition's first run is a baseline
                # (keyed off is_first_run), and the title/excerpt
                # answer below is the result the user asked for —
                # not an evaluation failure.
                answer = (f"Checked {title} — no change could be evaluated "
                          f"({obs.reason or 'no comparable previous observation'}). "
                          f"See {url}")
                ok = bool(obs.ok)
            elif obs.status == "changed":
                detail = ""
                if obs.price is not None:
                    detail = f" — now ₹{obs.price:g}" if obs.currency in (None, "INR") else f" — now {obs.price}"
                answer = f"🔔 {title} changed{detail}. {url}"
                ok = bool(obs.ok)
            elif obs.status == "unchanged":
                answer = f"No change for {title} — still the same. {url}"
                ok = bool(obs.ok)
            else:
                if obs.page_title and "title" in payload.lower():
                    # Title-kind check: the answer IS the page title,
                    # not an excerpt of the page text.
                    answer = f"Website title: {obs.page_title}"
                else:
                    excerpt = (obs.text_excerpt or "")[:160].replace("\n", " ")
                    answer = f"Checked {title}: {excerpt or 'page read OK'}. {url}" if obs.ok else f"Could not check {title}: {obs.reason or 'read failed'}"
                ok = bool(obs.ok)
    return obs, answer, ok


def _checkpoint_direct_observation_run(job: dict[str, Any], record: Any,
                                       obs: Any, *, db_path: Optional[str] = None) -> None:
    """Phase 2 item 2.11 (P2-25 / S7-10): minimal checkpoint for a
    direct-path observation run. Direct runs bypass the agent loop,
    so they never wrote a task checkpoint — after a backend restart
    the run's record was unrecoverable. The checkpoint carries only
    the retrieval legs (static HTTP first, headless-Chromium render
    second — obs.rendered says which leg produced the read), the
    outcome, and the result id. The result id is read back from the
    observation_runs row the finalizer just wrote (never invented);
    when the finalizer wrote no row the field stays None. Best
    effort — a checkpoint failure never breaks the run."""
    try:
        hist_row = db.get_observation_run_by_task(record.task_id, db_path=db_path)
        history = [
            {"step": "retrieve", "leg": "http",
             "used": not bool(getattr(obs, "rendered", False))},
            {"step": "retrieve", "leg": "headless_chromium",
             "used": bool(getattr(obs, "rendered", False))},
            {"step": "outcome", "status": getattr(obs, "status", None),
             "ok": bool(getattr(obs, "ok", False))},
        ]
        db.save_task_checkpoint(
            record.task_id,
            job.get("conversation_id") or "",
            None,
            1,
            getattr(obs, "url", "") or "",
            history,
            {"result_id": hist_row.get("result_id") if hist_row else None,
             "observation_run_id": hist_row.get("id") if hist_row else None,
             "status": getattr(obs, "status", None)},
            db_path=db_path,
        )
    except Exception:
        logger.warning("scheduled job %s direct-run checkpoint failed",
                       job.get("id"), exc_info=True)


async def _run_observation_job_direct(job: dict[str, Any], *,
                                      db_path: Optional[str] = None) -> Optional[str]:
    """Run a scheduled *observation* job as a direct isolated read.
    Stream C generalisation of the price-only ``_run_price_job_direct``:
    any job whose task type is OBSERVATION (see ``app.task_types`` --
    price checks, stock checks, website-change checks, release
    checks) runs here, never through ``run_task``. The agent loop
    turns such payloads into research missions that produce artifacts
    (live bug: the Flipkart Onida AC job, 3 Dec 2026, reported a
    ``check_for_this_...pptx`` instead of a price). An observation
    job is a read -- static HTTP first, headless-Chromium render
    second, in a fresh profile that never touches the user's browser
    tab -- formatted as a short human answer and recorded through the
    same finalizer (so the short notification and the no-change
    silence apply, and no artifact is ever minted:
    ``_collect_run_artifacts`` finds none).

    A failed read still returns a task id: the run is recorded as
    failed with the honest reason, not silently skipped -- but no
    research mission and no pptx. When no browser is available for
    a leg that needs one, the run is recorded with the explicit
    ``browser_disconnected`` reason
    (``app.task_types.browser_requirement_text``), never a guessed
    observation.

    Returns the task id when the job was an observation job and was
    run directly, else None (the caller then runs the normal
    ``run_task`` path).
    """
    observed = await _observe_job(job, db_path=db_path)
    if observed is None:
        return None
    obs, answer, ok = observed
    from .allowlist import effective_allowlist
    effective = effective_allowlist(
        job.get("allowed_domains") or None, config.ALLOWED_DOMAINS)
    record = hub.new_task(
        job["instruction"],
        chat_id=job.get("conversation_id") or None,
        allowed_domains=effective,
        long_horizon=bool(job.get("long_horizon")),
        background=True,
    )
    # Stream 5 (B7): a job cancelled while its direct read ran is
    # recorded as cancelled, never as completed — the finalizer maps
    # record.state, so the outbox row and the job row both say
    # cancelled and no success notification is posted.
    from .cancellation import is_task_cancelled as _job_is_cancelled

    if _job_is_cancelled(job["id"]):
        record.state = "cancelled"
        record.message = "Run cancelled."
        record.last_observation = obs.to_dict()  # type: ignore[attr-defined]
        record_job_start(job["id"], record.task_id, db_path=db_path)
        await _finalize_scheduled_run(job, record.task_id, db_path=db_path)
        _checkpoint_direct_observation_run(job, record, obs, db_path=db_path)
        return record.task_id
    record.state = "completed" if ok else "failed"
    record.message = answer
    # Stash the observation on the record for the finalizer: the
    # next run compares against it (price + text excerpt), and the
    # outbox diff_data carries it for the same purpose.
    record.last_observation = obs.to_dict()  # type: ignore[attr-defined]
    record_job_start(job["id"], record.task_id, db_path=db_path)
    await _finalize_scheduled_run(job, record.task_id, db_path=db_path)
    _checkpoint_direct_observation_run(job, record, obs, db_path=db_path)
    return record.task_id




async def _run_observation_for_record(job: dict[str, Any], record: Any, *,
                                      db_path: Optional[str] = None) -> bool:
    """Direct-read half of run-now for a pre-created record (Stream D2).

    Runs :func:`_observe_job` for ``job`` and settles ``record`` with
    the result, then finalizes exactly like the tick path. The caller
    (``start_job``) already created the record and recorded the run
    start, so this only sets state/message/observation and
    finalizes. Returns True when the direct path ran, False when it
    does not apply -- the caller then falls back to the agent loop
    for the same record.
    """
    observed = await _observe_job(job, db_path=db_path)
    if observed is None:
        return False
    obs, answer, ok = observed
    from .cancellation import is_task_cancelled as _job_is_cancelled

    if _job_is_cancelled(job["id"]):
        record.state = "cancelled"
        record.message = "Run cancelled."
    else:
        record.state = "completed" if ok else "failed"
        record.message = answer
    record.last_observation = obs.to_dict()  # type: ignore[attr-defined]
    await _finalize_scheduled_run(job, record.task_id, db_path=db_path)
    _checkpoint_direct_observation_run(job, record, obs, db_path=db_path)
    return True


async def _run_observation_or_loop(job: dict[str, Any], record: Any, *,
                                   db_path: Optional[str] = None) -> None:
    """Run-now worker for an observation job (Stream D2).

    Direct isolated read when it applies (the same read as a
    scheduled tick); otherwise the normal agent loop for the
    pre-created record. The outcome finalizer is attached to this
    wrapper task by ``start_job``: it settles after the loop does,
    and the finalizer is exactly-once, so a direct-path run that
    already finalized inline is a no-op there.
    """
    if await _run_observation_for_record(job, record, db_path=db_path):
        return
    from .agentLoop import run_task

    await run_task(record.task_id)


async def _run_price_job_direct(job: dict[str, Any], *,
                                db_path: Optional[str] = None) -> Optional[str]:
    """Backwards-compatible wrapper: the price-only direct path is
    now the general observation path above. Kept so other streams
    (and the 25-finding work) calling the old name keep working."""
    return await _run_observation_job_direct(job, db_path=db_path)


async def execute_job(job: dict[str, Any], *, db_path: Optional[str] = None,
                      confirm_timeout_s: float | None = None) -> Optional[str]:
    """Run one scheduled job as a normal background task.

    The task is created with the job's allow-list (or the global one)
    and ``background=True``; it goes through run_task, which wires the
    confirmation gate, takeover gate, and payment limits exactly like
    an interactive task. A scheduled run that needs the operator halts
    in ``awaiting_confirmation`` / ``awaiting_takeover`` until the
    operator answers — it never self-approves.

    Stream C (R-06): the halt is now BOUNDED. A watchdog watches the
    run: if it waits for the operator longer than confirm_timeout_s
    (default SCHEDULED_CONFIRM_TIMEOUT_S, 10 min), the run is timed
    out, the job row records outcome 'blocked' with the cause, and a
    notification is posted — never a silent stall forever. A run that
    settles normally records its outcome (completed / failed /
    cancelled) on the job row, visible via GET /api/scheduled.

    Stream B: before starting, the job's run_condition is evaluated
    (see :func:`evaluate_run_condition`); a run whose condition is
    not met is skipped and the skip is recorded instead of executing.
    Outcome recording + completion/failure notification go through
    :func:`_finalize_scheduled_run` — the same finalizer the run-now
    path uses via start_job — so a scheduled run notifies exactly
    once however it was started.
    """
    may_run, cond_reason = evaluate_run_condition(job.get("run_condition"), db_path=db_path)
    if not may_run:
        reason = f"Skipped — run condition not met ({cond_reason})."
        if "unknown run condition" in cond_reason:
            # Fail closed: an unknown condition must not silently
            # skip forever, nor run unconditionally.
            record_job_outcome(job["id"], "failed", reason,
                               summary=reason, db_path=db_path)
        else:
            record_job_outcome(job["id"], "completed", None,
                               summary=reason, db_path=db_path)
        logger.info("scheduled job %s skipped: %s", job["id"], reason)
        return None
    # Stream 5 (B7): a job cancelled before its run starts never
    # runs at all — and is recorded as cancelled, never as
    # completed. (A cancel landing mid-run is seen by the loop /
    # the direct observation path, which finalise as cancelled.)
    from .cancellation import is_task_cancelled as _job_is_cancelled

    if _job_is_cancelled(job["id"]):
        record_job_outcome(job["id"], "cancelled", "Run cancelled before it started.",
                           summary="Run cancelled.", db_path=db_path)
        logger.info("scheduled job %s cancelled before start", job["id"])
        return None
    # Observation jobs (price, stock, website-change, release checks)
    # are direct isolated reads, not research missions (see
    # _run_observation_job_direct): no pptx, no artifact filename as
    # the answer, and the short notification + no-change silence
    # apply through the same finalizer.
    direct_id = await _run_observation_job_direct(job, db_path=db_path)
    if direct_id is not None:
        return direct_id
    # Phase 1.7 (S1-F6): the scheduler loop pre-marked this job in
    # _IN_FLIGHT_JOBS when it claimed it. Hand that claim to
    # start_job, which owns it (and the release) from here — without
    # the handover start_job would refuse the loop's own run as a
    # duplicate. Synchronous, no await between discard and claim, so
    # nothing can interleave. A refusal here (a run-now claimed the
    # job in between, which cannot happen through this path) returns
    # the in-flight task id instead of losing the run.
    _IN_FLIGHT_JOBS.discard(job["id"])
    _IN_FLIGHT_TASKS.pop(job["id"], None)
    try:
        task_id, task = start_job(job, db_path=db_path)
    except JobAlreadyRunning as exc:
        logger.warning("scheduled job %s already running (task %s); "
                       "loop run skipped", job["id"], exc.task_id)
        return exc.task_id
    timeout = SCHEDULED_CONFIRM_TIMEOUT_S if confirm_timeout_s is None else confirm_timeout_s
    stalled: dict[str, bool] = {"blocked": False}

    async def _watch() -> None:
        stalled["blocked"] = await _watch_stalled_run(job["id"], task_id, timeout, db_path=db_path)

    watcher = asyncio.create_task(_watch())
    try:
        await task
    except asyncio.CancelledError:
        # The scheduler loop is shutting down (or the run task was
        # cancelled from outside): the run task is already done —
        # awaiting it again would raise CancelledError a second time.
        pass
    except Exception as exc:  # noqa: BLE001 — a failed scheduled run must not kill the loop
        logger.warning("scheduled job %s failed: %s", job["id"], exc)
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
    if stalled["blocked"]:
        # The watchdog already recorded outcome 'blocked' + notified.
        return task_id
    # Exactly-once outcome + completion/failure notification (the
    # run-now done-callback is the same finalizer; whichever runs
    # first wins).
    await _finalize_scheduled_run(job, task_id, db_path=db_path)
    return task_id


# Fire-and-forget scheduled runs kept alive for the process lifetime.
_job_tasks: set[asyncio.Task] = set()


def start_job(job: dict[str, Any], *, db_path: Optional[str] = None) -> tuple[str, "asyncio.Task"]:
    """Create the task for a job and start run_task in the background.
    Returns (task_id, asyncio.Task). The scheduler loop awaits the
    task; the run-now endpoint returns the id immediately.

    Stream B: records the run start on the job row and attaches the
    outcome finalizer (see :func:`_attach_run_finalizer`), so a
    run-now run records its outcome and notifies exactly like a
    loop-claimed run instead of vanishing silently.

    Phase 1.7 (S1-F6): claims the job in ``_IN_FLIGHT_JOBS`` (and
    records its task id in ``_IN_FLIGHT_TASKS``), released on the
    run task's done-callback. A second start while a run is in
    flight raises :class:`JobAlreadyRunning` (the run-now endpoint
    turns it into a 409) and logs the refusal — no second execution
    is ever created.
    """
    from .agentLoop import run_task
    from .allowlist import effective_allowlist

    job_id = job["id"]
    if job_id in _IN_FLIGHT_JOBS:
        existing = _IN_FLIGHT_TASKS.get(job_id)
        logger.warning("scheduled job %s run refused: already running (task %s)",
                       job_id, existing)
        raise JobAlreadyRunning(job_id, existing)
    _IN_FLIGHT_JOBS.add(job_id)
    _IN_FLIGHT_TASKS[job_id] = None

    def _release(_t: "asyncio.Task") -> None:
        _IN_FLIGHT_JOBS.discard(job_id)
        _IN_FLIGHT_TASKS.pop(job_id, None)

    try:
        return _start_job_claimed(job, job_id, _release, db_path=db_path)
    except Exception:
        _release(None)  # type: ignore[arg-type]
        raise


def _start_job_claimed(job: dict[str, Any], job_id: str, _release: Any,
                       *, db_path: Optional[str] = None) -> tuple[str, "asyncio.Task"]:
    """start_job's body, run with the in-flight claim already held."""
    from .agentLoop import run_task
    from .allowlist import effective_allowlist

    instruction = job["instruction"]
    effective = effective_allowlist(job.get("allowed_domains") or None, config.ALLOWED_DOMAINS)
    # Stream D2 (Feature 2): run-now for an OBSERVATION job takes the
    # direct isolated read, not the agent loop. Run-now used to go
    # through run_task unconditionally, whose extension gate fails the
    # run ("Blocked: the Chrome extension is not connected") while the
    # scheduled tick of the SAME job succeeds via the direct path
    # (seen live 2026-12-03). The record is created up front so
    # run-now still returns a pollable task id. Non-observation jobs
    # keep the loop path below unchanged.
    task_type = job.get("task_type") or _classify_job_task_type(
        job.get("instruction") or "", job.get("objective") or "")
    if task_type == "observation":
        record = hub.new_task(
            instruction,
            chat_id=job.get("conversation_id") or None,
            allowed_domains=effective,
            long_horizon=bool(job.get("long_horizon")),
            background=True,
        )
        record.state = "planning"
        _IN_FLIGHT_TASKS[job_id] = record.task_id
        record_job_start(job["id"], record.task_id, db_path=db_path)
        task = asyncio.create_task(
            _run_observation_or_loop(job, record, db_path=db_path))
        _job_tasks.add(task)
        task.add_done_callback(_job_tasks.discard)
        task.add_done_callback(_release)
        _attach_run_finalizer(job, record.task_id, task, db_path=db_path)
        return record.task_id, task
    # Stream A: the run inherits the job's originating chat, so the
    # task record, its checkpoints and its completion all belong to
    # that chat — never chat_id=None (the old wrong-chat leak).
    record = hub.new_task(
        instruction,
        chat_id=job.get("conversation_id") or None,
        allowed_domains=effective,
        long_horizon=bool(job.get("long_horizon")),
        background=True,
    )
    record.state = "planning"
    _IN_FLIGHT_TASKS[job_id] = record.task_id
    record_job_start(job["id"], record.task_id, db_path=db_path)
    task = asyncio.create_task(run_task(record.task_id))
    _job_tasks.add(task)
    task.add_done_callback(_job_tasks.discard)
    task.add_done_callback(_release)
    _attach_run_finalizer(job, record.task_id, task, db_path=db_path)
    return record.task_id, task


def recover_interrupted_runs(*, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Restart recovery for scheduled runs (Stream B).

    After a backend restart the in-memory hub is empty, so a job whose
    last run started (``execution_started_at`` set) but never recorded
    an outcome (``last_run_outcome_at`` is null or older than the
    start) was interrupted mid-run. Record it as failed with the
    cause, post a failure notification, and — for a one-off job whose
    next run was already consumed by the claim — re-queue it to run
    on the next tick instead of losing it. Recurring jobs keep their
    already-advanced next run. Returns the recovered job rows.
    """
    from .monitoring_scheduler import ensure_stream_c_schema, post_outbox_notification

    db.init_db(db_path)
    ensure_stream_c_schema(db_path)
    _ensure_scheduler_schema(db_path)
    recovered: list[dict[str, Any]] = []
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_jobs WHERE status='active'"
            " AND execution_started_at IS NOT NULL"
            " AND (last_run_outcome_at IS NULL OR last_run_outcome_at < execution_started_at)"
        ).fetchall()
        for row in rows:
            job = _row_to_job(row)
            recovered.append(job)
            now = time.time()
            reason = "Backend restarted during this scheduled run; the run did not complete."
            conn.execute(
                "UPDATE scheduled_jobs SET last_outcome='failed', last_error=?,"
                " last_run_outcome_at=?, execution_completed_at=?,"
                " last_run_summary=?, updated_at=? WHERE id=?",
                (reason, now, now,
                 "Failed — backend restarted during the run.", now, job["id"]),
            )
            if job.get("schedule_kind") == "once" and job.get("next_run_at") is None:
                conn.execute(
                    "UPDATE scheduled_jobs SET next_run_at=? WHERE id=?",
                    (now, job["id"]),
                )
            conn.commit()
            post_outbox_notification(
                "scheduled_failed", job["id"], "Scheduled job failed",
                f"Scheduled job failed: {job.get('objective') or job.get('instruction')}. {reason}",
                diff_data={"task_id": job.get("last_task_id"), "outcome": "failed",
                           "recovered": True},
                conversation_id=job.get("conversation_id"),
                db_path=db_path,
            )
            logger.warning("scheduled job %s recovered after restart: %s", job["id"], reason)
    return recovered


async def scheduler_loop(stop: asyncio.Event, tick_seconds: float | None = None) -> None:
    tick = tick_seconds if tick_seconds is not None else config.SCHEDULER_TICK_S
    running: set[asyncio.Task] = set()
    while not stop.is_set():
        try:
            for job in claim_due_jobs(limit=max(0, 5 - len(running))):
                # Stream 5 (M10): mark in-flight so the next tick
                # cannot re-claim this job while its run executes.
                _IN_FLIGHT_JOBS.add(job["id"])
                task = asyncio.create_task(execute_job(job))
                running.add(task)

                def _release(_t: "asyncio.Task", _job_id: str = job["id"]) -> None:
                    running.discard(_t)
                    _IN_FLIGHT_JOBS.discard(_job_id)

                task.add_done_callback(_release)
        except Exception as exc:  # noqa: BLE001 — the loop must survive a bad claim
            logger.warning("scheduler tick failed: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=tick)
        except asyncio.TimeoutError:
            pass
    if running:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


@asynccontextmanager
async def scheduler_lifespan(_app):
    """Start the in-process scheduler. Skipped under pytest: tests
    drive claim_due_jobs / execute_job directly, and a background loop
    claiming jobs would make test runs non-deterministic.

    Stream B: before the loop starts, recover runs interrupted by a
    restart (see :func:`recover_interrupted_runs`) so a run that died
    with the backend is recorded + notified instead of looking like
    it never happened."""
    if secrets_store.is_pytest():
        yield
        return
    try:
        recover_interrupted_runs()
    except Exception as exc:  # noqa: BLE001 — recovery must not block startup
        logger.warning("scheduled-run recovery failed: %s", exc)
    stop = asyncio.Event()
    task = asyncio.create_task(scheduler_loop(stop))
    try:
        yield
    finally:
        stop.set()
        await task
