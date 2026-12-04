"""Persistent SQLite storage for multi-turn chats, messages, and session memory.

Task 2 (secrets & storage): full-database encryption via SQLCipher is not
available in this environment — ``pysqlcipher3`` fails to build because
``sqlcipher/sqlite3.h`` is missing (no ``libsqlcipher-dev``) — so the DB
is protected by two honest, weaker layers instead:

1. File permissions: the database directory is mode ``0700`` and the
   database, ``-wal`` and ``-shm`` files are forced to mode ``0600`` on
   every connection (see :func:`get_connection`).
2. Column-level encryption: the most sensitive columns are encrypted with
   the Fernet store (``app.secrets``) at the accessor layer — message
   content/evidence, chat-memory values, semantic-fact values, task
   checkpoint history/working-memory, research-package payloads and email
   classification content. Values carry an ``enc:v1:`` tag; rows written
   before Task 2 (legacy plaintext) still read. See ``app/secrets.py``
   for the key story.

What is NOT encrypted: table structure, IDs, timestamps, titles, URLs,
monitoring state (already scrubbed by ``privacy.scrub_persistent`` before
storage) and audit hashes. A stolen ``.db`` file still reveals *that* a
chat exists and its metadata. The documented follow-up is SQLCipher:
``apt install libsqlcipher-dev && pip install pysqlcipher3``, then switch
``get_connection`` to ``pysqlcipher3.dbapi2`` and run
``PRAGMA key = '<master key>'`` before any other statement, with a
one-time ``sqlcipher_export`` migration of the existing plaintext DB.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from . import secrets as secrets_store

logger = logging.getLogger(__name__)

DB_DIR = Path(__file__).resolve().parents[1] / "data"

# 3.1: the on-disk home of artifact files. The global artifacts list
# only ever returns rows whose file lives under here (same rule as the
# download/preview endpoints: a row pointing outside this dir, or at a
# file that no longer exists, is a dead link and must never be listed).
ARTIFACTS_DIR = DB_DIR / "artifacts"


def get_default_db_path() -> Path:
    env_override = os.environ.get("PRIVAGENT_DB_PATH")
    if env_override:
        return Path(env_override)
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        return DB_DIR / "test_privagent.db"
    return DB_DIR / "privagent.db"


DEFAULT_DB_PATH = DB_DIR / "privagent.db"


def _get_db_path(override_path: Optional[str] = None) -> str:
    if override_path:
        return override_path
    DB_DIR.mkdir(parents=True, exist_ok=True)
    try:
        # Single-user local tool: nobody else on the machine should be
        # able to list (let alone read) the database directory.
        os.chmod(DB_DIR, 0o700)
    except OSError:
        pass
    return str(get_default_db_path())


def _enforce_db_file_permissions(path: str) -> None:
    """Force mode 0600 on the DB file and its WAL/SHM sidecars (Task 2).

    The WAL/SHM files only exist after the first write, so this runs on
    every connection, not just at creation. Failures are ignored: a
    read-only filesystem must not break reads.
    """
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(path + suffix, 0o600)
        except OSError:
            pass


# -- C1: corrupt / non-SQLite file at the DB path must not kill boot ---------
#
# ``backend/data/privagent.db`` shipped as the 5-byte word ``dummy``,
# and ``main.py`` calls ``db.init_db()`` at import time, so the backend
# died at startup with ``sqlite3.DatabaseError: file is not a database``.
# Deleting the dummy from the repo was considered and rejected: a fresh
# checkout — or any non-DB file landing at that path — must not kill
# boot either. Instead, a file that is not a SQLite database is moved
# aside (never deleted) and a fresh database is created in its place.
# A real database is never touched: the header check below only fires
# on files that cannot be SQLite at all, and the retry path only fires
# on corruption errors (``file is not a database`` / malformed image),
# never on transient errors such as ``database is locked``.

_SQLITE_HEADER = b"SQLite format 3\x00"

_CORRUPT_DB_MESSAGES = (
    "file is not a database",
    "database disk image is malformed",
    "file is encrypted or is not a database",
)


def _is_corruption_error(exc: Exception) -> bool:
    """True when a sqlite error means the file itself is not a database."""
    msg = str(exc).lower()
    return any(fragment in msg for fragment in _CORRUPT_DB_MESSAGES)


def _is_corrupt_db_file(path: str) -> bool:
    """True when ``path`` exists but cannot be a SQLite database file.

    A missing file (fresh install) and a 0-byte file (SQLite treats it
    as an empty database) are fine. Any other file must be at least 100
    bytes (the SQLite header size) and start with the SQLite magic
    header. Never raises.
    """
    if path == ":memory:":
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    if not os.path.isfile(path) or st.st_size == 0:
        return False
    if st.st_size < 100:
        return True
    try:
        with open(path, "rb") as fh:
            return fh.read(len(_SQLITE_HEADER)) != _SQLITE_HEADER
    except OSError:
        return False


def _quarantine_corrupt_db(path: str) -> Optional[str]:
    """Move a non-SQLite file out of the way so boot can recover.

    The file is renamed — never deleted — next to the original as
    ``<name>.corrupt-<timestamp>.bak`` (``-wal``/``-shm`` sidecars move
    with it). Returns the backup path, or None when there was nothing
    to move or the move failed. The warning names the file and the
    ``PRIVAGENT_DB_PATH`` setting so the operator can find both.
    """
    if path == ":memory:":
        return None
    try:
        if not os.path.isfile(path):
            return None
    except OSError:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    backup = f"{path}.corrupt-{stamp}.bak"
    suffix = 2
    while os.path.exists(backup):
        backup = f"{path}.corrupt-{stamp}-{suffix}.bak"
        suffix += 1
    try:
        os.rename(path, backup)
        for sidecar in ("-wal", "-shm"):
            try:
                os.rename(path + sidecar, backup + sidecar)
            except OSError:
                pass
    except OSError as exc:
        logger.warning("db: could not move corrupt database file %s aside (%s); boot will fail", path, exc)
        return None
    logger.warning(
        "db: %s is not a valid SQLite database; moved it to %s and creating a fresh database. "
        "To use a different database file, set PRIVAGENT_DB_PATH (currently %r).",
        path, backup, os.environ.get("PRIVAGENT_DB_PATH") or "<unset>",
    )
    return backup


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = _get_db_path(db_path)
    # C1: a non-SQLite file at the path is quarantined before sqlite
    # ever touches it, so init at import time cannot die on it.
    if _is_corrupt_db_file(path):
        _quarantine_corrupt_db(path)
    try:
        return _open_connection(path)
    except sqlite3.DatabaseError as exc:
        # Deeper corruption (valid header, bad pages) only surfaces on
        # first use. Quarantine and retry once — but only for corruption
        # errors, never for transient ones (e.g. "database is locked").
        if not _is_corruption_error(exc):
            raise
        if _quarantine_corrupt_db(path) is None:
            raise
        return _open_connection(path)


def _open_connection(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10.0, factory=_ClosingConnection)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        _enforce_db_file_permissions(path)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise
    return conn


class _ClosingConnection(sqlite3.Connection):
    """A connection that closes when its ``with`` block exits.

    ``sqlite3.Connection.__exit__`` only commits (or rolls back) — it
    never closes the handle. Every ``with get_connection(...)`` site in
    the codebase therefore leaked its handle until the GC collected it.
    On Linux that is invisible (an open file can still be unlinked), but
    on Windows the open handle locks the file: deleting a temp DB at
    test teardown then fails with ``PermissionError: [WinError 32]``.
    Closing on exit makes the handle lifetime match the block.
    """

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


# -- Reusable connections for hot write paths --------------------------------
#
# Latency (measured 2026-12-03 on this VM): a SQLite commit costs ~0 ms
# on an already-open connection, but the FIRST commit on a fresh
# connection costs 25-120 ms — the WAL-header fsync a new writer pays
# before its first transaction is durable. ``get_connection`` opens a
# fresh handle per call, so every checkpoint / message / memory write
# paid that first-commit cost, and the first step of a task looked
# ~70 ms slower than later steps even with the Fernet key warmed
# (see test_first_step_phases_are_small_after_a_cold_key).
#
# ``cached_connection`` keeps one handle per thread per DB path and
# reuses it, so the first-commit cost is paid once per thread, not
# once per write. The handle is a plain ``sqlite3.Connection`` (not
# ``_ClosingConnection``): ``with conn:`` commits but never closes it.
# It is thread-local, so no handle is ever shared across threads
# (``check_same_thread`` stays on). The (device, inode) of the DB file
# is recorded at open time and re-checked on reuse: if the file was
# deleted and recreated, the stale handle (which would keep writing
# to the unlinked inode) is closed and a fresh one opened.
# Only the checkpoint path uses this today; every other caller keeps
# the open-use-close behaviour of ``get_connection``.
_connection_cache = threading.local()


def cached_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Return the calling thread's reusable handle for ``db_path``."""
    path = _get_db_path(db_path)
    cache: dict = getattr(_connection_cache, "by_path", None)
    if cache is None:
        cache = _connection_cache.by_path = {}
    entry = cache.get(path)
    if entry is not None:
        conn, ident = entry
        try:
            st = os.stat(path)
            if (st.st_dev, st.st_ino) == ident:
                return conn
        except OSError:
            pass
        try:
            conn.close()
        except Exception:
            pass
        del cache[path]
    # C1: same recovery as get_connection — a cached handle must never
    # be opened against a non-SQLite file that bypassed init_db.
    if _is_corrupt_db_file(path):
        _quarantine_corrupt_db(path)
    try:
        conn = _open_cached_connection(path)
    except sqlite3.DatabaseError as exc:
        if not _is_corruption_error(exc):
            raise
        if _quarantine_corrupt_db(path) is None:
            raise
        conn = _open_cached_connection(path)
    st = os.stat(path)
    cache[path] = (conn, (st.st_dev, st.st_ino))
    return conn


def _open_cached_connection(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        _enforce_db_file_permissions(path)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise
    return conn


def close_cached_connections() -> None:
    """Close every cached handle for the calling thread (tests/teardown)."""
    cache = getattr(_connection_cache, "by_path", None)
    if not cache:
        return
    for conn, _ident in list(cache.values()):
        try:
            conn.close()
        except Exception:
            pass
    cache.clear()


def warm_connection(db_path: Optional[str] = None) -> None:
    """Warm the calling thread's cached handle, paying its one-time costs now.

    Latency (measured 2026-12-03 on this VM): the first *write* commit
    on a fresh SQLite handle costs 15-30 ms (up to ~120 ms under disk
    load) — the WAL-header fsync a new writer pays — while later
    commits on the same handle cost ~0 ms. An empty transaction does
    NOT pay it (0.0 ms measured); only a real write does. So this runs
    one no-net-effect transaction — insert a scratch row, delete it
    in the same transaction — which writes WAL frames (paying the
    fsync) and leaves zero rows behind. Best-effort: any failure just
    means the first real write pays the cost instead. Callers: the
    loop warm-up (:func:`app.loop_helpers.warm_loop_caches`), so the
    first step's checkpoint measures the write, not the handle warm-up.
    """
    try:
        init_db(db_path)
        conn = cached_connection(db_path)
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_preferences (key, value, updated_at) "
                "VALUES ('__warmup__', '', 0)"
            )
            conn.execute("DELETE FROM user_preferences WHERE key = '__warmup__'")
    except Exception:
        pass


