"""Phase 3, item 3.5 O1 — PPTX read-back parity with DOCX/PDF.

The PPTX branch of ``verify_rendered_artifact`` used to pass on slide
count alone: a deck with slides but no readable text (or no cited
source) was registered as a verified deliverable. It now applies the
same bar as DOCX/PDF: >=200 chars of slide text (text frames + tables,
groups recursed) AND >=1 package source domain. A failed read-back
fails the turn through the existing 2.17 enforcement block in
``completion_verifier`` (the caller drops the artifact / fails the
turn — verified by the existing ``_finalize_research_artifacts``
path, not re-proven here).
"""
from __future__ import annotations

from pathlib import Path

from pptx import Presentation
from pptx.util import Inches

from app.loop_research import verify_rendered_artifact
from app.research.models import (
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchTopic,
    SourceReference,
)

FILLER = (
    "The quick brown fox jumps over the lazy dog. " * 6
    + "Pack my box with five dozen liquor jugs. " * 4
)


def _rich_package() -> ResearchKnowledgePackage:
    pkg = ResearchKnowledgePackage(
        package_id="pkg_p3_35_o1",
        topic=ResearchTopic(
            title="Widget supply chains in 2026",
            objective="Compare widget suppliers on price and reliability",
            scope="Public supplier listings only",
            target_format="pptx",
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


def _manual_pptx(path: Path, texts: list[str]) -> Path:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    for idx, text in enumerate(texts):
        box = slide.shapes.add_textbox(
            Inches(0.8), Inches(0.8 + idx * 1.2), Inches(11.0), Inches(1.0)
        )
        box.text_frame.text = text
    prs.save(str(path))
    return path


def test_good_pptx_passes_read_back(tmp_path: Path):
    from app.research.renderers import render_artifact

    pkg = _rich_package()
    out = render_artifact(pkg, "pptx", str(tmp_path / "report.pptx"))
    ok, detail = verify_rendered_artifact(out, "pptx", pkg)
    assert ok, f"rendered PPTX should pass read-back: {detail}"
    assert "slide" in detail


def test_pptx_with_too_little_text_fails(tmp_path: Path):
    pkg = _rich_package()
    path = _manual_pptx(tmp_path / "short.pptx", ["Hi"])
    ok, detail = verify_rendered_artifact(str(path), "pptx", pkg)
    assert not ok
    assert "too short" in detail


def test_pptx_with_no_source_domain_fails(tmp_path: Path):
    pkg = _rich_package()
    path = _manual_pptx(tmp_path / "nodomain.pptx", [FILLER])
    ok, detail = verify_rendered_artifact(str(path), "pptx", pkg)
    assert not ok
    assert "cites none" in detail
