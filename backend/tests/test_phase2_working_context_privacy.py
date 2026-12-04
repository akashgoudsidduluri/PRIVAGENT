"""Phase 2 item 2.15 (P2-22 / S4-19/20/23): privacy hardening.

- The working_context blob is now Fernet-encrypted at rest
  (secrets_store.encrypt_text, same treatment as the checkpoint path);
  legacy plaintext blobs still read.
- _record_working_context_turn is gated on zero retention exactly like
  _persist_task_record: a zero-retention turn records nothing.
- Bare-name redaction is DEFERRED as a documented decision (names are
  out of scope for persisted blobs) — no name rule is invented here.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from app import agentLoop, config, db
from app.working_context import (
    WorkingContext,
    load_working_context,
    record_entity,
    save_working_context,
)


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = str(tmp_path / "wc-privacy.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    return path


def _raw_data(database, chat_id: str) -> str | None:
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT data FROM working_context WHERE chat_id = ?", (chat_id,)
        ).fetchone()
    return row["data"] if row else None


def test_215_new_blob_is_encrypted_at_rest(database):
    ctx = WorkingContext(chat_id="chat-enc")
    record_entity(ctx, "product", "Aurora X9 earbuds",
                  {"price": 3499.0, "url": "https://example.org/aurora-x9"})
    save_working_context(ctx)
    raw = _raw_data(database, "chat-enc")
    assert raw is not None
    assert raw.startswith("enc:v1:"), "new blobs must be Fernet-encrypted at rest"
    assert "Aurora X9 earbuds" not in raw, "plaintext label must not leak into the stored blob"
    loaded = load_working_context("chat-enc", database)
    assert [e["label"] for e in loaded.entities] == ["Aurora X9 earbuds"]


def test_215_legacy_plaintext_blob_still_reads(database):
    legacy = {"chat_id": "chat-legacy", "entities": [
        {"kind": "product", "label": "Vertex Pro laptop", "turn": 1, "details": {}}],
        "last_results": [], "active_watches": []}
    with db.get_connection(database) as conn:
        conn.execute("INSERT INTO working_context (chat_id, data, updated_at)"
                     " VALUES (?, ?, ?)",
                     ("chat-legacy", json.dumps(legacy), time.time()))
        conn.commit()
    raw = _raw_data(database, "chat-legacy")
    assert raw is not None and not raw.startswith("enc:v1:")
    loaded = load_working_context("chat-legacy", database)
    assert [e["label"] for e in loaded.entities] == ["Vertex Pro laptop"]
    # Re-saving a legacy blob upgrades it to encrypted at rest.
    save_working_context(loaded)
    assert (_raw_data(database, "chat-legacy") or "").startswith("enc:v1:")


def test_215_zero_retention_gates_working_context_recording(database, monkeypatch):
    monkeypatch.setattr(config, "ZERO_RETENTION", True)
    record = SimpleNamespace(
        chat_id="chat-zr", instruction="watch the price",
        message="Watch created.", state="completed",
    )
    agentLoop.real_hub.tasks["task-zr"] = record
    try:
        agentLoop._record_working_context_turn("task-zr")
        assert _raw_data(database, "chat-zr") is None, \
            "zero retention must record nothing into working_context"
    finally:
        agentLoop.real_hub.tasks.pop("task-zr", None)
    # Same turn with retention off records normally.
    monkeypatch.setattr(config, "ZERO_RETENTION", False)
    agentLoop.real_hub.tasks["task-zr"] = record
    try:
        agentLoop._record_working_context_turn("task-zr")
        assert _raw_data(database, "chat-zr") is not None
        assert load_working_context("chat-zr", database).chat_id == "chat-zr"
    finally:
        agentLoop.real_hub.tasks.pop("task-zr", None)