def init_db(db_path: Optional[str] = None) -> None:
    """Initialize SQLite tables if they do not exist.

    C1: corruption that only surfaces at ``executescript`` time (valid
    header, bad pages) quarantines the file and retries once, so the
    ``db.init_db()`` call at ``main.py`` import time cannot kill boot.
    """
    try:
        _init_db_once(db_path)
    except sqlite3.DatabaseError as exc:
        if not _is_corruption_error(exc):
            raise
        if _quarantine_corrupt_db(_get_db_path(db_path)) is None:
            raise
        _init_db_once(db_path)


def _init_db_once(db_path: Optional[str] = None) -> None:
    """Single attempt at creating the schema (see :func:`init_db`)."""
    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                status TEXT DEFAULT 'active'
            );

            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                evidence TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS chat_memory (
                chat_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (chat_id, key),
                FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS user_preferences (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- Stream 2 (CONTRACTS4 §2): conversational WORKING context
            -- (entities discussed in this chat, active watches, last
            -- results). One JSON blob per chat_id. This is short-lived
            -- turn state, deliberately SEPARATE from persistent
            -- personal memory (user_semantic_facts /
            -- long_memory_facts) — the two are never merged, and
            -- nothing here is read as a durable fact.
            CREATE TABLE IF NOT EXISTS working_context (
                chat_id TEXT PRIMARY KEY,
                data TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_semantic_facts (
                id TEXT PRIMARY KEY, category TEXT NOT NULL CHECK(category IN ('personal','retail','coding')),
                fact_key TEXT NOT NULL, fact_value TEXT NOT NULL, created_at REAL NOT NULL,
                expires_at REAL NOT NULL, UNIQUE(category, fact_key)
            );

            -- Task 9: long-term operator memory. Values are Fernet-
            -- encrypted at the accessor layer (see app/long_memory.py),
            -- like semantic facts; provenance is stored, never trusted
            -- page content (source is 'user' or 'task:<id>:confirmed').
            CREATE TABLE IF NOT EXISTS long_memory_facts (
                id TEXT PRIMARY KEY, text TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'general',
                source TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1.0,
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS long_memory_skills (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, steps TEXT NOT NULL,
                domain TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1,
                success_count INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS long_memory_files (
                id TEXT PRIMARY KEY, file_name TEXT NOT NULL, stored_path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL, mime_type TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            -- Task 9: scheduled tasks. next_run_at is advanced when a
            -- job is claimed (see app/scheduler.py); the in-process
            -- runner is best-effort — a restart re-claims anything due.
            CREATE TABLE IF NOT EXISTS scheduled_jobs (
                id TEXT PRIMARY KEY, instruction TEXT NOT NULL,
                schedule TEXT NOT NULL, schedule_kind TEXT NOT NULL,
                cron TEXT, interval_seconds INTEGER,
                status TEXT NOT NULL DEFAULT 'active',
                next_run_at REAL, last_run_at REAL, last_task_id TEXT,
                allowed_domains TEXT NOT NULL DEFAULT '[]',
                long_horizon INTEGER NOT NULL DEFAULT 0,
                -- Stream A: the chat that created the job. A scheduled
                -- run's completion is posted back into THIS chat only
                -- (see scheduler._record_run_completion_sync); NULL
                -- means the origin chat is unknown (pre-migration row).
                conversation_id TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS browser_sessions (
                session_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                origin TEXT NOT NULL,
                primary_tab_id INTEGER,
                child_tab_ids TEXT DEFAULT '[]',
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_activity_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS task_checkpoints (
                task_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                session_id TEXT,
                step_index INTEGER NOT NULL,
                last_url TEXT,
                history TEXT NOT NULL,
                working_memory TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            -- Stream D (RC-LIVE-05): durable terminal task records.
            -- Tasks used to live only in the in-memory hub registry, so
            -- a backend restart lost every record that had never
            -- written a checkpoint — a completed conversational task
            -- (no browser steps, no ask-user pause) vanished entirely
            -- and GET /api/task/{id} 404'd. Every run_task exit now
            -- upserts one row here (see agentLoop._persist_task_record)
            -- AND a terminal checkpoint, so _require can restore the
            -- record from the checkpoint after a restart. The message
            -- is the agent's own summary (already scrubbed for
            -- persistence by the caller); no page text is stored here.
            CREATE TABLE IF NOT EXISTS task_records (
                task_id TEXT PRIMARY KEY,
                chat_id TEXT,
                instruction TEXT NOT NULL,
                state TEXT NOT NULL,
                steps_done INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                intent TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS artifacts (
                artifact_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                filepath TEXT NOT NULL,
                file_format TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                file_size_bytes INTEGER NOT NULL,
                title TEXT NOT NULL,
                summary TEXT,
                metadata TEXT NOT NULL,
                created_at REAL NOT NULL,
                -- 3.3: versioned artifacts. job_id/run_id trace the
                -- run that produced this version; logical_key
                -- ("<task_id>:<format>") groups a version chain;
                -- parent_artifact_id links v(n+1) to v(n); version
                -- counts within the chain; sha256 is the file's
                -- content hash; status is ready (live) / superseded
                -- (old version, file kept) — a deleted artifact has
                -- no row (its tombstone is an audit-log event, see
                -- delete_artifact_and_file); updated_at is the last
                -- row mutation (rename / supersede).
                job_id TEXT,
                run_id TEXT,
                parent_artifact_id TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                logical_key TEXT,
                sha256 TEXT,
                status TEXT NOT NULL DEFAULT 'ready',
                updated_at REAL
            );

            CREATE TABLE IF NOT EXISTS research_packages (
                package_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                topic_title TEXT NOT NULL,
                status TEXT NOT NULL,
                data_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS monitoring_missions (
                id TEXT PRIMARY KEY, conversation_id TEXT, title TEXT NOT NULL,
                target_url TEXT NOT NULL, trigger_type TEXT NOT NULL DEFAULT 'interval',
                schedule_cron TEXT, interval_seconds INTEGER NOT NULL CHECK(interval_seconds >= 60),
                condition_type TEXT NOT NULL DEFAULT 'text_change', condition_params TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'paused', last_run_at REAL, next_run_at REAL,
                last_state_hash TEXT, last_state_json TEXT, last_alert_hash TEXT, last_alert_at REAL,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS monitoring_events (
                id TEXT PRIMARY KEY, mission_id TEXT NOT NULL REFERENCES monitoring_missions(id) ON DELETE CASCADE,
                task_id TEXT, detected_at REAL NOT NULL, title TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL, diff_data TEXT NOT NULL DEFAULT '{}',
                notification_sent INTEGER NOT NULL DEFAULT 0, acknowledged INTEGER NOT NULL DEFAULT 0,
                state_hash TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS mcp_audit (
                id TEXT PRIMARY KEY, tool_name TEXT NOT NULL, input_hash TEXT NOT NULL,
                latency_ms INTEGER NOT NULL, status TEXT NOT NULL, output_hash TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            -- Phase 2 item 2.11 (P2-25 / S7-5/10): append-only
            -- observation history for scheduled jobs. One row per run,
            -- written by the single finalizer
            -- (scheduler._record_run_completion_sync) so the tick and
            -- run-now paths record identically. Rows are never
            -- updated or deleted — the series IS the history (price
            -- over time, title changes). task_id is unique per run,
            -- so the partial index makes a re-finalize after a
            -- restart append nothing (INSERT OR IGNORE), mirroring
            -- the 2.10 outbox dedup.
            CREATE TABLE IF NOT EXISTS observation_runs (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                task_id TEXT,
                run_at REAL NOT NULL,
                outcome TEXT NOT NULL,
                status TEXT,
                kind TEXT,
                price REAL,
                previous_price REAL,
                text_hash TEXT,
                page_title TEXT,
                result_id TEXT,
                observation_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_observation_runs_job ON observation_runs(job_id, run_at ASC);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_observation_runs_task ON observation_runs(task_id) WHERE task_id IS NOT NULL;

            CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id);
            CREATE INDEX IF NOT EXISTS idx_semantic_expiry ON user_semantic_facts(expires_at);
            CREATE INDEX IF NOT EXISTS idx_long_facts_updated ON long_memory_facts(updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_long_skills_updated ON long_memory_skills(updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_scheduled_due ON scheduled_jobs(status, next_run_at);
            CREATE INDEX IF NOT EXISTS idx_chats_updated_at ON chats(updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_sessions_conv ON browser_sessions(conversation_id, last_activity_at DESC);
            CREATE INDEX IF NOT EXISTS idx_checkpoints_conv ON task_checkpoints(conversation_id, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_artifacts_conv ON artifacts(conversation_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_packages_conv ON research_packages(conversation_id, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_packages_task ON research_packages(task_id, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_monitor_due ON monitoring_missions(status, next_run_at);
            CREATE INDEX IF NOT EXISTS idx_monitor_events ON monitoring_events(mission_id, detected_at DESC);
            CREATE INDEX IF NOT EXISTS idx_mcp_audit_created ON mcp_audit(created_at DESC);

            CREATE TABLE IF NOT EXISTS email_monitoring_missions (
                id TEXT PRIMARY KEY,
                conversation_id TEXT,
                account_email TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'gmail',
                frequency_seconds INTEGER NOT NULL DEFAULT 300 CHECK(frequency_seconds >= 60),
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'paused', 'stopped', 'failed')),
                sync_cursor TEXT,
                policy_authorized INTEGER NOT NULL DEFAULT 0,
                dry_run INTEGER NOT NULL DEFAULT 1,
                cleanup_policy_json TEXT NOT NULL DEFAULT '{}',
                notification_policy_json TEXT NOT NULL DEFAULT '{}',
                last_sync_at REAL,
                next_run_at REAL,
                total_processed INTEGER NOT NULL DEFAULT 0,
                unnecessary_detected INTEGER NOT NULL DEFAULT 0,
                moved_to_trash INTEGER NOT NULL DEFAULT 0,
                important_detected INTEGER NOT NULL DEFAULT 0,
                neglected_detected INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS email_classifications (
                id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL REFERENCES email_monitoring_missions(id) ON DELETE CASCADE,
                message_id TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                recipient TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL,
                snippet TEXT NOT NULL DEFAULT '',
                received_at REAL NOT NULL,
                category TEXT NOT NULL CHECK(category IN ('unnecessary', 'important', 'uncertain')),
                subcategory TEXT NOT NULL DEFAULT 'unknown',
                importance_score REAL NOT NULL DEFAULT 0.0,
                unnecessary_confidence REAL NOT NULL DEFAULT 0.0,
                -- M5: 1 when the LLM was attempted and produced no
                -- usable classification (non-JSON even after the
                -- JSON-only retry), so the verdict is a capped
                -- uncertain from the deterministic fallback.
                classifier_degraded INTEGER NOT NULL DEFAULT 0,
                reasoning TEXT NOT NULL,
                deadline TEXT,
                required_action TEXT,
                is_unread INTEGER NOT NULL DEFAULT 1,
                is_replied INTEGER NOT NULL DEFAULT 0,
                action_taken TEXT NOT NULL DEFAULT 'none' CHECK(action_taken IN ('none', 'dry_run_flagged', 'moved_to_trash', 'restored')),
                action_verified INTEGER NOT NULL DEFAULT 0,
                action_timestamp REAL,
                notified INTEGER NOT NULL DEFAULT 0,
                notification_dismissed INTEGER NOT NULL DEFAULT 0,
                raw_headers_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(mission_id, message_id)
            );

            CREATE TABLE IF NOT EXISTS email_audit_log (
                id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL REFERENCES email_monitoring_missions(id) ON DELETE CASCADE,
                message_id TEXT,
                action TEXT NOT NULL,
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS email_notifications (
                id TEXT PRIMARY KEY,
                mission_id TEXT NOT NULL REFERENCES email_monitoring_missions(id) ON DELETE CASCADE,
                message_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                subject TEXT NOT NULL,
                importance_reason TEXT NOT NULL,
                neglect_reason TEXT NOT NULL,
                received_at REAL NOT NULL,
                deadline TEXT,
                recommended_action TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'dismissed', 'resolved')),
                created_at REAL NOT NULL,
                sent_at REAL,
                resolved_at REAL,
                UNIQUE(mission_id, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_email_missions_status ON email_monitoring_missions(status, next_run_at);
            CREATE INDEX IF NOT EXISTS idx_email_class_mission ON email_classifications(mission_id, received_at DESC);
            CREATE INDEX IF NOT EXISTS idx_email_class_category ON email_classifications(mission_id, category);
            CREATE INDEX IF NOT EXISTS idx_email_audit_mission ON email_audit_log(mission_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_email_notif_status ON email_notifications(mission_id, status);
            """
        )
        # Earlier control-center previews created narrower tables. Add only
        # missing columns so persisted missions and events survive upgrades.
        migrations = {
            "monitoring_missions": {
                "conversation_id": "TEXT", "trigger_type": "TEXT NOT NULL DEFAULT 'interval'",
                "schedule_cron": "TEXT", "condition_type": "TEXT NOT NULL DEFAULT 'text_change'",
                "condition_params": "TEXT NOT NULL DEFAULT '{}'", "last_state_json": "TEXT",
                "last_alert_hash": "TEXT", "last_alert_at": "REAL",
                "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
            },
            "monitoring_events": {
                "task_id": "TEXT", "title": "TEXT NOT NULL DEFAULT ''",
                "diff_data": "TEXT NOT NULL DEFAULT '{}'", "notification_sent": "INTEGER NOT NULL DEFAULT 0",
                "state_hash": "TEXT NOT NULL DEFAULT ''",
            },
            "email_classifications": {
                "classifier_degraded": "INTEGER NOT NULL DEFAULT 0",
            },
            "messages": {
                "task_id": "TEXT",
            },
            # 3.3: versioned artifacts (E6 / A-04, A-05, A-14).
            # Additive and idempotent: only missing columns are
            # added, so re-running on an already-migrated DB is a
            # no-op. ADD COLUMN ... DEFAULT backfills pre-existing
            # rows with version=1 / status='ready' — a legacy row is
            # the first (and only) version of its chain, live.
            "artifacts": {
                "job_id": "TEXT",
                "run_id": "TEXT",
                "parent_artifact_id": "TEXT",
                "version": "INTEGER NOT NULL DEFAULT 1",
                "logical_key": "TEXT",
                "sha256": "TEXT",
                "status": "TEXT NOT NULL DEFAULT 'ready'",
                "updated_at": "REAL",
            },
        }
        for table, columns in migrations.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, spec in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
        # 3.3 backfill: updated_at has no column default, so legacy
        # rows get it from created_at. Only NULLs are touched, so
        # the statement is safe to run on every boot.
        conn.execute(
            "UPDATE artifacts SET updated_at = created_at WHERE updated_at IS NULL"
        )
        # 3.3 version-chain indexes. Created here — AFTER the
        # migration above — not in the executescript: on a legacy DB
        # the artifacts table has no logical_key column yet when the
        # script runs, and CREATE INDEX on a missing column fails
        # the whole init. IF NOT EXISTS keeps this idempotent.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_artifacts_logical_key"
            " ON artifacts(logical_key, version DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_artifacts_task_format"
            " ON artifacts(task_id, file_format, version DESC)"
        )


def create_chat(title: Optional[str] = None, db_path: Optional[str] = None) -> dict[str, Any]:
    from .privacy import scrub_persistent
    chat_id = uuid.uuid4().hex
    display_title = scrub_persistent((title or "New Mission").strip())
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO chats (id, title, status) VALUES (?, ?, 'active')",
            (chat_id, display_title),
        )
    return get_chat(chat_id, db_path=db_path) or {"id": chat_id, "title": display_title}


def list_chats(db_path: Optional[str] = None) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, title, created_at, updated_at, status
            FROM chats
            ORDER BY updated_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def format_history_steps(hist: list[dict[str, Any]]) -> list[dict[str, Any]]:
    formatted = []
    for idx, h in enumerate(hist):
        if not isinstance(h, dict):
            continue
        if "role" in h and "action" not in h:
            continue
        action = h.get("action") or {}
        act_type = action.get("type") or "step"
        ev = h.get("evidence") or ""
        narrative = h.get("narrative")
        display = narrative or (f"Step {idx + 1}: {act_type} -> {ev}" if ev else f"Step {idx + 1}: {act_type}")
        formatted.append({
            "stepNum": idx + 1,
            "message": display,
            "action": action,
            "status": h.get("status") or ("verified" if h.get("result_ok") else "failed"),
            "result_ok": bool(h.get("result_ok")),
        })
    return formatted


def get_chat(chat_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at, status FROM chats WHERE id = ?",
            (chat_id,),
        ).fetchone()
        if not row:
            return None
        chat = dict(row)
        messages = get_messages(chat_id, limit=100, db_path=db_path)
        checkpoints = get_checkpoints_for_chat(chat_id, db_path=db_path)

        cp_by_task = {cp["task_id"]: cp for cp in checkpoints if cp.get("task_id")}
        agent_msgs = [m for m in messages if m.get("role") == "agent"]
        for m in agent_msgs:
            tid = m.get("task_id")
            cp = cp_by_task.get(tid) if tid else None
            # Attach steps ONLY by task_id. The old index fallback
            # (cp = checkpoints[idx]) paired a conversational agent
            # message that has no checkpoint — e.g. the "hi" greeting —
            # with whatever checkpoint sat at the same position, so the
            # greeting rendered with a later browser task's steps and a
            # timeline from one turn showed up under another.
            if cp:
                hist = cp.get("history") or []
                m["steps"] = format_history_steps(hist)
                if not m.get("task_id"):
                    m["task_id"] = cp.get("task_id")

        chat["messages"] = messages
        chat["memory"] = get_chat_memory(chat_id, db_path=db_path)
        chat["checkpoints"] = checkpoints
        chat["total_steps"] = sum(len(cp.get("history", [])) for cp in checkpoints)
        return chat


def delete_chat(chat_id: str, db_path: Optional[str] = None) -> bool:
    with get_connection(db_path) as conn:
        cur = conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
        return cur.rowcount > 0


def update_chat_title(chat_id: str, title: str, db_path: Optional[str] = None) -> None:
    from .privacy import scrub_persistent
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE chats SET title = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (scrub_persistent(title.strip()), chat_id),
        )


def touch_chat(chat_id: str, db_path: Optional[str] = None) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE chats SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (chat_id,),
        )


def add_message(
    chat_id: str,
    role: str,
    content: str,
    evidence: Optional[str] = None,
    task_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    from .privacy import scrub_persistent
    content = scrub_persistent(content)
    evidence = scrub_persistent(evidence)
    msg_id = uuid.uuid4().hex
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO messages (id, chat_id, role, content, evidence, task_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            # Task 2: content/evidence are encrypted at rest (scrubbed first,
            # then Fernet-encrypted by secrets_store). Callers keep seeing
            # plaintext via get_messages(); raw SQL sees ciphertext.
            (msg_id, chat_id, role, secrets_store.encrypt_text(content), secrets_store.encrypt_text(evidence), task_id),
        )
        conn.execute(
            "UPDATE chats SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (chat_id,),
        )
    return {
        "id": msg_id,
        "chat_id": chat_id,
        "role": role,
        "content": content,
        "evidence": evidence,
        "task_id": task_id,
    }


#: Sentinel returned by :func:`_decrypt_or_none` when a value cannot be
#: decrypted. ``None`` cannot serve as the signal: ``decrypt_text``
#: legitimately returns ``None`` for a NULL column (e.g. a message
#: with no evidence), and an empty string for ``""``.
_UNDECRYPTABLE: Any = object()


def _decrypt_or_none(value: Any, kind: str, row_id: str) -> Any:
    """Decrypt one encrypted column, or ``_UNDECRYPTABLE`` when the row
    is undecryptable (lost/rotated master key, corrupt data).

    REVIEW (Task 13 audit): Task 13 fixed this failure mode only in
    ``long_memory.list_facts``/``list_skills`` — the same ``ValueError``
    still escaped from every other list read in this module, so ONE
    bad row 500'd ``GET /api/chat/{id}`` (via ``get_chat`` →
    ``get_messages``/``get_chat_memory``), ``GET /api/memory/facts``
    (via ``SemanticMemory.recall``), and the email dashboard (via
    ``get_email_classifications``/``get_email_notifications``).
    Same contract as ``long_memory._decrypt_column``: only the LIST
    read degrades gracefully — the skip is counted by the caller and
    logged with the row id only, never the value. Writes stay
    fail-closed and single-row reads (``get_email_classification_by_message_id``,
    ``get_research_package``-style) still raise rather than silently
    returning a partial row. This helper lives here (not imported
    from ``long_memory``) because ``long_memory`` imports this module.
    """
    try:
        return secrets_store.decrypt_text(value)
    except ValueError:
        logger.warning(
            "db: skipping undecryptable %s row %s "
            "(wrong master key or corrupt data; row kept in the "
            "database, excluded from list results)",
            kind, row_id,
        )
        return _UNDECRYPTABLE


def get_messages(chat_id: str, limit: int = 50, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, chat_id, role, content, evidence, task_id, created_at
            FROM messages
            WHERE chat_id = ?
            ORDER BY created_at ASC, rowid ASC
            LIMIT ?
            """,
            (chat_id, limit),
        ).fetchall()
        # Task 2: decrypt on read; legacy plaintext rows pass through.
        # REVIEW (Task 13 audit): an undecryptable row is skipped,
        # not fatal — one bad row must not 500 the whole transcript.
        result = []
        for r in rows:
            d = dict(r)
            content = _decrypt_or_none(d.get("content"), "message", str(d.get("id") or "?"))
            evidence = _decrypt_or_none(d.get("evidence"), "message", str(d.get("id") or "?"))
            if content is _UNDECRYPTABLE or evidence is _UNDECRYPTABLE:
                continue
            d["content"] = content
            d["evidence"] = evidence
            result.append(d)
        return result


def get_recent_messages(chat_id: str, limit: int = 6, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Return the most recent messages for a chat in chronological order.

    ``get_messages`` keeps the oldest rows when a limit is supplied, which is
    right for a paginated transcript but wrong for conversational context: a
    long chat would replay its first turns forever.
    """
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, chat_id, role, content, evidence, created_at
            FROM messages
            WHERE chat_id = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (chat_id, max(1, int(limit))),
        ).fetchall()
        # Task 2: decrypt on read; legacy plaintext rows pass through.
        # REVIEW (Task 13 audit): an undecryptable row is skipped,
        # not fatal — see get_messages.
        result = []
        for r in reversed(rows):
            d = dict(r)
            content = _decrypt_or_none(d.get("content"), "message", str(d.get("id") or "?"))
            evidence = _decrypt_or_none(d.get("evidence"), "message", str(d.get("id") or "?"))
            if content is _UNDECRYPTABLE or evidence is _UNDECRYPTABLE:
                continue
            d["content"] = content
            d["evidence"] = evidence
            result.append(d)
        return result


def set_chat_memory(chat_id: str, key: str, value: str, db_path: Optional[str] = None) -> None:
    from .privacy import scrub_persistent
    value = scrub_persistent(str(value), key)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO chat_memory (chat_id, key, value)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id, key) DO UPDATE SET value = excluded.value
            """,
            # Task 2: memory values are encrypted at rest.
            (chat_id, key.strip(), secrets_store.encrypt_text(str(value).strip())),
        )


def get_chat_memory(chat_id: str, db_path: Optional[str] = None) -> dict[str, str]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT key, value FROM chat_memory WHERE chat_id = ?",
            (chat_id,),
        ).fetchall()
        # Task 2: decrypt on read; legacy plaintext rows pass through.
        # REVIEW (Task 13 audit): an undecryptable key is dropped, not
        # fatal — one bad row must not 500 get_chat (which calls this)
        # or lose the whole session memory in run_task. The key is
        # logged (operator-chosen label); the value never is.
        out: dict[str, str] = {}
        for r in rows:
            value = _decrypt_or_none(r["value"], "chat_memory", str(r["key"]))
            if value is _UNDECRYPTABLE:
                continue
            out[r["key"]] = value
        return out


def get_user_preferences(db_path: Optional[str] = None) -> dict[str, str]:
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT key, value FROM user_preferences ORDER BY key ASC;").fetchall()
        return {r["key"]: r["value"] for r in rows}


def set_user_preference(key: str, value: str, db_path: Optional[str] = None) -> None:
    from .privacy import classify_sensitivity, Sensitivity
    if classify_sensitivity(str(value), key) >= Sensitivity.RESTRICTED_PII:
        raise ValueError("sensitive facts cannot be stored as preferences")
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO user_preferences (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """,
            (key.strip().lower(), str(value).strip()),
        )
        conn.commit()


def delete_user_preference(key: str, db_path: Optional[str] = None) -> bool:
    with get_connection(db_path) as conn:
        cur = conn.execute("DELETE FROM user_preferences WHERE key = ?;", (key.strip().lower(),))
        conn.commit()
        return cur.rowcount > 0


def save_browser_session(session_dict: dict[str, Any], db_path: Optional[str] = None) -> None:
    sid = session_dict.get("session_id") or session_dict.get("sessionId")
    tid = session_dict.get("task_id") or session_dict.get("taskId")
    cid = session_dict.get("conversation_id") or session_dict.get("conversationId") or ""
    origin = session_dict.get("origin") or "new_task"
    primary_tab_id = session_dict.get("primary_tab_id") if "primary_tab_id" in session_dict else session_dict.get("primaryTabId")
    child_tab_ids = session_dict.get("child_tab_ids") or session_dict.get("childTabIds") or []
    status = session_dict.get("status") or "active"
    created_at = session_dict.get("created_at") or session_dict.get("createdAt") or time.time()
    last_act = session_dict.get("last_activity_at") or session_dict.get("lastActivityAt") or time.time()

    child_json = json.dumps(list(child_tab_ids)) if isinstance(child_tab_ids, (list, set)) else str(child_tab_ids)

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO browser_sessions (session_id, task_id, conversation_id, origin, primary_tab_id, child_tab_ids, status, created_at, last_activity_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                task_id = excluded.task_id,
                primary_tab_id = excluded.primary_tab_id,
                child_tab_ids = excluded.child_tab_ids,
                status = excluded.status,
                last_activity_at = excluded.last_activity_at
            """,
            (sid, tid, cid, origin, primary_tab_id, child_json, status, created_at, last_act),
        )
        conn.commit()


def get_browser_session(session_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM browser_sessions WHERE session_id = ?", (session_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["child_tab_ids"] = json.loads(d.get("child_tab_ids") or "[]")
        except Exception:
            d["child_tab_ids"] = []
        return d


def get_latest_active_session_for_chat(conversation_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM browser_sessions
            WHERE conversation_id = ? AND status IN ('active', 'completed')
            ORDER BY last_activity_at DESC
            LIMIT 1
            """,
            (conversation_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["child_tab_ids"] = json.loads(d.get("child_tab_ids") or "[]")
        except Exception:
            d["child_tab_ids"] = []
        return d


def _json_serializable(obj: Any) -> Any:
    """Recursively convert Pydantic models, dataclasses, sets, and custom types to serializable primitives."""
    if hasattr(obj, "model_dump"):
        return _json_serializable(obj.model_dump())
    if hasattr(obj, "to_dict"):
        return _json_serializable(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): _json_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_serializable(x) for x in obj]
    return obj


def save_task_checkpoint(
    task_id: str,
    conversation_id: str,
    session_id: Optional[str],
    step_index: int,
    last_url: str,
    history: list[dict[str, Any]],
    working_memory: dict[str, Any],
    db_path: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    from .privacy import scrub_persistent, redact_url
    now = time.time()
    # Task 2: checkpoint payloads are encrypted at rest (scrubbed first,
    # then Fernet-encrypted). Legacy plaintext rows still read.
    hist_json = secrets_store.encrypt_text(json.dumps(scrub_persistent(_json_serializable(history))))
    wm_json = secrets_store.encrypt_text(json.dumps(scrub_persistent(_json_serializable(working_memory))))
    last_url = redact_url(last_url)
    # Latency: a caller that writes checkpoints in a loop (the agent
    # loop, one per step) may pass a reusable handle from
    # cached_connection() so the first-commit WAL fsync is paid once,
    # not once per step. ``with conn:`` commits but never closes a
    # plain connection, so a cached handle survives the block.
    if conn is None:
        with get_connection(db_path) as conn:
            _write_task_checkpoint(conn, task_id, conversation_id, session_id, step_index, last_url, hist_json, wm_json, now)
    else:
        with conn:
            _write_task_checkpoint(conn, task_id, conversation_id, session_id, step_index, last_url, hist_json, wm_json, now)


def _write_task_checkpoint(
    conn: sqlite3.Connection,
    task_id: str,
    conversation_id: str,
    session_id: Optional[str],
    step_index: int,
    last_url: str,
    hist_json: str,
    wm_json: str,
    now: float,
) -> None:
    """Execute the checkpoint upsert; the caller owns the transaction."""
    conn.execute(
        """
        INSERT INTO task_checkpoints (task_id, conversation_id, session_id, step_index, last_url, history, working_memory, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_id) DO UPDATE SET
            conversation_id = excluded.conversation_id,
            session_id = excluded.session_id,
            step_index = excluded.step_index,
            last_url = excluded.last_url,
            history = excluded.history,
            working_memory = excluded.working_memory,
            updated_at = excluded.updated_at
        """,
        (task_id, conversation_id, session_id, step_index, last_url, hist_json, wm_json, now),
    )


def get_task_checkpoint(task_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM task_checkpoints WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["history"] = json.loads(secrets_store.decrypt_text(d.get("history") or "[]") or "[]")
        except Exception:
            d["history"] = []
        try:
            d["working_memory"] = json.loads(secrets_store.decrypt_text(d.get("working_memory") or "{}") or "{}")
        except Exception:
            d["working_memory"] = {}
        return d


# ---------------------------------------------------------------------------
# Phase 2 item 2.11 (P2-25 / S7-5/10): append-only observation history.
# One row per scheduled observation run. Never updated, never deleted.
# ---------------------------------------------------------------------------

def record_observation_run(
    job_id: str,
    task_id: str | None,
    outcome: str,
    *,
    status: str | None = None,
    kind: str | None = None,
    price: float | None = None,
    previous_price: float | None = None,
    text_hash: str | None = None,
    page_title: str | None = None,
    result_id: str | None = None,
    observation: dict[str, Any] | None = None,
    db_path: Optional[str] = None,
) -> str | None:
    """Append one observation run row. Idempotent per run: a second
    call with the same task_id inserts nothing (partial UNIQUE index)
    and returns None, so a re-finalize after a restart cannot double
    the history. Returns the new row id, or None on a duplicate."""
    import uuid

    row_id = f"obsrun_{uuid.uuid4().hex[:16]}"
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO observation_runs
               (id, job_id, task_id, run_at, outcome, status, kind,
                price, previous_price, text_hash, page_title,
                result_id, observation_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id, job_id, task_id, time.time(), outcome, status, kind,
                price, previous_price, text_hash, page_title, result_id,
                json.dumps(observation or {}),
            ),
        )
        return row_id if cur.rowcount else None


def list_observation_runs(
    job_id: str, *, limit: int = 100, db_path: Optional[str] = None
) -> list[dict[str, Any]]:
    """The run series for a job, oldest first. The baseline is the
    earliest run — rows[0] — never the latest. run_at ties (two
    runs in the same second) break by insertion order (rowid), not
    by the random row id."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """SELECT * FROM observation_runs
               WHERE job_id = ? ORDER BY run_at ASC, rowid ASC LIMIT ?""",
            (job_id, limit),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["observation"] = json.loads(d.pop("observation_json") or "{}")
        except Exception:
            d["observation"] = {}
        out.append(d)
    return out


def get_observation_baseline(
    job_id: str, *, db_path: Optional[str] = None
) -> dict[str, Any] | None:
    """The earliest recorded run for a job — the watch baseline."""
    runs = list_observation_runs(job_id, limit=1, db_path=db_path)
    return runs[0] if runs else None


def get_observation_run_by_task(
    task_id: str, *, db_path: Optional[str] = None
) -> dict[str, Any] | None:
    """The history row written for one run's task_id, or None."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM observation_runs WHERE task_id = ?", (task_id,)
        ).fetchone()
    if row is None:
        return None
    d = dict(row)
    try:
        d["observation"] = json.loads(d.pop("observation_json") or "{}")
    except Exception:
        d["observation"] = {}
    return d


# ---------------------------------------------------------------------------
# Durable task records (Stream D, RC-LIVE-05)
# ---------------------------------------------------------------------------

def save_task_record(
    task_id: str,
    *,
    chat_id: Optional[str] = None,
    instruction: str = "",
    state: str = "",
    steps_done: int = 0,
    message: str = "",
    intent: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Upsert the durable record for one task run (RC-LIVE-05).

    The hub registry is in-memory only; without this row a backend
    restart loses every task that never wrote a checkpoint. The
    caller (agentLoop._persist_task_record) also writes a terminal
    checkpoint, which is what main._require restores from — this
    table is the queryable record of the outcome (state, steps,
    message, intent) and the source long_memory checks before it
    treats a run as verified.
    """
    init_db(db_path)
    now = time.time()
    # Stream C: instruction/message are user/chat text and may carry
    # PII (a pasted card/OTP/phone, an account address). Scrub first,
    # then Fernet-encrypt at rest — the same pattern messages.content
    # already uses. get_task_record decrypts on read; legacy plaintext
    # rows still read through decrypt_text unchanged.
    from .privacy import scrub_persistent

    instruction = scrub_persistent(instruction or "")
    message = scrub_persistent(message or "")
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO task_records
                (task_id, chat_id, instruction, state, steps_done, message, intent, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                instruction = excluded.instruction,
                state = excluded.state,
                steps_done = excluded.steps_done,
                message = excluded.message,
                intent = excluded.intent,
                updated_at = excluded.updated_at
            """,
            (task_id, chat_id, secrets_store.encrypt_text(instruction), state,
             int(steps_done or 0), secrets_store.encrypt_text(message),
             intent, now, now),
        )
        conn.commit()


def get_task_record(task_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Return the durable record for a task, or None when it never ran here."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM task_records WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    # Stream C: decrypt the Task 2-style encrypted columns (raises on
    # an undecryptable tagged value, like the other single-row reads;
    # legacy plaintext rows pass through decrypt_text unchanged).
    d["instruction"] = secrets_store.decrypt_text(d.get("instruction"))
    d["message"] = secrets_store.decrypt_text(d.get("message"))
    return d


def get_latest_checkpoint_for_chat(conversation_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM task_checkpoints
            WHERE conversation_id = ?
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (conversation_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["history"] = json.loads(secrets_store.decrypt_text(d.get("history") or "[]") or "[]")
        except Exception:
            d["history"] = []
        try:
            d["working_memory"] = json.loads(secrets_store.decrypt_text(d.get("working_memory") or "{}") or "{}")
        except Exception:
            d["working_memory"] = {}
        return d


def get_checkpoints_for_chat(conversation_id: str, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM task_checkpoints
            WHERE conversation_id = ?
            ORDER BY updated_at ASC, rowid ASC
            """,
            (conversation_id,),
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            try:
                d["history"] = json.loads(secrets_store.decrypt_text(d.get("history") or "[]") or "[]")
            except Exception:
                d["history"] = []
            try:
                d["working_memory"] = json.loads(secrets_store.decrypt_text(d.get("working_memory") or "{}") or "{}")
            except Exception:
                d["working_memory"] = {}
            result.append(d)
        return result


# ---------------------------------------------------------------------------
# Artifact Metadata Registry and Storage
# ---------------------------------------------------------------------------

def _artifact_version_value(artifact: dict[str, Any], meta_dict: dict[str, Any]) -> int:
    """Resolve the version column: an explicit ``version`` wins,
    then metadata ``version``, then the 3.1 cumulative ``runs``
    count (a cumulative file's version IS its run count), else 1."""
    for raw in (artifact.get("version"), meta_dict.get("version"), meta_dict.get("runs")):
        if raw is None:
            continue
        try:
            version = int(raw)
        except (TypeError, ValueError):
            continue
        if version >= 1:
            return version
    return 1


def _sha256_of_file(filepath: str) -> Optional[str]:
    """Content hash of an existing artifact file, else None. A
    missing/unreadable file is not an error here — the row still
    registers, and the list API hides it until the file exists."""
    try:
        path = Path(filepath)
        if not path.is_file():
            return None
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def save_artifact(artifact: dict[str, Any], db_path: Optional[str] = None) -> dict[str, Any]:
    """Register or update an artifact deliverable in persistent SQLite storage.

    3.3: a caller that supplies no ``artifact_id`` gets a fresh
    ``art_<uuid4hex>`` id (never a bare hex, never a deterministic
    ``art_<task>_<format>`` id — re-renders are new versions, not
    upserts of the same row). Callers that DO supply an id keep it:
    the cumulative ``scheduled-<job>`` row and the agent-memory
    diagram id are stable by design. Version/status/logical_key
    resolve from explicit keys first, then metadata (so the 3.1
    metadata-derived status/version contract still holds for rows
    saved the old way), then the defaults: version 1, status
    ``completed`` for a newly registered deliverable (the ``ready``
    value is the migration backfill for pre-3.3 rows only).
    """
    from .privacy import scrub_persistent, classify_sensitivity, Sensitivity
    art_id = artifact.get("artifact_id") or f"art_{uuid.uuid4().hex}"
    task_id = artifact.get("task_id") or ""
    conversation_id = artifact.get("conversation_id") or ""
    filename = artifact.get("filename") or f"artifact_{art_id}"
    filepath = artifact.get("filepath") or ""
    if any(classify_sensitivity(str(path)) >= Sensitivity.RESTRICTED_PII for path in (filename, filepath)):
        raise ValueError("artifact paths cannot contain credentials or PII")
    file_format = (artifact.get("file_format") or "bin").lower().strip(".")
    mime_type = artifact.get("mime_type") or "application/octet-stream"
    file_size_bytes = int(artifact.get("file_size_bytes") or 0)
    title = scrub_persistent(artifact.get("title") or filename)
    summary = scrub_persistent(artifact.get("summary") or "")
    meta_dict = artifact.get("metadata") or {}
    meta_json = json.dumps(scrub_persistent(_json_serializable(meta_dict)))
    created_at = float(artifact.get("created_at") or time.time())
    now = time.time()
    version = _artifact_version_value(artifact, meta_dict)
    # 3.1 contract: no explicit status anywhere means a finished
    # deliverable ("completed"); an explicit metadata status (e.g.
    # "draft") is honoured. The 'ready' storage state is only the
    # migration backfill for pre-3.3 rows (see _artifact_row_to_dict,
    # which presents 'ready' as 'completed').
    status = str(artifact.get("status") or meta_dict.get("status") or "completed")
    logical_key = artifact.get("logical_key") or meta_dict.get("logical_key") or None
    job_id = artifact.get("job_id") or meta_dict.get("job_id") or None
    run_id = artifact.get("run_id") or meta_dict.get("run_id") or None
    parent_artifact_id = artifact.get("parent_artifact_id") or None
    sha256 = artifact.get("sha256") or _sha256_of_file(filepath)

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO artifacts (
                artifact_id, task_id, conversation_id, filename, filepath,
                file_format, mime_type, file_size_bytes, title, summary,
                metadata, created_at, job_id, run_id, parent_artifact_id,
                version, logical_key, sha256, status, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(artifact_id) DO UPDATE SET
                task_id = excluded.task_id,
                conversation_id = excluded.conversation_id,
                filename = excluded.filename,
                filepath = excluded.filepath,
                file_format = excluded.file_format,
                mime_type = excluded.mime_type,
                file_size_bytes = excluded.file_size_bytes,
                title = excluded.title,
                summary = excluded.summary,
                metadata = excluded.metadata,
                job_id = excluded.job_id,
                run_id = excluded.run_id,
                parent_artifact_id = excluded.parent_artifact_id,
                version = excluded.version,
                logical_key = excluded.logical_key,
                sha256 = excluded.sha256,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (
                art_id, task_id, conversation_id, filename, filepath,
                file_format, mime_type, file_size_bytes, title, summary,
                meta_json, created_at, job_id, run_id, parent_artifact_id,
                version, logical_key, sha256, status, now,
            ),
        )
        conn.commit()

    return get_artifact(art_id, db_path=db_path) or artifact


def _artifact_dict_with_status_version(d: dict[str, Any]) -> dict[str, Any]:
    """Attach the 3.3 ``status``/``version`` keys to an artifact dict
    read from SQLite. The real columns win; a NULL column (a row
    written by raw SQL against the pre-3.3 schema, or an old DB
    whose migration has not run) falls back to the 3.1 metadata
    derivation. The ``ready`` storage state — the migration backfill
    for pre-3.3 rows — is presented as ``completed``: to every
    reader a live deliverable is a finished deliverable, whichever
    of the two values the row happens to carry."""
    try:
        meta = d.get("metadata") or {}
        if isinstance(meta, str):
            meta = json.loads(meta)
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    d["metadata"] = meta
    raw_status = d.get("status")
    if raw_status in (None, ""):
        raw_status = meta.get("status") or "completed"
    d["status"] = "completed" if raw_status == "ready" else str(raw_status)
    try:
        version = int(d.get("version") or meta.get("version") or meta.get("runs") or 1)
    except (TypeError, ValueError):
        version = 1
    d["version"] = max(1, version)
    return d


def get_artifact(artifact_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Retrieve an artifact by its unique ID."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()
        if not row:
            return None
        return _artifact_dict_with_status_version(dict(row))


def list_task_artifacts(task_id: str, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Retrieve all artifacts generated for a specific task."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at DESC",
            (task_id,),
        ).fetchall()
        return [_artifact_dict_with_status_version(dict(r)) for r in rows]


def list_conversation_artifacts(conversation_id: str, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Retrieve all artifacts associated with a conversation."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM artifacts WHERE conversation_id = ? ORDER BY created_at DESC",
            (conversation_id,),
        ).fetchall()
        return [_artifact_dict_with_status_version(dict(r)) for r in rows]


def delete_artifact(artifact_id: str, db_path: Optional[str] = None) -> bool:
    """Delete an artifact record from the database."""
    with get_connection(db_path) as conn:
        cur = conn.execute("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))
        conn.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# 3.3: Versioned artifacts (E6 / A-04, A-05, A-14)
# ---------------------------------------------------------------------------

def get_current_artifact(
    task_id: str,
    file_format: str,
    *,
    logical_key: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """The live (newest) version of one logical artifact, or None.

    The ``logical_key`` chain is tried first; when a chain has no
    keyed row yet (e.g. a pre-3.3 row registered before keys
    existed), the newest live row for the same (task_id, format)
    with no key is the current version, so the first 3.3 re-render
    of an old artifact becomes v2 with the old row as its parent.
    Superseded versions never count as current."""
    fmt = (file_format or "").lower().strip(".")
    with get_connection(db_path) as conn:
        row = None
        if logical_key:
            row = conn.execute(
                """
                SELECT * FROM artifacts
                WHERE logical_key = ? AND status IN ('ready', 'completed')
                ORDER BY version DESC, created_at DESC LIMIT 1
                """,
                (logical_key,),
            ).fetchone()
        if row is None:
            row = conn.execute(
                """
                SELECT * FROM artifacts
                WHERE task_id = ? AND LOWER(file_format) = ?
                  AND logical_key IS NULL
                  AND status IN ('ready', 'completed')
                ORDER BY version DESC, created_at DESC LIMIT 1
                """,
                (task_id, fmt),
            ).fetchone()
        if row is None:
            return None
        return _artifact_dict_with_status_version(dict(row))


def get_artifact_by_task_format_version(
    task_id: str,
    file_format: str,
    version: Optional[int] = None,
    db_path: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Lookup by ``(task_id, format, version)`` — the stable
    reference for old consumers. ``version=None`` resolves the
    current version; an explicit version resolves that version
    (superseded ones included — an old reference must keep
    resolving after a re-render). A pre-3.3 row addressed by its
    deterministic id (``art_<task>_<format>``) resolves as v1 when
    no versioned row matches, so references stored before 3.3
    never go dangling."""
    fmt = (file_format or "").lower().strip(".")
    with get_connection(db_path) as conn:
        row = None
        if version is not None:
            row = conn.execute(
                """
                SELECT * FROM artifacts
                WHERE task_id = ? AND LOWER(file_format) = ? AND version = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (task_id, fmt, int(version)),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM artifacts
                WHERE task_id = ? AND LOWER(file_format) = ?
                  AND status IN ('ready', 'completed')
                ORDER BY version DESC, created_at DESC LIMIT 1
                """,
                (task_id, fmt),
            ).fetchone()
        if row is not None:
            return _artifact_dict_with_status_version(dict(row))
    # Legacy fallback: the pre-3.3 deterministic id. An explicit
    # version resolves the legacy row as v1 (superseded or not — an
    # old reference must keep resolving); with no version, only a
    # LIVE legacy row counts as current — a superseded one must not
    # come back to life just because its successor was deleted.
    legacy = get_artifact(f"art_{task_id}_{fmt}", db_path=db_path)
    if legacy is None:
        return None
    if version is not None:
        return legacy if legacy.get("version", 1) == int(version) else None
    return legacy if legacy.get("status") != "superseded" else None


def supersede_artifact(artifact_id: str, db_path: Optional[str] = None) -> bool:
    """Mark a live version ``superseded``. The file is KEPT on disk
    and the row stays — only its status changes, so the old version
    remains downloadable by id. A row that is already superseded
    (or missing) is left untouched and the call returns False."""
    now = time.time()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE artifacts SET status = 'superseded', updated_at = ?
            WHERE artifact_id = ? AND status IN ('ready', 'completed')
            """,
            (now, artifact_id),
        )
        conn.commit()
        return cur.rowcount > 0


def list_all_artifact_rows(db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Every artifact row (id, filepath, status) — the startup orphan
    reconciliation's input (3.5 O3). No file-existence filtering here:
    the reconciler needs the dead rows too."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT artifact_id, filepath, status FROM artifacts"
        ).fetchall()
    return [dict(r) for r in rows]


def mark_artifact_missing(artifact_id: str, db_path: Optional[str] = None) -> bool:
    """Mark a live artifact row ``missing`` (3.5 O3).

    NOTE — new status value: ``missing`` is outside the pre-3.5
    vocabulary (``ready``/``completed``/``superseded``). It means
    "the row exists but its file is gone from disk" — neither
    "completed" (a live deliverable) nor "superseded" (replaced by
    a newer version) says that honestly. A ``missing`` row never
    counts as current, never lists (the list already hides
    file-less rows), and is never served. Only a live row is
    marked; an already-superseded or already-missing row is left
    untouched and the call returns False."""
    now = time.time()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE artifacts SET status = 'missing', updated_at = ?
            WHERE artifact_id = ? AND status IN ('ready', 'completed')
            """,
            (now, artifact_id),
        )
        conn.commit()
        return cur.rowcount == 1


def list_artifact_versions(artifact_id: str, db_path: Optional[str] = None) -> Optional[list[dict[str, Any]]]:
    """Version history of one artifact's chain (3.5 O6).

    Every row sharing the artifact's ``logical_key`` (or, for
    pre-3.3 rows with no key, the same task + format), newest version
    first — superseded versions included, so the workspace grid can
    show the full history with each version's status. Returns None
    when the artifact does not exist."""
    row = get_artifact(artifact_id, db_path=db_path)
    if row is None:
        return None
    key = row.get("logical_key")
    with get_connection(db_path) as conn:
        if key:
            rows = conn.execute(
                """
                SELECT * FROM artifacts WHERE logical_key = ?
                ORDER BY version DESC, created_at DESC
                """,
                (key,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM artifacts
                WHERE task_id = ? AND LOWER(file_format) = ?
                ORDER BY version DESC, created_at DESC
                """,
                (row.get("task_id") or "", (row.get("file_format") or "").lower()),
            ).fetchall()
    return [_artifact_dict_with_status_version(dict(r)) for r in rows]


def rename_artifact(
    artifact_id: str,
    *,
    title: Optional[str] = None,
    filename: Optional[str] = None,
    filepath: Optional[str] = None,
    file_size_bytes: Optional[int] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Row half of a rename (the file move itself is the caller's
    job — see the PATCH endpoint). Only the title / filename /
    filepath / size change; version, status, logical_key and
    parentage are untouched, so a rename can never resurrect a
    superseded version: renaming one raises ValueError. A missing
    row raises KeyError."""
    from .privacy import scrub_persistent

    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM artifacts WHERE artifact_id = ?", (artifact_id,)
        ).fetchone()
        if row is None:
            raise KeyError(artifact_id)
        if row["status"] == "superseded":
            raise ValueError("cannot rename a superseded artifact version")
        updates: dict[str, Any] = {"updated_at": time.time()}
        if title is not None:
            updates["title"] = scrub_persistent(title)
        if filename is not None:
            updates["filename"] = filename
        if filepath is not None:
            updates["filepath"] = filepath
        if file_size_bytes is not None:
            updates["file_size_bytes"] = int(file_size_bytes)
        assignments = ", ".join(f"{col} = ?" for col in updates)
        conn.execute(
            f"UPDATE artifacts SET {assignments} WHERE artifact_id = ?",
            (*updates.values(), artifact_id),
        )
        conn.commit()
    updated = get_artifact(artifact_id, db_path=db_path)
    if updated is None:  # pragma: no cover — row existed above
        raise KeyError(artifact_id)
    return updated


def delete_artifact_and_file(
    artifact_id: str, db_path: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """Delete an artifact's row AND its file together (3.3 DELETE).

    The row is deleted first: a crash after the row delete leaves
    an orphan file no API will ever return (no row, no download),
    while the reverse order could leave a live row pointing at a
    deleted file. The file is removed only when it really lives
    inside the artifacts dir — a row pointing outside it (e.g. a
    traversal row) loses its row but never deletes an arbitrary
    path. Returns the deleted row (with ``file_deleted``) or None
    when the row did not exist. The audit tombstone is the
    caller's job: see the DELETE endpoint, which appends an
    ``artifact_deleted`` event to the hash-chained audit log."""
    row = get_artifact(artifact_id, db_path=db_path)
    if row is None:
        return None
    if not delete_artifact(artifact_id, db_path=db_path):
        return None
    file_deleted = False
    filepath = row.get("filepath") or ""
    if _artifact_file_exists_on_disk(filepath):
        try:
            Path(filepath).unlink()
            file_deleted = True
        except OSError:
            logger.warning("artifact file could not be deleted: %s", filepath)
    return {**row, "file_deleted": file_deleted}


# ---------------------------------------------------------------------------
# 3.1: Global artifacts list (GET /api/artifacts)
# ---------------------------------------------------------------------------

ARTIFACTS_PAGE_DEFAULT_LIMIT = 20
ARTIFACTS_PAGE_MAX_LIMIT = 100
ARTIFACT_SORTS = {
    "newest": "created_at DESC",
    "oldest": "created_at ASC",
    "name": "title COLLATE NOCASE ASC, filename COLLATE NOCASE ASC",
    "size": "file_size_bytes DESC, created_at DESC",
}


def _artifact_file_exists_on_disk(filepath: str) -> bool:
    """True only when the artifact file really exists, inside the
    artifacts dir. A row whose file was deleted (or that points
    outside the dir, e.g. a traversal row) is a dead link: it must
    never be listed, downloaded, or previewed."""
    try:
        resolved = Path(filepath or "").resolve()
    except Exception:
        return False
    try:
        resolved.relative_to(ARTIFACTS_DIR.resolve())
    except ValueError:
        return False
    return resolved.is_file()


def _artifact_row_to_dict(row: Any) -> dict[str, Any]:
    # 3.3: status/version now come from the real columns (see
    # _artifact_dict_with_status_version); metadata is only the
    # fallback for rows whose columns are NULL.
    return _artifact_dict_with_status_version(dict(row))


def list_artifacts(
    *,
    file_format: Optional[str] = None,
    conversation_id: Optional[str] = None,
    job_id: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    sort: str = "newest",
    limit: int = ARTIFACTS_PAGE_DEFAULT_LIMIT,
    offset: int = 0,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Paged, filtered list of all artifacts, newest first by default.

    Only rows whose file actually exists on disk (inside
    :data:`ARTIFACTS_DIR`) are returned or counted: ``total`` is the
    count of live rows, and paging slices *after* the dead-link
    exclusion, so a page is never short because a deleted file's row
    occupied a slot. The table is small and file existence is a disk
    check SQLite cannot do, so all matching rows are fetched, then
    filtered in Python, then sliced.
    """
    if sort not in ARTIFACT_SORTS:
        raise ValueError(f"unknown artifact sort: {sort!r}")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = ARTIFACTS_PAGE_DEFAULT_LIMIT
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    limit = max(1, min(ARTIFACTS_PAGE_MAX_LIMIT, limit))
    offset = max(0, offset)

    query = "SELECT * FROM artifacts WHERE 1 = 1"
    params: list[Any] = []
    if file_format:
        query += " AND LOWER(file_format) = LOWER(?)"
        params.append(file_format)
    if conversation_id:
        query += " AND conversation_id = ?"
        params.append(conversation_id)
    if job_id:
        # 3.3: job_id lives in a real column now; the metadata
        # lookup stays so pre-3.3 rows (job_id only in metadata)
        # still match.
        query += " AND (job_id = ? OR json_extract(metadata, '$.job_id') = ?)"
        params.extend([job_id, job_id])
    if status:
        # 3.3: the status column is authoritative. 'ready' is the
        # migration backfill for pre-3.3 rows and is presented as
        # 'completed' (see _artifact_dict_with_status_version), so
        # a 'completed' filter matches both stored values. A NULL
        # column (raw-SQL row, migration not run) falls back to the
        # 3.1 metadata derivation, exactly as the display does.
        query += (
            " AND (COALESCE(status, COALESCE(json_extract(metadata, '$.status'), 'completed')) = ?"
            " OR (status = 'ready' AND ? = 'completed'))"
        )
        params.extend([status, status])
    if q:
        # Escape LIKE wildcards in the user text; ESCAPE '\' makes the
        # backslash an escape in SQLite (it is NOT the default).
        safe_q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{safe_q}%"
        query += (
            " AND (title LIKE ? ESCAPE '\\' OR filename LIKE ? ESCAPE '\\'"
            " OR summary LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern, pattern, pattern])
    query += f" ORDER BY {ARTIFACT_SORTS[sort]}"

    with get_connection(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    live = [
        _artifact_row_to_dict(r)
        for r in rows
        if _artifact_file_exists_on_disk(r["filepath"])
    ]
    total = len(live)
    return {
        "items": live[offset:offset + limit],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


# ---------------------------------------------------------------------------
# Research Knowledge Package Persistence and Management
# ---------------------------------------------------------------------------

def save_research_package(
    package: dict[str, Any],
    conversation_id: str,
    task_id: str,
    status: str = "completed",
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Persist or update a ResearchKnowledgePackage in SQLite."""
    pkg_id = package.get("package_id") or f"pkg_{task_id}"
    topic_obj = package.get("topic") or {}
    topic_title = topic_obj.get("title") if isinstance(topic_obj, dict) else getattr(topic_obj, "title", "Technical Research")
    from .privacy import scrub_persistent
    # Task 2: research payloads are encrypted at rest.
    data_json = secrets_store.encrypt_text(json.dumps(scrub_persistent(_json_serializable(package))))
    topic_title = scrub_persistent(str(topic_title))
    now = time.time()
    created_at = float(package.get("created_at") or now)

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO research_packages (
                package_id, conversation_id, task_id, topic_title,
                status, data_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(package_id) DO UPDATE SET
                conversation_id = excluded.conversation_id,
                task_id = excluded.task_id,
                topic_title = excluded.topic_title,
                status = excluded.status,
                data_json = excluded.data_json,
                updated_at = excluded.updated_at
            """,
            (pkg_id, conversation_id, task_id, str(topic_title), status, data_json, created_at, now),
        )
        conn.commit()
    return get_research_package(pkg_id, db_path=db_path) or package


def get_research_package(package_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Retrieve a research package by its unique package_id."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM research_packages WHERE package_id = ?", (package_id,)).fetchone()
        if not row:
            return None
        res = dict(row)
        try:
            res["data"] = json.loads(secrets_store.decrypt_text(res["data_json"]) or "{}")
        except Exception:
            res["data"] = {}
        return res


def get_latest_package_for_task(task_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Retrieve the most recent research package for a task (3.5 O2).

    The re-export endpoint re-renders an artifact's stored package in
    another format; the package is keyed by task, not by artifact."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM research_packages WHERE task_id = ? ORDER BY updated_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        res = dict(row)
        try:
            res["data"] = json.loads(secrets_store.decrypt_text(res["data_json"]) or "{}")
        except Exception:
            res["data"] = {}
        return res


def get_latest_package_for_chat(conversation_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Retrieve the most recent research package for a conversation."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM research_packages WHERE conversation_id = ? ORDER BY updated_at DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if not row:
            return None
        res = dict(row)
        try:
            res["data"] = json.loads(secrets_store.decrypt_text(res["data_json"]) or "{}")
        except Exception:
            res["data"] = {}
        return res


def list_packages_for_chat(conversation_id: str, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """List all research packages stored for a conversation in reverse chronological order."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM research_packages WHERE conversation_id = ? ORDER BY updated_at DESC",
            (conversation_id,),
        ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["data"] = json.loads(secrets_store.decrypt_text(d["data_json"]) or "{}")
            except Exception:
                d["data"] = {}
            results.append(d)
        return results


# ---------------------------------------------------------------------------
# Email Intelligence Persistence and Audit Logging
# ---------------------------------------------------------------------------

def create_email_mission(
    account_email: str,
    provider: str = "gmail",
    frequency_seconds: int = 300,
    cleanup_policy: Optional[dict[str, Any]] = None,
    notification_policy: Optional[dict[str, Any]] = None,
    conversation_id: Optional[str] = None,
    mission_id: Optional[str] = None,
    policy_authorized: bool = False,
    dry_run: bool = True,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Create or register an email monitoring mission in SQLite."""
    ident = mission_id or f"email_{uuid.uuid4().hex[:12]}"
    now = time.time()
    clean_pol = json.dumps(cleanup_policy or {
        "allow_promotions": True,
        "allow_newsletters": True,
        "allow_notifications": True,
        "min_confidence": 0.80,
        "protected_categories": ["financial", "security", "education", "recruitment", "personal"],
    })
    notif_pol = json.dumps(notification_policy or {
        "notify_deadlines": True,
        "notify_interviews": True,
        "notify_unanswered_important": True,
        "neglect_threshold_seconds": 3600,
    })

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO email_monitoring_missions (
                id, conversation_id, account_email, provider, frequency_seconds,
                status, policy_authorized, dry_run, cleanup_policy_json,
                notification_policy_json, next_run_at, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)
            """,
            (ident, conversation_id, account_email, provider.lower(), frequency_seconds,
             1 if policy_authorized else 0, 1 if dry_run else 0,
             clean_pol, notif_pol, now, now, now),
        )
        # Mirror into monitoring_missions so the shared continuous monitoring loop claims it
        conn.execute(
            """
            INSERT OR REPLACE INTO monitoring_missions (
                id, conversation_id, title, target_url, trigger_type,
                interval_seconds, condition_type, condition_params,
                status, next_run_at, created_at
            )
            VALUES (?, ?, ?, ?, 'interval', ?, 'email_intelligence', '{}', 'active', ?, ?)
            """,
            (ident, conversation_id, f"Email Intelligence ({account_email})",
             f"email://{provider.lower()}/{account_email}", frequency_seconds, now, now),
        )
        conn.commit()

    log_email_audit(
        ident,
        "mission_created",
        {"account_email": account_email, "provider": provider, "frequency_seconds": frequency_seconds},
        db_path=db_path,
    )
    return get_email_mission(ident, db_path=db_path) or {"id": ident, "account_email": account_email}


def get_email_mission(mission_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Retrieve an email monitoring mission by ID."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM email_monitoring_missions WHERE id = ?", (mission_id,)).fetchone()
        if not row:
            return None
        res = dict(row)
        try:
            res["cleanup_policy"] = json.loads(res.get("cleanup_policy_json") or "{}")
        except Exception:
            res["cleanup_policy"] = {}
        try:
            res["notification_policy"] = json.loads(res.get("notification_policy_json") or "{}")
        except Exception:
            res["notification_policy"] = {}
        return res


def list_email_missions(db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """List all email monitoring missions."""
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM email_monitoring_missions ORDER BY created_at DESC").fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["cleanup_policy"] = json.loads(d.get("cleanup_policy_json") or "{}")
            except Exception:
                d["cleanup_policy"] = {}
            try:
                d["notification_policy"] = json.loads(d.get("notification_policy_json") or "{}")
            except Exception:
                d["notification_policy"] = {}
            results.append(d)
        return results


def update_email_mission(mission_id: str, updates: dict[str, Any], db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Update fields on an email monitoring mission and sync with monitoring_missions table."""
    valid_fields = {
        "status", "sync_cursor", "policy_authorized", "dry_run",
        "cleanup_policy_json", "notification_policy_json", "last_sync_at",
        "next_run_at", "total_processed", "unnecessary_detected",
        "moved_to_trash", "important_detected", "neglected_detected",
        "frequency_seconds", "account_email", "provider",
    }
    set_clauses = []
    params = []
    for k, v in updates.items():
        if k in valid_fields:
            set_clauses.append(f"{k} = ?")
            params.append(v)
    if not set_clauses:
        return get_email_mission(mission_id, db_path=db_path)

    set_clauses.append("updated_at = ?")
    now = time.time()
    params.append(now)
    params.append(mission_id)

    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE email_monitoring_missions SET {', '.join(set_clauses)} WHERE id = ?", params)
        if "status" in updates or "next_run_at" in updates or "frequency_seconds" in updates or "account_email" in updates:
            m_set = []
            m_params = []
            if "status" in updates:
                m_set.append("status = ?")
                m_params.append(updates["status"])
            if "next_run_at" in updates:
                m_set.append("next_run_at = ?")
                m_params.append(updates["next_run_at"])
            if "frequency_seconds" in updates:
                m_set.append("interval_seconds = ?")
                m_params.append(updates["frequency_seconds"])
            if "account_email" in updates:
                acc = updates["account_email"]
                m_set.append("title = ?")
                m_params.append(f"Email Intelligence ({acc})")
                m_set.append("target_url = ?")
                m_params.append(f"email://{updates.get('provider', 'gmail')}/{acc}")
            if m_set:
                m_params.append(mission_id)
                conn.execute(f"UPDATE monitoring_missions SET {', '.join(m_set)} WHERE id = ?", m_params)
        conn.commit()

    return get_email_mission(mission_id, db_path=db_path)


def save_email_classification(record: dict[str, Any], db_path: Optional[str] = None) -> dict[str, Any]:
    """Persist or update an email classification record."""
    ident = record.get("id") or f"cls_{uuid.uuid4().hex[:12]}"
    now = time.time()
    # Task 2: sender/subject/snippet/reasoning/headers are encrypted at rest.
    headers_json = secrets_store.encrypt_text(json.dumps(record.get("raw_headers", {})))

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO email_classifications (
                id, mission_id, message_id, thread_id, sender, recipient,
                subject, snippet, received_at, category, subcategory,
                importance_score, unnecessary_confidence, classifier_degraded, reasoning,
                deadline, required_action, is_unread, is_replied,
                action_taken, action_verified, action_timestamp,
                notified, notification_dismissed, raw_headers_json,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mission_id, message_id) DO UPDATE SET
                thread_id = excluded.thread_id,
                sender = excluded.sender,
                recipient = excluded.recipient,
                subject = excluded.subject,
                snippet = excluded.snippet,
                received_at = excluded.received_at,
                category = excluded.category,
                subcategory = excluded.subcategory,
                importance_score = excluded.importance_score,
                unnecessary_confidence = excluded.unnecessary_confidence,
                classifier_degraded = excluded.classifier_degraded,
                reasoning = excluded.reasoning,
                deadline = excluded.deadline,
                required_action = excluded.required_action,
                is_unread = excluded.is_unread,
                is_replied = excluded.is_replied,
                action_taken = excluded.action_taken,
                action_verified = excluded.action_verified,
                action_timestamp = excluded.action_timestamp,
                notified = excluded.notified,
                notification_dismissed = excluded.notification_dismissed,
                raw_headers_json = excluded.raw_headers_json,
                updated_at = excluded.updated_at
            """,
            (
                ident, record["mission_id"], record["message_id"],
                record.get("thread_id", record["message_id"]),
                secrets_store.encrypt_text(record.get("sender", "")),
                secrets_store.encrypt_text(record.get("recipient", "")),
                secrets_store.encrypt_text(record.get("subject", "")),
                secrets_store.encrypt_text(record.get("snippet", "")),
                float(record.get("received_at") or now),
                record.get("category", "uncertain"),
                record.get("subcategory", "unknown"),
                float(record.get("importance_score", 0.0)),
                float(record.get("unnecessary_confidence", 0.0)),
                int(bool(record.get("classifier_degraded", 0))),
                secrets_store.encrypt_text(record.get("reasoning", "")),
                record.get("deadline"), record.get("required_action"),
                int(bool(record.get("is_unread", 1))),
                int(bool(record.get("is_replied", 0))),
                record.get("action_taken", "none"),
                int(bool(record.get("action_verified", 0))),
                record.get("action_timestamp"),
                int(bool(record.get("notified", 0))),
                int(bool(record.get("notification_dismissed", 0))),
                headers_json,
                float(record.get("created_at") or now),
                now,
            ),
        )
        conn.commit()

    return get_email_classification_by_message_id(record["mission_id"], record["message_id"], db_path=db_path) or record


def _decrypt_email_classification_row(d: dict[str, Any]) -> dict[str, Any]:
    """Decrypt the Task 2-encrypted columns of an email-classification row."""
    for field in ("sender", "recipient", "subject", "snippet", "reasoning"):
        d[field] = secrets_store.decrypt_text(d.get(field))
    # M5: surface the degraded flag as a bool (absent on rows written
    # before the column existed — migration backfills 0).
    d["classifier_degraded"] = bool(d.get("classifier_degraded"))
    try:
        d["raw_headers"] = json.loads(secrets_store.decrypt_text(d.get("raw_headers_json") or "{}") or "{}")
    except Exception:
        d["raw_headers"] = {}
    return d


def get_email_classification_by_message_id(mission_id: str, message_id: str, db_path: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Retrieve classification record for a given message ID."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM email_classifications WHERE mission_id = ? AND message_id = ?",
            (mission_id, message_id),
        ).fetchone()
        if not row:
            return None
        return _decrypt_email_classification_row(dict(row))


def get_email_classifications(
    mission_id: str,
    category: Optional[str] = None,
    action_taken: Optional[str] = None,
    limit: int = 100,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List classified emails for a mission with optional category or action filters."""
    query = "SELECT * FROM email_classifications WHERE mission_id = ?"
    params: list[Any] = [mission_id]
    if category:
        query += " AND category = ?"
        params.append(category)
    if action_taken:
        query += " AND action_taken = ?"
        params.append(action_taken)
    query += " ORDER BY received_at DESC LIMIT ?"
    params.append(limit)

    with get_connection(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
        results = []
        for r in rows:
            # REVIEW (Task 13 audit): an undecryptable row is skipped,
            # not fatal — one bad row must not 500 the email dashboard.
            # The single-row getter keeps raising (fail-closed); only
            # this list read degrades. Logged id is the message id.
            try:
                results.append(_decrypt_email_classification_row(dict(r)))
            except ValueError:
                logger.warning(
                    "db: skipping undecryptable email_classification row %s "
                    "(wrong master key or corrupt data; row kept in the "
                    "database, excluded from list results)",
                    str(r["message_id"]),
                )
                continue
        return results


def log_email_audit(
    mission_id: str,
    action: str,
    details: dict[str, Any],
    message_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Record an audit trail event for an email monitoring action."""
    ident = f"aud_{uuid.uuid4().hex[:12]}"
    now = time.time()
    from .privacy import scrub_persistent
    sanitized_details = scrub_persistent(details)
    details_json = json.dumps(sanitized_details)

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO email_audit_log (id, mission_id, message_id, action, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ident, mission_id, message_id, action, details_json, now),
        )
        conn.commit()

    return {"id": ident, "mission_id": mission_id, "action": action, "timestamp": now}


def get_email_audit_logs(mission_id: str, limit: int = 100, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Retrieve chronological audit logs for an email mission."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM email_audit_log WHERE mission_id = ? ORDER BY created_at DESC LIMIT ?",
            (mission_id, limit),
        ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d.get("details_json") or "{}")
            except Exception:
                d["details"] = {}
            results.append(d)
        return results


def save_email_notification(notif: dict[str, Any], db_path: Optional[str] = None) -> dict[str, Any]:
    """Persist an important neglected email notification."""
    ident = notif.get("id") or f"notif_{uuid.uuid4().hex[:12]}"
    now = time.time()

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO email_notifications (
                id, mission_id, message_id, sender, subject,
                importance_reason, neglect_reason, received_at,
                deadline, recommended_action, status, created_at, sent_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent', ?, ?)
            ON CONFLICT(mission_id, message_id) DO UPDATE SET
                importance_reason = excluded.importance_reason,
                neglect_reason = excluded.neglect_reason,
                deadline = excluded.deadline,
                recommended_action = excluded.recommended_action
            """,
            (
                ident, notif["mission_id"], notif["message_id"],
                # Task 2: sender/subject/reasons are encrypted at rest.
                secrets_store.encrypt_text(notif.get("sender", "")),
                secrets_store.encrypt_text(notif.get("subject", "")),
                secrets_store.encrypt_text(notif.get("importance_reason", "")),
                secrets_store.encrypt_text(notif.get("neglect_reason", "")),
                float(notif.get("received_at") or now),
                notif.get("deadline"), notif.get("recommended_action", "Review and respond"),
                now, now,
            ),
        )
        conn.commit()

    return {"id": ident, "message_id": notif["message_id"], "status": "sent"}


def get_email_notifications(
    mission_id: str,
    status: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List notifications for an email mission."""
    query = "SELECT * FROM email_notifications WHERE mission_id = ?"
    params: list[Any] = [mission_id]
    if status:
        query += " AND status = ?"
        params.append(status)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    with get_connection(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
        # Task 2: decrypt on read; legacy plaintext rows pass through.
        # REVIEW (Task 13 audit): an undecryptable row is skipped,
        # not fatal — one bad row must not 500 the email dashboard.
        results = []
        for r in rows:
            d = dict(r)
            bad = False
            for field in ("sender", "subject", "importance_reason", "neglect_reason"):
                value = _decrypt_or_none(d.get(field), "email_notification", str(d.get("message_id") or "?"))
                if value is _UNDECRYPTABLE:
                    bad = True
                    break
                d[field] = value
            if bad:
                continue
            results.append(d)
        return results


def update_email_notification_status(
    notif_id: str,
    status: str,
    db_path: Optional[str] = None,
) -> bool:
    """Update notification status (dismissed / resolved)."""
    now = time.time()
    field = "resolved_at" if status == "resolved" else "sent_at"
    with get_connection(db_path) as conn:
        cur = conn.execute(
            f"UPDATE email_notifications SET status = ?, {field} = ? WHERE id = ?",
            (status, now, notif_id),
        )
        conn.commit()
        return cur.rowcount > 0


def get_email_dashboard_stats(mission_id: str, db_path: Optional[str] = None) -> dict[str, Any]:
    """Aggregate live counts and summary data for the Email Intelligence Dashboard."""
    with get_connection(db_path) as conn:
        mission = conn.execute("SELECT * FROM email_monitoring_missions WHERE id = ?", (mission_id,)).fetchone()
        if not mission:
            return {}

        counts = conn.execute(
            """
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN category = 'unnecessary' THEN 1 ELSE 0 END) as unnecessary_count,
                SUM(CASE WHEN category = 'important' THEN 1 ELSE 0 END) as important_count,
                SUM(CASE WHEN category = 'uncertain' THEN 1 ELSE 0 END) as uncertain_count,
                SUM(CASE WHEN action_taken = 'moved_to_trash' THEN 1 ELSE 0 END) as trashed_count,
                SUM(CASE WHEN action_taken = 'dry_run_flagged' THEN 1 ELSE 0 END) as dry_run_count,
                SUM(CASE WHEN category = 'important' AND is_replied = 1 THEN 1 ELSE 0 END) as handled_count,
                SUM(CASE WHEN category = 'important' AND is_replied = 0 THEN 1 ELSE 0 END) as neglected_count
            FROM email_classifications
            WHERE mission_id = ?
            """,
            (mission_id,),
        ).fetchone()

        m_dict = dict(mission)
        return {
            "mission_id": mission_id,
            "account_email": m_dict.get("account_email"),
            "provider": m_dict.get("provider"),
            "status": m_dict.get("status"),
            "policy_authorized": bool(m_dict.get("policy_authorized")),
            "dry_run": bool(m_dict.get("dry_run")),
            "last_sync_at": m_dict.get("last_sync_at"),
            "next_run_at": m_dict.get("next_run_at"),
            "frequency_seconds": m_dict.get("frequency_seconds"),
            "total_processed": counts["total"] or 0,
            "unnecessary_detected": counts["unnecessary_count"] or 0,
            "moved_to_trash": counts["trashed_count"] or 0,
            "dry_run_flagged": counts["dry_run_count"] or 0,
            "important_detected": counts["important_count"] or 0,
            "important_handled": counts["handled_count"] or 0,
            "neglected_awaiting_attention": counts["neglected_count"] or 0,
            "uncertain_review_required": counts["uncertain_count"] or 0,
        }




