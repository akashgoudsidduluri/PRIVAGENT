"""Phase 3, item 3.5 O2 — unknown format -> 400 + plain-text renderer.

``render_artifact`` used to silently render an unknown format as DOCX
(``RENDERER_REGISTRY.get(clean_fmt, DocxRenderer)``); it now raises
``ValueError``, and the re-export endpoint maps that to HTTP 400.
``txt`` is a supported format via the new TxtRenderer, wired into
format detection and the render loop's extension map. Existing
formats (docx/pdf/pptx/xlsx/md/csv/html) keep rendering.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.loop_research import verify_rendered_artifact
from app.main import ARTIFACTS_DIR, app
from app.research.models import (
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchTopic,
    SourceReference,
)
from app.research.pipeline import detect_all_requested_formats
from app.research.renderers import render_artifact

client = TestClient(app)

_CREATED: list[tuple[str, Path]] = []


def _rich_package() -> ResearchKnowledgePackage:
    pkg = ResearchKnowledgePackage(
        package_id="pkg_p3_35_o2",
        topic=ResearchTopic(
            title="Widget supply chains in 2026",
            objective="Compare widget suppliers on price and reliability",
            scope="Public supplier listings only",
            target_format="txt",
            findings_summary=(
                "Three suppliers list the widget between nine and twelve "
                "currency units; the cheapest ships in five days while the "
                "most reliable ships in two. " * 3
            ),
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


def test_unknown_format_raises_instead_of_silent_docx_fallback(tmp_path: Path):
    pkg = _rich_package()
    with pytest.raises(ValueError, match="unsupported deliverable format"):
        render_artifact(pkg, "odt", str(tmp_path / "out.odt"))
    assert not (tmp_path / "out.odt").exists()
    assert not (tmp_path / "out.docx").exists()


@pytest.mark.parametrize("fmt", ["docx", "pdf", "pptx", "xlsx", "csv", "markdown", "html"])
def test_existing_formats_keep_rendering(fmt: str, tmp_path: Path):
    pkg = _rich_package()
    out = render_artifact(pkg, fmt, str(tmp_path / f"out.{fmt}"))
    assert Path(out).exists() and Path(out).stat().st_size > 0


def test_txt_renders_real_text_content(tmp_path: Path):
    pkg = _rich_package()
    out = render_artifact(pkg, "txt", str(tmp_path / "report.txt"))
    text = Path(out).read_text(encoding="utf-8")
    assert len(text.strip()) >= 200
    assert "Widget supply chains in 2026" in text
    assert "example.com" in text
    assert "nine currency units" in text
    # Plain text: no markdown/html markers.
    assert "# " not in text and "<html" not in text.lower()
    ok, detail = verify_rendered_artifact(out, "txt", pkg)
    assert ok, f"rendered TXT should pass read-back: {detail}"


def test_txt_is_detected_from_instruction():
    assert detect_all_requested_formats("give me the results as a txt file") == ["txt"]
    assert detect_all_requested_formats("export as a plain text file") == ["txt"]


def test_reexport_unknown_format_returns_400():
    res = client.post("/api/artifacts/art_does_not_exist/re-export", json={"format": "odt"})
    assert res.status_code == 400
    assert "unsupported" in res.json()["detail"]


def test_reexport_txt_round_trip(tmp_path: Path):
    task_id = "task_p3_35_o2"
    pkg = _rich_package()
    db.save_research_package(pkg.to_dict(), "chat_35_o2", task_id, status="completed")
    # Seed artifact: render a docx for the same task and register it.
    docx_out = render_artifact(pkg, "docx", str(tmp_path / "seed.docx"))
    seed_path = ARTIFACTS_DIR / task_id / "seed_v1.docx"
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    seed_path.write_bytes(Path(docx_out).read_bytes())
    row = db.save_artifact({
        "task_id": task_id,
        "conversation_id": "chat_35_o2",
        "filename": "seed_v1.docx",
        "filepath": str(seed_path),
        "file_format": "docx",
        "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "file_size_bytes": seed_path.stat().st_size,
        "title": "Widget supply chains in 2026 (DOCX)",
        "summary": "seed artifact",
        "metadata": {},
        "version": 1,
        "logical_key": f"{task_id}:docx",
    })
    _CREATED.append((row["artifact_id"], seed_path))

    res = client.post(
        f"/api/artifacts/{row['artifact_id']}/re-export", json={"format": "txt"}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["file_format"] == "txt"
    assert body["filename"].endswith(".txt")
    txt_path = Path(body["filepath"])
    _CREATED.append((body["artifact_id"], txt_path))
    assert txt_path.exists()
    text = txt_path.read_text(encoding="utf-8")
    assert "example.com" in text and len(text.strip()) >= 200


def test_reexport_missing_artifact_returns_404():
    res = client.post("/api/artifacts/art_does_not_exist/re-export", json={"format": "txt"})
    assert res.status_code == 404
