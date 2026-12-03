"""Test SQLite persistence, session isolation, and chat memory."""
import os
import tempfile
import pytest

from app import db


@pytest.fixture
def temp_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    yield path
    try:
        os.remove(path)
    except OSError:
        pass


def test_init_and_create_chat(temp_db):
    chat = db.create_chat(title="Test Mission", db_path=temp_db)
    assert chat["id"] is not None
    assert chat["title"] == "Test Mission"
    assert chat["status"] == "active"
    assert chat["messages"] == []
    assert chat["memory"] == {}


def test_list_and_delete_chat(temp_db):
    c1 = db.create_chat(title="Chat 1", db_path=temp_db)
    c2 = db.create_chat(title="Chat 2", db_path=temp_db)
    chats = db.list_chats(db_path=temp_db)
    assert len(chats) == 2
    assert {c["id"] for c in chats} == {c1["id"], c2["id"]}

    deleted = db.delete_chat(c1["id"], db_path=temp_db)
    assert deleted is True
    assert db.get_chat(c1["id"], db_path=temp_db) is None
    assert len(db.list_chats(db_path=temp_db)) == 1


def test_messages_persistence(temp_db):
    chat = db.create_chat(title="Chat With Messages", db_path=temp_db)
    cid = chat["id"]

    msg1 = db.add_message(cid, "user", "Hello agent", db_path=temp_db)
    msg2 = db.add_message(cid, "agent", "Hello user", evidence="navigated to google", db_path=temp_db)

    msgs = db.get_messages(cid, db_path=temp_db)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "Hello agent"
    assert msgs[1]["role"] == "agent"
    assert msgs[1]["evidence"] == "navigated to google"


def test_recent_messages_returns_latest_turns_in_order(temp_db):
    chat = db.create_chat(title="Long Chat", db_path=temp_db)
    cid = chat["id"]
    for i in range(8):
        db.add_message(cid, "user", f"question {i}", db_path=temp_db)
        db.add_message(cid, "agent", f"answer {i}", db_path=temp_db)

    recent = db.get_recent_messages(cid, limit=6, db_path=temp_db)
    assert [m["content"] for m in recent] == [
        "question 5", "answer 5", "question 6", "answer 6", "question 7", "answer 7",
    ]
    # The oldest-first transcript helper is unchanged for history display.
    assert db.get_messages(cid, limit=2, db_path=temp_db)[0]["content"] == "question 0"


def test_chat_memory_and_isolation(temp_db):
    c1 = db.create_chat(title="Session 1", db_path=temp_db)
    c2 = db.create_chat(title="Session 2", db_path=temp_db)

    db.set_chat_memory(c1["id"], "selected_product", "Realme 15 Pro", db_path=temp_db)
    db.set_chat_memory(c1["id"], "price", "₹24,999", db_path=temp_db)

    db.set_chat_memory(c2["id"], "selected_product", "Yellow Dress", db_path=temp_db)

    mem1 = db.get_chat_memory(c1["id"], db_path=temp_db)
    mem2 = db.get_chat_memory(c2["id"], db_path=temp_db)

    # Strict isolation: Session 1 does not see Session 2 memory
    assert mem1["selected_product"] == "Realme 15 Pro"
    assert mem1["price"] == "₹24,999"

    assert mem2["selected_product"] == "Yellow Dress"
    assert "price" not in mem2


def test_get_chat_rehydrates_checkpoints_and_steps(temp_db):
    chat = db.create_chat(title="Multi-turn Steps Chat", db_path=temp_db)
    cid = chat["id"]
    tid1 = "task-step-1"
    tid2 = "task-step-2"

    db.add_message(cid, "user", "turn 1 query", task_id=tid1, db_path=temp_db)
    db.save_task_checkpoint(
        task_id=tid1,
        conversation_id=cid,
        session_id="sess-1",
        step_index=2,
        last_url="https://site1.test",
        history=[
            {"action": {"type": "navigate"}, "evidence": "https://site1.test", "result_ok": True},
            {"action": {"type": "click"}, "evidence": "clicked button", "result_ok": True},
        ],
        working_memory={},
        db_path=temp_db,
    )
    db.add_message(cid, "agent", "turn 1 finished", evidence="completed (2 steps)", task_id=tid1, db_path=temp_db)

    db.add_message(cid, "user", "continue", task_id=tid2, db_path=temp_db)
    db.save_task_checkpoint(
        task_id=tid2,
        conversation_id=cid,
        session_id="sess-2",
        step_index=1,
        last_url="https://site2.test",
        history=[
            {"action": {"type": "navigate"}, "evidence": "https://site2.test", "result_ok": True},
        ],
        working_memory={},
        db_path=temp_db,
    )
    db.add_message(cid, "agent", "turn 2 finished", evidence="completed (1 steps)", task_id=tid2, db_path=temp_db)

    chat_detail = db.get_chat(cid, db_path=temp_db)
    assert chat_detail is not None
    assert chat_detail["total_steps"] == 3
    messages = chat_detail["messages"]
    assert len(messages) == 4
    agent_msg1 = messages[1]
    assert agent_msg1["role"] == "agent"
    assert "steps" in agent_msg1
    assert len(agent_msg1["steps"]) == 2
    assert agent_msg1["steps"][0]["message"] == "Step 1: navigate -> https://site1.test"
    assert agent_msg1["steps"][1]["message"] == "Step 2: click -> clicked button"

    agent_msg2 = messages[3]
    assert agent_msg2["role"] == "agent"
    assert "steps" in agent_msg2
    assert len(agent_msg2["steps"]) == 1
    assert agent_msg2["steps"][0]["message"] == "Step 1: navigate -> https://site2.test"



