"""Phase 3, item 3.5 O5 — honest footer wording.

The literal "VERIFIED DELIVERABLE" footer (PDF running header) and
its siblings ("Confidential & Verified" in the PDF/DOCX/HTML
footers, "Verified Technical Intelligence" in the PPTX footer)
claimed verification no render-time step had performed: read-back
verification happens AFTER rendering and is recorded in the artifact
row, not the file. Every renderer now stamps an evidence-tier line
instead — how many sources were cited and how many claims
synthesised — and the test greps the renderer sources plus every
rendered output for the old wording.
"""
from __future__ import annotations

from pathlib import Path

from docx import Document
from pptx import Presentation
from pypdf import PdfReader

from app.research.models import (
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchTopic,
    SourceReference,
)
from app.research.renderers import render_artifact

RENDERERS_DIR = Path(__file__).resolve().parents[1] / "app" / "research" / "renderers"


def _rich_package() -> ResearchKnowledgePackage:
    pkg = ResearchKnowledgePackage(
        package_id="pkg_p3_35_o5",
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


def _texts(fmt: str, tmp_path: Path) -> str:
    pkg = _rich_package()
    out = render_artifact(pkg, fmt, str(tmp_path / f"report.{fmt}"))
    if fmt == "pdf":
        reader = PdfReader(out)
        return "\n".join((pg.extract_text() or "") for pg in reader.pages)
    if fmt == "docx":
        doc = Document(out)
        parts = [par.text for par in doc.paragraphs]
        for section in doc.sections:
            parts += [par.text for par in section.footer.paragraphs]
            parts += [par.text for par in section.header.paragraphs]
        return "\n".join(parts)
    if fmt == "pptx":
        prs = Presentation(out)
        parts: list[str] = []
        for slide in prs.slides:
            for shape in slide.shapes:
                if shape.has_text_frame:
                    parts.append(shape.text_frame.text)
        return "\n".join(parts)
    return Path(out).read_text(encoding="utf-8", errors="replace")


def test_no_verified_deliverable_string_in_renderer_sources():
    for path in RENDERERS_DIR.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "VERIFIED DELIVERABLE" not in text, f"old footer survives in {path.name}"
        assert "Confidential & Verified" not in text, f"old footer survives in {path.name}"
        assert "Verified Technical Intelligence" not in text, f"old footer survives in {path.name}"


def test_rendered_outputs_carry_evidence_tier_not_verified_claim(tmp_path: Path):
    for fmt in ("pdf", "docx", "pptx", "html", "markdown", "txt"):
        text = _texts(fmt, tmp_path)
        assert "VERIFIED DELIVERABLE" not in text, f"old footer in {fmt} output"
        assert "Confidential & Verified" not in text, f"old footer in {fmt} output"
        assert "Verified Technical Intelligence" not in text, f"old footer in {fmt} output"
        assert "1 source(s) cited" in text, f"evidence tier missing in {fmt} output"
        assert "1 claim(s) synthesised" in text, f"evidence tier missing in {fmt} output"
