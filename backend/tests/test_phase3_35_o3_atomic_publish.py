"""Phase 3, item 3.5 O3 — atomic publish + startup orphan reconciliation.

Publish: ``render_artifact`` renders to a temp file in the same
directory, byte-scans it, and only then publishes via temp-file +
``os.replace`` + fsync — a blocked scan or a crash leaves nothing at
the final path and no temp leftovers. Registration:
``register_rendered_artifact`` computes sha256+size from the file on
disk (never trusted from the caller) and, when the caller passes the
hash/size measured right after the read-back gate, fails on any
mismatch; a missing/empty file fails too. Download (and preview)
re-verify stored sha256+size against disk and refuse (409) a tampered
file. Startup reconciliation marks rows whose file is missing
``missing`` (new status — see ``db.mark_artifact_missing``) and logs
unrowed files without deleting anything.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.artifact_reconcile import reconcile_artifact_orphans
from app.loop_research import _file_sha256_and_size, register_rendered_artifact
from app.main import ARTIFACTS_DIR, app
from app.research.artifact_privacy import ArtifactBlockedError
from app.research.models import (
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchTopic,
    SourceReference,
)
from app.research.renderers import render_artifact

client = TestClient(app)

_CREATED: list[tuple[str, Path]] = []


def _rich_package() -> ResearchKnowledgePackage:
    pkg = ResearchKnowledgePackage(
        package_id="pkg_p3_35_o3",
        topic=ResearchTopic(
            title="Widget supply chains in 2026",
            objective="Compare widget suppliers on price and reliability",
            findings_summary="Three suppliers list the widget. " * 10,
        ),
    )
    pkg.add_source(SourceReference(
        source_id="src_1", url="https://example.com/widgets",
        domain="example.com", title="Example widget listings",
    ))
    pkg.add_claim(ResearchClaim(
        claim_id="clm_1",
        statement="Example lists the widget at nine currency units.",
        claim_type="comparison",
        primary_source_id="src_1",
        confidence=0.9,
    ))
    return pkg


def _cleanup() -> None:
    for art_id, path in _CREATED:
        path.unlink(missing_ok=True)
        db.delete_artifact(art_id)
    _CREATED.clear()


@pytest.fixture(autouse=True)
def _isolate():
    yield
    _cleanup()


def _register_kwargs(path: Path, task: str = "task_p3_35_o3") -> dict:
    return {
        "task_id": task,
        "conversation_id": "chat_35_o3",
        "out_file": path,
        "file_format": "txt",
        "mime_type": "text/plain; charset=utf-8",
        "title": "O3 test artifact",
        "summary": "o3 test",
        "metadata": {},
        "logical_key": f"{task}:txt",
        "version": 1,
    }


def test_render_publishes_atomically_no_temp_leftovers(tmp_path: Path):
    pkg = _rich_package()
    out = render_artifact(pkg, "docx", str(tmp_path / "report.docx"))
    assert Path(out).exists() and Path(out).stat().st_size > 0
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".") or ".tmp-" in p.name]
    assert leftovers == [], f"temp files left behind: {leftovers}"
    out_txt = render_artifact(pkg, "txt", str(tmp_path / "report.txt"))
    assert Path(out_txt).exists()
    assert [p for p in tmp_path.iterdir() if ".tmp-" in p.name] == []


def test_blocked_scan_publishes_nothing(tmp_path: Path, monkeypatch):
    def _blocked(_path: str):
        raise ArtifactBlockedError("blocked in test")

    monkeypatch.setattr(
        "app.research.artifact_privacy.check_rendered_artifact", _blocked
    )
    pkg = _rich_package()
    with pytest.raises(ArtifactBlockedError):
        render_artifact(pkg, "txt", str(tmp_path / "report.txt"))
    assert not (tmp_path / "report.txt").exists()
    assert [p for p in tmp_path.iterdir() if ".tmp-" in p.name] == []


def test_registration_stores_verified_hash_and_size(tmp_path: Path):
    path = tmp_path / "report_v1.txt"
    path.write_bytes(b"hello artifact world" * 10)
    row = register_rendered_artifact(**_register_kwargs(path))
    _CREATED.append((row["artifact_id"], path))
    assert row["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert row["file_size_bytes"] == path.stat().st_size


def test_registration_rejects_tampered_file(tmp_path: Path):
    path = tmp_path / "report_v1.txt"
    path.write_bytes(b"hello artifact world" * 10)
    good_sha, good_size = _file_sha256_and_size(path)
    path.write_bytes(b"tampered bytes, different length entirely")
    with pytest.raises(ValueError, match="changed between verification"):
        register_rendered_artifact(
            **_register_kwargs(path),
            expected_sha256=good_sha, expected_size=good_size,
        )


def test_registration_rejects_missing_and_empty_file(tmp_path: Path):
    with pytest.raises(ValueError, match="missing"):
        register_rendered_artifact(**_register_kwargs(tmp_path / "nope.txt"))
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        register_rendered_artifact(**_register_kwargs(empty))


def test_download_of_tampered_file_fails():
    task_id = "task_p3_35_o3_dl"
    task_dir = ARTIFACTS_DIR / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / "report_v1.txt"
    path.write_bytes(b"original bytes for the download test" * 4)
    row = db.save_artifact({
        "task_id": task_id,
        "conversation_id": "chat_35_o3",
        "filename": "report_v1.txt",
        "filepath": str(path),
        "file_format": "txt",
        "mime_type": "text/plain; charset=utf-8",
        "file_size_bytes": path.stat().st_size,
        "title": "O3 download test",
        "summary": "o3 test",
        "metadata": {},
        "version": 1,
        "logical_key": f"{task_id}:txt",
    })
    _CREATED.append((row["artifact_id"], path))
    assert row["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()

    res = client.get(f"/api/artifacts/{row['artifact_id']}/download")
    assert res.status_code == 200
    assert res.content == path.read_bytes()

    path.write_bytes(b"tampered! same-ish but different bytes here!!" * 2)
    res = client.get(f"/api/artifacts/{row['artifact_id']}/download")
    assert res.status_code == 409
    assert "does not match its record" in res.json()["detail"]
    res = client.get(f"/api/artifacts/{row['artifact_id']}/preview")
    assert res.status_code == 409


def test_startup_reconciliation_marks_missing_and_logs_unrowed(tmp_path: Path):
    tmp_db = str(tmp_path / "recon.db")
    db.init_db(db_path=tmp_db)
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    live = art_dir / "live_v1.txt"
    live.write_bytes(b"live file")
    unrowed = art_dir / "orphan_v1.txt"
    unrowed.write_bytes(b"no row points at me")

    def _save(art_id: str, path: Path, status: str) -> None:
        db.save_artifact({
            "artifact_id": art_id,
            "task_id": "task_recon",
            "conversation_id": "chat_recon",
            "filename": path.name,
            "filepath": str(path),
            "file_format": "txt",
            "mime_type": "text/plain; charset=utf-8",
            "file_size_bytes": path.stat().st_size if path.exists() else 0,
            "title": art_id,
            "summary": "recon test",
            "metadata": {},
            "version": 1,
            "status": status,
        }, db_path=tmp_db)

    _save("art_recon_live", live, "completed")
    _save("art_recon_gone", art_dir / "gone_v1.txt", "completed")
    _save("art_recon_old", art_dir / "old_v1.txt", "superseded")

    summary = reconcile_artifact_orphans(art_dir, db_path=tmp_db)
    assert summary["marked_missing"] == ["art_recon_gone"]
    assert summary["unrowed_files"] == [str(unrowed.resolve())]
    assert unrowed.exists(), "unrowed file must be kept, not deleted"

    gone = db.get_artifact("art_recon_gone", db_path=tmp_db)
    assert gone is not None and gone["status"] == "missing"
    assert db.get_artifact("art_recon_live", db_path=tmp_db)["status"] == "completed"
    assert db.get_artifact("art_recon_old", db_path=tmp_db)["status"] == "superseded"