def test_get_chat_steps_attach_only_by_task_id(temp_db):
    """Steps attach ONLY by task_id, never by position. Live failure
    (2026-11-19): a timeline from the previous chat showed in a new
    chat. The backend half: get_chat paired agent messages to
    checkpoints by INDEX when a message had no matching task_id, so a
    conversational greeting (no checkpoint of its own) inherited the
    next browser task's steps and rendered them under the wrong turn.
    A greeting must carry no steps; the browse turn keeps its own."""
    chat = db.create_chat(title="Timeline Leak Chat", db_path=temp_db)
    cid = chat["id"]
    tid_browse = "task-browse-1"

    # Turn 1: a plain greeting — no task, no checkpoint.
    db.add_message(cid, "user", "hi", db_path=temp_db)
    db.add_message(cid, "agent", "Hey there! Great to see you.", db_path=temp_db)
    # Turn 2: a real browser task with a checkpoint.
    db.add_message(cid, "user", "check the price", task_id=tid_browse, db_path=temp_db)
    db.save_task_checkpoint(
        task_id=tid_browse,
        conversation_id=cid,
        session_id="sess-browse",
        step_index=1,
        last_url="https://site3.test",
        history=[
            {"action": {"type": "navigate"}, "evidence": "https://site3.test", "result_ok": True},
        ],
        working_memory={},
        db_path=temp_db,
    )
    db.add_message(cid, "agent", "price is ₹999", task_id=tid_browse, db_path=temp_db)

    detail = db.get_chat(cid, db_path=temp_db)
    assert detail is not None
    messages = detail["messages"]
    assert len(messages) == 4
    greeting = messages[1]
    assert greeting["role"] == "agent"
    assert "steps" not in greeting, greeting
    browse = messages[3]
    assert browse["role"] == "agent"
    assert "steps" in browse
    assert len(browse["steps"]) == 1
    assert browse["steps"][0]["message"] == "Step 1: navigate -> https://site3.test"


def test_user_preferences_vault(temp_db):
    db.set_user_preference("pincode", "500081", db_path=temp_db)
    db.set_user_preference("currency", "INR", db_path=temp_db)
    prefs = db.get_user_preferences(db_path=temp_db)
    assert prefs["pincode"] == "500081"
    assert prefs["currency"] == "INR"

    deleted = db.delete_user_preference("currency", db_path=temp_db)
    assert deleted is True
    prefs_after = db.get_user_preferences(db_path=temp_db)
    assert "currency" not in prefs_after
    assert prefs_after["pincode"] == "500081"


def test_extract_mission_facts():
    from app.agentLoop import extract_mission_facts
    instruction = "Find Realme 15 Pro on Amazon under 25000 to checkout"
    summary = "Found Realme 15 Pro at ₹24,999 on https://www.amazon.in/dp/B0XYZ"
    facts = extract_mission_facts(instruction, summary)

    assert facts["extracted_price"] == "₹24,999"
    assert facts["canonical_url"] == "https://www.amazon.in/dp/B0XYZ"
    assert "Realme 15 Pro" in facts["target_item"]
    assert "under 25000" in facts["core_constraint"]


def test_task_record_scrubs_and_encrypts_pii(temp_db):
    # Stream D (Stream C patch): a pasted card number / OTP in the
    # instruction or message must never persist as raw bytes in the DB
    # file, and the read path must return the scrubbed text.
    card = "4111 2222 3333 4444"
    otp = "849201"
    db.save_task_record(
        "task-pii", chat_id="chat-1",
        instruction=f"pay with card {card} for the order",
        state="completed", steps_done=1,
        message=f"done, OTP was {otp}", db_path=temp_db)
    raw = open(temp_db, "rb").read()
    assert card.encode() not in raw
    assert otp.encode() not in raw
    assert b"4111" not in raw
    rec = db.get_task_record("task-pii", db_path=temp_db)
    assert rec is not None and rec["state"] == "completed"
    assert card not in (rec["instruction"] or "")
    assert otp not in (rec["message"] or "")
    # Legacy plaintext rows still read through unchanged.
    with db.get_connection(temp_db) as conn:
        conn.execute(
            "INSERT INTO task_records (task_id, chat_id, instruction, state, steps_done, message, intent, created_at, updated_at)"
            " VALUES ('task-legacy', 'chat-1', 'plain instruction', 'completed', 1, 'plain message', NULL, 0, 0)")
    legacy = db.get_task_record("task-legacy", db_path=temp_db)
    assert legacy is not None and legacy["instruction"] == "plain instruction"
    assert legacy["message"] == "plain message"


