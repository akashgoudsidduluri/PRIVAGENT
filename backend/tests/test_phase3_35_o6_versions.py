"""Phase 3, item 3.5 O6 (backend) — per-artifact version history endpoint.

GET /api/artifacts/{id}/versions returns every row sharing the
artifact's logical key, newest version first, superseded versions
included with their status — the data the workspace grid's Versions
view renders. The re-export endpoint itself (POST
/api/artifacts/{id}/re-export) was covered in O2; here it is used
to produce a real v2 so the history has two entries.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import ARTIFACTS_DIR, app
from app.research.models import (
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchTopic,
    SourceReference,
)

client = TestClient(app)

_CREATED: list[tuple[str, Path]] = []


def _rich_package() -> ResearchKnowledgePackage:
    pkg = ResearchKnowledgePackage(
        package_id="pkg_p3_35_o6",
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


@pytest.fixture(autouse=True)
def _isolate():
    yield
    for art_id, path in _CREATED:
        path.unlink(missing_ok=True)
        db.delete_artifact(art_id)
    _CREATED.clear()


def test_versions_endpoint_lists_superseded_history():
    task_id = "task_p3_35_o6"
    pkg = _rich_package()
    db.save_research_package(pkg.to_dict(), "chat_35_o6", task_id, status="completed")
    task_dir = ARTIFACTS_DIR / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    v1_path = task_dir / "report_v1.docx"
    v1_path.write_bytes(b"v1-bytes")
    v1 = db.save_artifact({
        "task_id": task_id,
        "conversation_id": "chat_35_o6",
        "filename": "report_v1.docx",
        "filepath": str(v1_path),
        "file_format": "docx",
        "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "file_size_bytes": v1_path.stat().st_size,
        "title": "Widget supply chains in 2026 (DOCX)",
        "summary": "seed v1",
        "metadata": {},
        "version": 1,
        "logical_key": f"{task_id}:docx",
    })
    _CREATED.append((v1["artifact_id"], v1_path))

    res = client.post(
        f"/api/artifacts/{v1['artifact_id']}/re-export", json={"format": "txt"}
    )
    assert res.status_code == 200, res.text
    txt_row = res.json()
    _CREATED.append((txt_row["artifact_id"], Path(txt_row["filepath"])))

    # Re-exporting the SAME format creates v2 and supersedes v1.
    res = client.post(
        f"/api/artifacts/{v1['artifact_id']}/re-export", json={"format": "docx"}
    )
    assert res.status_code == 200, res.text
    v2_row = res.json()
    assert v2_row["version"] == 2
    _CREATED.append((v2_row["artifact_id"], Path(v2_row["filepath"])))

    res = client.get(f"/api/artifacts/{v2_row['artifact_id']}/versions")
    assert res.status_code == 200, res.text
    versions = res.json()["versions"]
    assert [v["version"] for v in versions] == [2, 1]
    assert versions[0]["status"] == "completed"
    assert versions[1]["status"] == "superseded"
    assert versions[1]["filename"] == "report_v1.docx"

    # The txt re-export is a different chain — not in this history.
    assert all(v["file_format"] == "docx" for v in versions)


def test_versions_endpoint_404_for_unknown_artifact():
    res = client.get("/api/artifacts/art_does_not_exist/versions")
    assert res.status_code == 404
