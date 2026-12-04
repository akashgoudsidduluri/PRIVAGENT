"""Stream C (emergency patch, S3-F1 / A-01): named-topic export routing
and research-package persistence. Targeted tests only, temp DBs/dirs.
"""
from pathlib import Path

import pytest

from app.intent_router import extract_research_topic, is_export_deliverable_directive
from app.research.package_resolver import resolve_target_package
from app import db


NAMED_TOPIC_EXPORTS = [
    ("export the previous FastAPI research as PDF", "pdf"),
    ("export the FastAPI research as PDF", "pdf"),
    ("give me a pdf of the FastAPI research", "pdf"),
]


@pytest.mark.parametrize("instruction,expected_fmt", NAMED_TOPIC_EXPORTS)
def test_named_topic_export_is_export_directive(instruction, expected_fmt):
    is_exp, fmt, _deliv = is_export_deliverable_directive(instruction)
    assert is_exp is True
    assert fmt == expected_fmt


def test_new_subject_pdf_is_not_export_directive():
    # Explicit new subject must NOT match as a pure export — it stays
    # new research + deliverable.
    is_exp, _, _ = is_export_deliverable_directive("generate a pdf about quantum mechanics")
    assert is_exp is False


def test_named_topic_export_does_not_become_new_topic():
    # extract_research_topic strips the named topic: it resolves to
    # the prior package's topic, never "FastAPI research" as new work.
    ctx = {"research_topic": "FastAPI"}
    topic = extract_research_topic("export the FastAPI research as PDF", context=ctx)
    assert topic == "FastAPI"


def test_named_topic_export_routes_to_export_operation():
    from app.intent_router import ResearchOperationType, classify_intent

    ctx = {"is_research": True, "research_topic": "FastAPI"}
    for instruction, expected_fmt in NAMED_TOPIC_EXPORTS:
        cl = classify_intent(instruction, context=ctx)
        assert cl.operation_type == ResearchOperationType.EXPORT_EXISTING_PACKAGE
        assert cl.is_browser is False
        assert cl.requested_format == expected_fmt


def _build_pkg(pkg_id, title):
    from test_deliverable_only_and_continuation import _build_test_package

    return _build_test_package(pkg_id, title)


def test_named_topic_matching_no_package_is_not_silently_exported(tmp_path):
    temp_db = str(tmp_path / "test_nomatch.db")
    db.init_db(db_path=temp_db)
    chat = db.create_chat(title="Mismatch", db_path=temp_db)
    chat_id = chat["id"]
    pkg = _build_pkg("pkg_transformer_01", "Transformer Architecture")
    db.save_research_package(pkg.to_dict(), chat_id, "task_initial", status="completed", db_path=temp_db)

    res = resolve_target_package(
        chat_id, "export the FastAPI research as PDF",
        requested_format="pdf", db_path=temp_db, completed_only=True,
    )
    assert res.package is None
    assert res.resolution_reason == "named_topic_no_match"

    res_match = resolve_target_package(
        chat_id, "export the Transformer research as PDF",
        requested_format="pdf", db_path=temp_db, completed_only=True,
    )
    assert res_match.package is not None
    assert res_match.package["package_id"] == "pkg_transformer_01"


def test_synthesised_package_status_is_not_completed(tmp_path):
    temp_db = str(tmp_path / "test_synth.db")
    db.init_db(db_path=temp_db)
    chat = db.create_chat(title="Empty", db_path=temp_db)
    chat_id = chat["id"]
    ctx = {
        "conversation_history": [
            {"role": "agent", "content": "# FastAPI Overview\n" + ("FastAPI is a modern web framework. " * 10)},
        ],
    }
    res = resolve_target_package(chat_id, "export the previous research as PDF", context=ctx, db_path=temp_db)
    assert res.package is not None
    assert res.package["status"] == "synthesised"


def test_finalize_persists_package_without_explicit_artifact(tmp_path, monkeypatch):
    from app.loop_research import _finalize_research_artifacts

    pkg = _build_pkg("pkg_fastapi_01", "FastAPI")
    saved = {}

    def _capture(package, conversation_id, task_id, status="completed", db_path=None):
        saved.update({"package": package, "status": status, "task_id": task_id})
        return package

    monkeypatch.setattr(db, "save_research_package", _capture)
    wm = {
        "research_knowledge_package": pkg.to_dict(),
        "instruction": "research FastAPI",
    }
    result = _finalize_research_artifacts("task_fastapi", "chat_1", wm, summary_msg="FastAPI summary")
    assert result is None  # no artifact rendered: none was requested
    assert wm.get("artifact_not_requested") is True
    assert saved.get("status") == "completed"
    assert saved.get("task_id") == "task_fastapi"


@pytest.mark.asyncio
async def test_named_topic_export_end_to_end_real_pdf(tmp_path):
    """Completed FastAPI research (package persisted, no file asked for)
    then 'export the FastAPI research as PDF' yields a real PDF."""
    from app.agentLoop import TaskRecord, real_hub, run_task

    temp_db = str(tmp_path / "test_e2e.db")
    db.init_db(db_path=temp_db)
    chat = db.create_chat(title="FastAPI Mission", db_path=temp_db)
    chat_id = chat["id"]
    pkg = _build_pkg("pkg_fastapi_01", "FastAPI")
    db.save_research_package(pkg.to_dict(), chat_id, "task_initial", status="completed", db_path=temp_db)
    db.set_chat_memory(chat_id, "research_topic", "FastAPI", db_path=temp_db)

    instruction = "export the FastAPI research as PDF"
    ctx = {"is_research": True, "research_topic": "FastAPI"}
    task_id = "task_named_export_e2e"
    record = TaskRecord(task_id=task_id, instruction=instruction, state="created", chat_id=chat_id)
    real_hub.tasks[task_id] = record

    old_init_db = db.init_db
    try:
        db.init_db = lambda *args, **kwargs: None
        original_get_conn = db.get_connection
        db.get_connection = lambda p=None: original_get_conn(temp_db)
        await run_task(task_id)
        assert record.state == "completed"
        assert "Deliverable Ready:" in record.message
        assert ".pdf" in record.message.lower()
        arts = db.list_task_artifacts(task_id, db_path=temp_db)
        assert len(arts) >= 1
        art = arts[0]
        assert art["file_format"] == "pdf"
        assert Path(art["filepath"]).exists()
        assert art["file_size_bytes"] > 0
        assert Path(art["filepath"]).read_bytes()[:4] == b"%PDF"
    finally:
        db.get_connection = original_get_conn
        db.init_db = old_init_db