def test_cached_connection_reused_and_warm_leaves_no_rows(temp_db):
    # Latency fix 2026-12-03: the checkpoint path reuses one handle per
    # thread so the first-commit WAL fsync (~15-120 ms on this VM) is
    # paid once, not once per step — see
    # test_first_step_phases_are_small_after_a_cold_key.
    c1 = db.cached_connection(temp_db)
    assert db.cached_connection(temp_db) is c1
    db.warm_connection(temp_db)
    assert db.cached_connection(temp_db) is c1
    with db.get_connection(temp_db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM user_preferences WHERE key='__warmup__'"
        ).fetchone()[0] == 0
    db.save_task_checkpoint(
        task_id="cache-1", conversation_id="default", session_id=None,
        step_index=1, last_url="", history=[],
        working_memory={"instruction": "x"}, db_path=temp_db, conn=c1)
    assert db.get_task_checkpoint("cache-1", db_path=temp_db)["step_index"] == 1
    db.close_cached_connections()
    assert db.cached_connection(temp_db) is not c1
    db.close_cached_connections()

# --- C1: a corrupt / non-SQLite file at the DB path must not kill boot ---
#
# backend/data/privagent.db shipped as the 5-byte word "dummy", and
# main.py calls db.init_db() at import time, so the backend died at
# startup with "file is not a database". Recovery: the file is moved
# aside as <name>.corrupt-<timestamp>.bak (never deleted) and a fresh
# database is created. A real database is never touched.

import glob
import sqlite3


def test_init_db_recovers_from_dummy_file(tmp_path, caplog):
    path = tmp_path / "privagent.db"
    path.write_bytes(b"dummy")
    db.init_db(str(path))
    backups = glob.glob(str(path) + ".corrupt-*.bak")
    assert len(backups) == 1
    assert open(backups[0], "rb").read() == b"dummy"  # quarantined, never deleted
    assert path.read_bytes()[:16] == b"SQLite format 3\x00"
    tables = {
        row[0]
        for row in sqlite3.connect(str(path)).execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {"chats", "messages", "task_records", "scheduled_jobs"} <= tables
    assert "PRIVAGENT_DB_PATH" in caplog.text
    # The recovered DB is usable afterwards.
    chat = db.create_chat(title="After recovery", db_path=str(path))
    assert db.get_chat(chat["id"], db_path=str(path))["title"] == "After recovery"


def test_init_db_recovers_from_valid_header_corrupt_pages(tmp_path):
    # Corruption that only surfaces on first use (valid header, garbage
    # pages) must recover the same way, not raise out of init_db.
    path = tmp_path / "deep.db"
    path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 5000)
    db.init_db(str(path))
    assert len(glob.glob(str(path) + ".corrupt-*.bak")) == 1
    assert path.read_bytes()[:16] == b"SQLite format 3\x00"
    assert db.create_chat(title="Recovered", db_path=str(path))["title"] == "Recovered"


def test_init_db_leaves_real_db_untouched(tmp_path):
    path = tmp_path / "real.db"
    db.init_db(str(path))
    chat = db.create_chat(title="Keep me", db_path=str(path))
    before = path.read_bytes()
    db.init_db(str(path))
    assert path.read_bytes() == before
    assert glob.glob(str(path) + ".corrupt-*.bak") == []
    assert db.get_chat(chat["id"], db_path=str(path))["title"] == "Keep me"


def test_get_connection_recovers_from_dummy_file(tmp_path):
    path = tmp_path / "conn.db"
    path.write_bytes(b"dummy")
    with db.get_connection(str(path)) as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    assert len(glob.glob(str(path) + ".corrupt-*.bak")) == 1


def test_cached_connection_recovers_from_dummy_file(tmp_path):
    # The cached-connection path must not bypass init_db's recovery.
    path = tmp_path / "cached.db"
    path.write_bytes(b"not sqlite at all, longer than 100 bytes" + b"." * 100)
    try:
        conn = db.cached_connection(str(path))
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        db.close_cached_connections()
    assert len(glob.glob(str(path) + ".corrupt-*.bak")) == 1
    assert path.read_bytes()[:16] == b"SQLite format 3\x00"


def test_empty_db_file_is_not_corrupt(tmp_path):
    path = tmp_path / "empty.db"
    path.write_bytes(b"")
    db.init_db(str(path))
    assert glob.glob(str(path) + ".corrupt-*.bak") == []
    assert db.create_chat(title="Empty is fine", db_path=str(path))["title"] == "Empty is fine"
