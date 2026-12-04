"""3.3: Versioned artifacts + rename/delete endpoints (E6 / A-04, A-05, A-14).

Migration backfills version=1 / status='ready' on legacy rows and
is idempotent; new artifacts get ``art_<uuid4hex>`` ids and
``_v<version>`` filenames; a re-render creates v2 and supersedes v1
with its file kept; DELETE removes row + file and leaves an audit
tombstone; PATCH renames title + file atomically and the renamed
file still downloads; lookup by (task_id, format, version) resolves
old references.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app import db
from app.audit import read_events
from app.loop_research import _versioned_filename, register_rendered_artifact
from app.main import ARTIFACTS_DIR, app

client = TestClient(app)

_CREATED: list[tuple[str, Path]] = []


def _write_file(task: str, filename: str, content: bytes = b"3.3-test-bytes") -> Path:
    task_dir = ARTIFACTS_DIR / task
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / filename
    path.write_bytes(content)
    return path


def _save(
    art_id: str | None,
    *,
    task: str,
    chat: str = "chat_33",
    filename: str,
    path: Path,
    fmt: str = "pdf",
    title: str = "Versioned Title",
    version: int | None = None,
    status: str | None = None,
    logical_key: str | None = None,
    metadata: dict | None = None,
) -> dict:
    record: dict = {
        "task_id": task,
        "conversation_id": chat,
        "filename": filename,
        "filepath": str(path),
        "file_format": fmt,
        "mime_type": "application/octet-stream",
        "file_size_bytes": path.stat().st_size if path.exists() else 0,
        "title": title,
        "summary": "3.3 test artifact",
        "metadata": metadata or {},
        "created_at": 1_700_000_000.0,
    }
    if art_id is not None:
        record["artifact_id"] = art_id
    if version is not None:
        record["version"] = version
    if status is not None:
        record["status"] = status
    if logical_key is not None:
        record["logical_key"] = logical_key
    row = db.save_artifact(record)
    _CREATED.append((row["artifact_id"], path))
    return row


def _cleanup() -> None:
    for art_id, path in _CREATED:
        path.unlink(missing_ok=True)
        db.delete_artifact(art_id)
    _CREATED.clear()


def test_migration_backfills_legacy_rows_and_is_idempotent(tmp_path):
    """A DB created with the pre-3.3 artifacts schema gains the 8
    new columns on init_db, legacy rows backfill version=1 /
    status='ready' / updated_at=created_at, and a second init_db
    changes nothing."""
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE artifacts (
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
            created_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO artifacts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "art_legacy_33", "task_33_legacy", "chat_33", "legacy.pdf",
            "/nonexistent/legacy.pdf", "pdf", "application/pdf", 4,
            "Legacy", "", "{}", 1_700_000_000.0,
        ),
    )
    conn.commit()
    conn.close()

    db.init_db(str(legacy_db))
    with sqlite3.connect(str(legacy_db)) as check:
        cols = {row[1] for row in check.execute("PRAGMA table_info(artifacts)")}
        for expected in (
            "job_id", "run_id", "parent_artifact_id", "version",
            "logical_key", "sha256", "status", "updated_at",
        ):
            assert expected in cols, f"migration missed column {expected}"
        row = check.execute(
            "SELECT version, status, updated_at, created_at FROM artifacts"
            " WHERE artifact_id = 'art_legacy_33'"
        ).fetchone()
    assert row[0] == 1, "legacy row must backfill version=1"
    assert row[1] == "ready", "legacy row must backfill status='ready'"
    assert row[2] == row[3] == 1_700_000_000.0, "updated_at must backfill from created_at"

    # Idempotent: a second run leaves the backfilled values alone.
    db.init_db(str(legacy_db))
    with sqlite3.connect(str(legacy_db)) as check:
        row2 = check.execute(
            "SELECT version, status, updated_at FROM artifacts"
            " WHERE artifact_id = 'art_legacy_33'"
        ).fetchone()
    assert row2 == (1, "ready", 1_700_000_000.0)

    # The display layer presents a backfilled 'ready' row as a
    # finished deliverable, exactly as 3.1 did.
    legacy = db.get_artifact("art_legacy_33", db_path=str(legacy_db))
    assert legacy is not None
    assert legacy["version"] == 1
    assert legacy["status"] == "completed"


def test_new_artifacts_get_uuid_ids_and_sha256():
    path = _write_file("task_33_ids", "ids.pdf", b"uuid-id-bytes")
    try:
        row = _save(None, task="task_33_ids", filename="ids.pdf", path=path)
        art_id = row["artifact_id"]
        assert art_id.startswith("art_"), art_id
        suffix = art_id[len("art_"):]
        assert len(suffix) == 32 and all(c in "0123456789abcdef" for c in suffix), art_id
        assert row["sha256"] == hashlib.sha256(b"uuid-id-bytes").hexdigest()
        row2 = _save(None, task="task_33_ids", filename="ids.pdf", path=path)
        assert row2["artifact_id"] != art_id, "two saves must not share an id"
        # An explicit id is still honoured (cumulative rows, memory
        # diagram, and every pre-3.3 caller rely on it).
        row3 = _save("art_explicit_33", task="task_33_ids", filename="ids.pdf", path=path)
        assert row3["artifact_id"] == "art_explicit_33"
    finally:
        _cleanup()


def test_versioned_filename_helper():
    assert _versioned_filename("report", 2, ".docx") == "report_v2.docx"
    assert _versioned_filename("Research_Report", 1, ".pdf") == "Research_Report_v1.pdf"


def test_rerender_creates_v2_supersedes_v1_file_kept():
    task = "task_33_ver"
    try:
        v1_path = _write_file(task, "Report_v1.pdf", b"version-one-bytes")
        v1 = register_rendered_artifact(
            task_id=task, conversation_id="chat_33", out_file=v1_path,
            file_format="pdf", mime_type="application/pdf",
            title="Report (PDF)", summary="first render", metadata={},
            logical_key=f"{task}:pdf", version=1,
        )
        _CREATED.append((v1["artifact_id"], v1_path))
        assert v1["artifact_id"].startswith("art_")
        assert v1["filename"] == "Report_v1.pdf"
        assert v1["version"] == 1
        assert v1["status"] == "completed"
        assert v1["logical_key"] == f"{task}:pdf"
        assert v1["parent_artifact_id"] is None

        v2_path = _write_file(task, "Report_v2.pdf", b"version-two-bytes")
        v2 = register_rendered_artifact(
            task_id=task, conversation_id="chat_33", out_file=v2_path,
            file_format="pdf", mime_type="application/pdf",
            title="Report (PDF)", summary="second render", metadata={},
            logical_key=f"{task}:pdf", version=2,
            parent_artifact_id=v1["artifact_id"],
        )
        _CREATED.append((v2["artifact_id"], v2_path))
        assert v2["version"] == 2
        assert v2["filename"] == "Report_v2.pdf"
        assert v2["parent_artifact_id"] == v1["artifact_id"]
        assert v2["status"] == "completed"

        v1_after = db.get_artifact(v1["artifact_id"])
        assert v1_after is not None
        assert v1_after["status"] == "superseded"
        # The old version's file is KEPT and still downloadable.
        assert v1_path.exists()
        assert v1_path.read_bytes() == b"version-one-bytes"
        res = client.get(f"/api/artifacts/{v1['artifact_id']}/download")
        assert res.status_code == 200
        assert res.content == b"version-one-bytes"
        res2 = client.get(f"/api/artifacts/{v2['artifact_id']}/download")
        assert res2.status_code == 200
        assert res2.content == b"version-two-bytes"
    finally:
        _cleanup()


def test_delete_removes_row_and_file_and_leaves_tombstone():
    task = "task_33_del"
    path = _write_file(task, "doomed.pdf", b"doomed-bytes")
    try:
        row = _save("art_33_doomed", task=task, filename="doomed.pdf", path=path)
        art_id = row["artifact_id"]
        res = client.delete(f"/api/artifacts/{art_id}")
        assert res.status_code == 200
        body = res.json()
        assert body["deleted"] == art_id
        assert body["file_deleted"] is True
        assert body["audit_event"] == "artifact_deleted"
        assert db.get_artifact(art_id) is None
        assert not path.exists()
        assert client.get(f"/api/artifacts/{art_id}").status_code == 404
        assert client.get(f"/api/artifacts/{art_id}/download").status_code == 404
        # Tombstone: an artifact_deleted event naming this id in the
        # hash-chained audit log (no new audit table).
        events = read_events(event="artifact_deleted", limit=100)
        assert any(art_id in (e.get("summary") or "") for e in events), (
            "no artifact_deleted tombstone for " + art_id
        )
        # Deleting twice is a clean 404, not a 500.
        assert client.delete(f"/api/artifacts/{art_id}").status_code == 404
        assert client.delete("/api/artifacts/art_33_never_existed").status_code == 404
    finally:
        _cleanup()


def test_patch_renames_title_and_file_atomically_and_downloads():
    task = "task_33_ren"
    path = _write_file(task, "Original.pdf", b"rename-me-bytes")
    try:
        row = _save("art_33_ren", task=task, filename="Original.pdf", path=path)
        art_id = row["artifact_id"]
        res = client.patch(
            f"/api/artifacts/{art_id}",
            json={"title": "Renamed Title", "filename": "Renamed_v1.pdf"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["title"] == "Renamed Title"
        assert body["filename"] == "Renamed_v1.pdf"
        assert body["version"] == 1, "a rename must not bump the version"
        assert body["status"] == "completed", "a rename must not change status"
        new_path = ARTIFACTS_DIR / task / "Renamed_v1.pdf"
        assert not path.exists(), "old file must be gone"
        assert new_path.exists()
        assert new_path.read_bytes() == b"rename-me-bytes"
        # The renamed file still downloads under its new name.
        dl = client.get(f"/api/artifacts/{art_id}/download")
        assert dl.status_code == 200
        assert dl.content == b"rename-me-bytes"
        assert "Renamed_v1.pdf" in dl.headers.get("content-disposition", "")
        _CREATED.append((art_id, new_path))
    finally:
        _cleanup()


def test_patch_title_only_and_rejections():
    task = "task_33_ren2"
    path = _write_file(task, "TitleOnly.pdf", b"title-only-bytes")
    try:
        row = _save("art_33_ren2", task=task, filename="TitleOnly.pdf", path=path)
        art_id = row["artifact_id"]
        res = client.patch(f"/api/artifacts/{art_id}", json={"title": "Only Title"})
        assert res.status_code == 200
        assert res.json()["title"] == "Only Title"
        assert res.json()["filename"] == "TitleOnly.pdf"
        assert path.exists(), "title-only rename must not move the file"
        # Nothing to rename.
        assert client.patch(f"/api/artifacts/{art_id}", json={}).status_code == 422
        # Traversal, extension change, and unknown ids are refused.
        assert client.patch(
            f"/api/artifacts/{art_id}", json={"filename": "../evil.pdf"}
        ).status_code == 422
        assert client.patch(
            f"/api/artifacts/{art_id}", json={"filename": "TitleOnly.docx"}
        ).status_code == 422
        assert client.patch(
            "/api/artifacts/art_33_never_existed", json={"title": "Nope"}
        ).status_code == 404
    finally:
        _cleanup()


def test_patch_superseded_version_is_refused():
    task = "task_33_sup"
    try:
        v1_path = _write_file(task, "Sup_v1.pdf", b"sup-one")
        v1 = register_rendered_artifact(
            task_id=task, conversation_id="chat_33", out_file=v1_path,
            file_format="pdf", mime_type="application/pdf",
            title="Sup (PDF)", summary="v1", metadata={},
            logical_key=f"{task}:pdf", version=1,
        )
        _CREATED.append((v1["artifact_id"], v1_path))
        v2_path = _write_file(task, "Sup_v2.pdf", b"sup-two")
        v2 = register_rendered_artifact(
            task_id=task, conversation_id="chat_33", out_file=v2_path,
            file_format="pdf", mime_type="application/pdf",
            title="Sup (PDF)", summary="v2", metadata={},
            logical_key=f"{task}:pdf", version=2,
            parent_artifact_id=v1["artifact_id"],
        )
        _CREATED.append((v2["artifact_id"], v2_path))
        assert db.get_artifact(v1["artifact_id"])["status"] == "superseded"
        # A rename must not resurrect the superseded version.
        res = client.patch(
            f"/api/artifacts/{v1['artifact_id']}",
            json={"title": "Resurrected?", "filename": "Resurrected.pdf"},
        )
        assert res.status_code == 409
        assert v1_path.exists(), "refused rename must not move the file"
        assert db.get_artifact(v1["artifact_id"])["status"] == "superseded"
        assert db.get_artifact(v1["artifact_id"])["title"] == "Sup (PDF)"
    finally:
        _cleanup()


def test_lookup_by_task_format_version_resolves_old_references():
    task = "task_33_lookup"
    try:
        v1_path = _write_file(task, "Look_v1.pdf", b"look-one")
        v1 = register_rendered_artifact(
            task_id=task, conversation_id="chat_33", out_file=v1_path,
            file_format="pdf", mime_type="application/pdf",
            title="Look (PDF)", summary="v1", metadata={},
            logical_key=f"{task}:pdf", version=1,
        )
        _CREATED.append((v1["artifact_id"], v1_path))
        v2_path = _write_file(task, "Look_v2.pdf", b"look-two")
        v2 = register_rendered_artifact(
            task_id=task, conversation_id="chat_33", out_file=v2_path,
            file_format="pdf", mime_type="application/pdf",
            title="Look (PDF)", summary="v2", metadata={},
            logical_key=f"{task}:pdf", version=2,
            parent_artifact_id=v1["artifact_id"],
        )
        _CREATED.append((v2["artifact_id"], v2_path))
        assert db.get_artifact_by_task_format_version(task, "pdf", 1)["artifact_id"] == v1["artifact_id"]
        assert db.get_artifact_by_task_format_version(task, "pdf", 2)["artifact_id"] == v2["artifact_id"]
        # No version = the current version; superseded v1 still resolves.
        assert db.get_artifact_by_task_format_version(task, "pdf")["artifact_id"] == v2["artifact_id"]
        assert db.get_artifact_by_task_format_version(task, "pdf", 9) is None
        res = client.get(f"/api/artifacts/by-task/{task}/pdf", params={"version": 1})
        assert res.status_code == 200
        assert res.json()["artifact_id"] == v1["artifact_id"]
        res = client.get(f"/api/artifacts/by-task/{task}/pdf")
        assert res.status_code == 200
        assert res.json()["artifact_id"] == v2["artifact_id"]
        assert client.get(f"/api/artifacts/by-task/{task}/docx").status_code == 404

        # Gateway review (3.3): deleting the current version must
        # not resurrect the superseded one as "current" — an
        # explicit version still resolves it, but version=None does not.
        assert client.delete(f"/api/artifacts/{v2['artifact_id']}").status_code == 200
        assert db.get_artifact_by_task_format_version(task, "pdf") is None
        assert db.get_artifact_by_task_format_version(task, "pdf", 1)["artifact_id"] == v1["artifact_id"]
        assert client.get(f"/api/artifacts/by-task/{task}/pdf").status_code == 404

        # Legacy reference: a pre-3.3 deterministic id still resolves.
        legacy_path = _write_file(task, "Legacy.pdf", b"legacy-bytes")
        legacy = _save(f"art_{task}_pdf", task=task, filename="Legacy.pdf", path=legacy_path)
        assert db.get_artifact_by_task_format_version(task, "pdf", 1)["artifact_id"] in {
            v1["artifact_id"], legacy["artifact_id"]
        }
        assert client.get(f"/api/artifacts/art_{task}_pdf").status_code == 200
    finally:
        _cleanup()


def test_list_returns_real_version_column():
    task = "task_33_list"
    try:
        # A metadata version (3.1) is folded into the real column by
        # save_artifact, so the grid badge reads the column.
        p_ver = _write_file(task, "ver.pdf", b"v")
        _save("art_33_list_ver", task=task, filename="ver.pdf", path=p_ver,
              metadata={"version": 3})
        p_runs = _write_file(task, "runs.md", b"r", )
        _save("art_33_list_runs", task=task, filename="runs.md", path=p_runs,
              fmt="markdown", metadata={"runs": 7})
        p_draft = _write_file(task, "draft.pdf", b"d")
        _save("art_33_list_draft", task=task, filename="draft.pdf", path=p_draft,
              metadata={"status": "draft"})
        items = {
            a["artifact_id"]: a
            for a in client.get(
                "/api/artifacts", params={"conversation_id": "chat_33"}
            ).json()["items"]
            if a["artifact_id"].startswith("art_33_list_")
        }
        assert items["art_33_list_ver"]["version"] == 3
        assert items["art_33_list_runs"]["version"] == 7
        assert items["art_33_list_draft"]["status"] == "draft"
        # The column filter honours the metadata status too.
        assert {a["artifact_id"] for a in client.get(
            "/api/artifacts",
            params={"conversation_id": "chat_33", "status": "draft"},
        ).json()["items"]} == {"art_33_list_draft"}
    finally:
        _cleanup()
