"""Phase 3, item 3.6 — acceptance tests for rendered artifacts.

Unlike the other Phase 3 test files (which assert BEHAVIOUR — the
scrub, the scan, the versioning, the endpoints), every test here
asserts FILE CONTENTS: each test renders a REAL artifact from REAL
content through the real pipeline (``render_artifact`` /
``export_monitoring_history`` / ``export_scheduled_run``) and then
opens the file itself — magic bytes, extracted text
(python-docx / python-pptx / openpyxl / pypdf), sheet/cell values,
CSV rows, Markdown content — and checks what is actually in it.

Fixture: one small research package — 2 sources (amazon.in,
flipkart.com), 3 sourced claims (2 single-source, 1 corroborated),
1 comparison table — with an email + phone seeded in the claim,
the findings summary and the table caption, so the PII tests have
a real leak to catch. A monitoring history with 4 events and a
scheduled run (baseline 35990 -> current 32990, threshold 34000)
cover the 3.4 export builders.

T01–T20 (see docs/ARTIFACT_ACCEPTANCE_TESTS.md for the full list):
format integrity per format (T01–T08), claims + citations (T09),
tables (T10), evidence-tier footer (T11), no raw PII (T12), PDF
header repeat (T13), title casing (T14), PPTX full citations (T15),
PPTX text fit (T16), versioned re-render (T17), monitoring XLSX
(T18), run-report MD (T19), endpoint acceptance O2/O3/O4 (T20).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import time
import uuid
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.loop_research import register_rendered_artifact, verify_rendered_artifact
from app.main import ARTIFACTS_DIR, app
from app.monitoring_export import (
    HISTORY_COLUMNS,
    export_monitoring_history,
    export_scheduled_run,
)
from app.research.models import (
    DataTable,
    EvidenceClassification,
    EvidenceItem,
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchSubtopic,
    ResearchTopic,
    SourceReference,
)
from app.research.renderers import render_artifact

client = TestClient(app)

EMAIL = "researcher@example.com"
PHONE = "+91 98765 43210"

EVIDENCE_LINE = "Evidence: 2 source(s) cited · 3 claim(s) synthesised"
CLAIM_1 = "Amazon.in lists the Logitech MX Master 3S at Rs. 8,499."
CLAIM_2 = "Flipkart lists the Logitech MX Master 3S at Rs. 8,999."
CLAIM_3 = (
    "Amazon.in is the cheapest retailer for the Logitech MX Master 3S "
    "by Rs. 500; voucher questions to [REDACTED] or [REDACTED]."
)
TITLE = "Logitech MX Master 3S price comparison across Amazon.in and Flipkart"
# PDF/DOCX render through the document plan, which title-cases the
# topic title (see T14): the displayed title differs from TITLE.
TITLE_DISPLAY = "Logitech MX Master 3S Price Comparison Across Amazon.in And Flipkart"


# ---------------------------------------------------------------------------
# Fixture: the research package
# ---------------------------------------------------------------------------

def _build_package(price_amazon: str = "Rs. 8,499") -> ResearchKnowledgePackage:
    """2 sources, 3 claims, 1 table; PII seeded in a claim, the
    findings summary and the table caption. Claims carry evidence
    items — without them the model validator downgrades every claim
    to UNVERIFIED / 0.4 confidence (see
    ``ResearchClaim.validate_classification_integrity``)."""
    pkg = ResearchKnowledgePackage(
        package_id="pkg_p3_36",
        topic=ResearchTopic(
            title=TITLE,
            objective=(
                "Compare the Logitech MX Master 3S price across Amazon.in "
                "and Flipkart and identify the cheapest retailer."
            ),
            scope="Public retailer listings only; prices as listed on the day of research.",
            target_format="pdf",
            subtopics=[
                ResearchSubtopic(
                    subtopic_id="sub_1",
                    title="Price comparison",
                    status="completed",
                    findings_summary=f"Amazon.in lists the mouse at {price_amazon} and Flipkart at Rs. 8,999.",
                    claim_ids=["clm_1", "clm_2"],
                ),
                ResearchSubtopic(
                    subtopic_id="sub_2",
                    title="Cheapest retailer",
                    status="completed",
                    findings_summary="Amazon.in is cheaper by Rs. 500.",
                    claim_ids=["clm_3"],
                ),
            ],
            findings_summary=(
                f"Amazon.in lists the Logitech MX Master 3S at {price_amazon} and Flipkart at "
                f"Rs. 8,999. Amazon.in is the cheapest retailer by Rs. 500. "
                f"Questions about this comparison go to {EMAIL}."
            ),
        ),
    )
    pkg.add_source(SourceReference(
        source_id="src_1", url="https://www.amazon.in/dp/B09HMK8K8L",
        domain="amazon.in", title="Logitech MX Master 3S Wireless Mouse — Amazon.in",
        reliability_score=0.9, is_primary=True,
    ))
    pkg.add_source(SourceReference(
        source_id="src_2", url="https://www.flipkart.com/logitech-mx-master-3s/p/itm1a2b3c4d5e6",
        domain="flipkart.com", title="Logitech MX Master 3S Wireless Mouse — Flipkart",
        reliability_score=0.9,
    ))
    pkg.add_evidence(EvidenceItem(
        evidence_id="ev_1", source_id="src_1",
        quote=f"Logitech MX Master 3S — {price_amazon}.",
    ))
    pkg.add_evidence(EvidenceItem(
        evidence_id="ev_2", source_id="src_2",
        quote="Logitech MX Master 3S — Rs. 8,999.",
    ))
    pkg.add_evidence(EvidenceItem(
        evidence_id="ev_3", source_id="src_1",
        quote=f"Lowest price across the two retailers: {price_amazon}.",
    ))
    pkg.add_claim(ResearchClaim(
        claim_id="clm_1",
        statement=f"Amazon.in lists the Logitech MX Master 3S at {price_amazon}.",
        classification=EvidenceClassification.SINGLE_SOURCE,
        claim_type="comparison", subtopic_id="sub_1",
        primary_source_id="src_1", evidence_item_ids=["ev_1"], confidence=0.92,
    ))
    pkg.add_claim(ResearchClaim(
        claim_id="clm_2",
        statement="Flipkart lists the Logitech MX Master 3S at Rs. 8,999.",
        classification=EvidenceClassification.SINGLE_SOURCE,
        claim_type="comparison", subtopic_id="sub_1",
        primary_source_id="src_2", evidence_item_ids=["ev_2"], confidence=0.92,
    ))
    pkg.add_claim(ResearchClaim(
        claim_id="clm_3",
        statement=(
            "Amazon.in is the cheapest retailer for the Logitech MX Master 3S "
            f"by Rs. 500; voucher questions to {EMAIL} or {PHONE}."
        ),
        classification=EvidenceClassification.CORROBORATED,
        claim_type="finding", subtopic_id="sub_2",
        primary_source_id="src_1", supporting_source_ids=["src_2"],
        evidence_item_ids=["ev_3"], confidence=0.88,
    ))
    pkg.add_table(DataTable(
        table_id="tbl_1",
        title="Retailer price comparison",
        headers=["Retailer", "Price (INR)", "Delivery", "Warranty"],
        rows=[
            ["Amazon.in", price_amazon, "Free, 2 days", "1 year"],
            ["Flipkart", "Rs. 8,999", "Free, 3 days", "1 year"],
        ],
        caption=f"Prices as listed on the day of research; contact {EMAIL} for the source sheet.",
        source_ids=["src_1", "src_2"],
    ))
    return pkg


# ---------------------------------------------------------------------------
# Content extraction helpers — read the FILE, not the API response
# ---------------------------------------------------------------------------

def _norm(text: str) -> str:
    """Collapse all whitespace: renderers wrap lines, so a statement
    split across two lines must still match verbatim."""
    return re.sub(r"\s+", " ", text or "").strip()


def _pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return "\n".join((pg.extract_text() or "") for pg in reader.pages)


def _pdf_pages(path: Path) -> list[str]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return [(pg.extract_text() or "") for pg in reader.pages]


def _docx_text(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    for section in doc.sections:
        parts.extend(p.text for p in section.header.paragraphs)
        parts.extend(p.text for p in section.footer.paragraphs)
    return "\n".join(parts)


def _pptx_text(path: Path) -> str:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(str(path))
    parts: list[str] = []

    def _collect(shape) -> None:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            for sub in shape.shapes:
                _collect(sub)
            return
        if shape.has_text_frame:
            parts.append(shape.text_frame.text)
        if shape.has_table:
            for row in shape.table.rows:
                parts.extend(cell.text for cell in row.cells)

    for slide in prs.slides:
        for shape in slide.shapes:
            _collect(shape)
    return "\n".join(parts)


def _xlsx_cells(path: Path) -> list[str]:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        return [
            str(v) for ws in wb.worksheets
            for row in ws.iter_rows(values_only=True)
            for v in row if v is not None
        ]
    finally:
        wb.close()


def _zip_entry_text(path: Path) -> str:
    """Every entry of a ZIP container (docx/pptx/xlsx), decoded —
    a value hiding in sharedStrings.xml is invisible in raw bytes."""
    parts = [path.read_bytes().decode("utf-8", errors="replace")]
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for member in archive.namelist():
                with archive.open(member) as entry:
                    parts.append(entry.read().decode("utf-8", errors="replace"))
    return "\n".join(parts)


def _extracted_blob(path: Path, fmt: str) -> str:
    """The file's readable content, via its real reader: extracted
    text for PDF/DOCX/PPTX (their bytes are compressed streams — a
    phrase is invisible in raw bytes), cell values for XLSX, raw
    text for the plain-text formats."""
    if fmt == "pdf":
        return _pdf_text(path)
    if fmt == "docx":
        return _docx_text(path)
    if fmt == "pptx":
        return _pptx_text(path)
    if fmt == "xlsx":
        return "\n".join(_xlsx_cells(path))
    return path.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# T01–T08 — format integrity per format
# ---------------------------------------------------------------------------

def test_t01_pdf_magic_bytes_pages_and_text(tmp_path: Path):
    pkg = _build_package()
    out = Path(render_artifact(pkg, "pdf", str(tmp_path / "report.pdf")))
    assert out.read_bytes()[:5] == b"%PDF-"
    pages = _pdf_pages(out)
    assert len(pages) >= 1
    text = _norm(_pdf_text(out))
    assert len(text) >= 200
    for claim in (CLAIM_1, CLAIM_2, CLAIM_3):
        assert _norm(claim) in text, f"claim missing from PDF: {claim[:40]}"
    assert "amazon.in" in text and "flipkart.com" in text
    ok, detail = verify_rendered_artifact(str(out), "pdf", pkg)
    assert ok, detail


def test_t02_docx_zip_parts_tables_and_footer(tmp_path: Path):
    pkg = _build_package()
    out = Path(render_artifact(pkg, "docx", str(tmp_path / "report.docx")))
    assert out.read_bytes()[:2] == b"PK"
    assert zipfile.is_zipfile(out)
    with zipfile.ZipFile(out) as archive:
        names = archive.namelist()
        assert archive.testzip() is None
        for required in ("[Content_Types].xml", "word/document.xml",
                         "word/footer1.xml", "word/header1.xml"):
            assert required in names, f"missing part: {required}"
    text = _norm(_docx_text(out))
    assert TITLE_DISPLAY in text
    for claim in (CLAIM_1, CLAIM_2, CLAIM_3):
        assert _norm(claim) in text, f"claim missing from DOCX: {claim[:40]}"
    # Table headers + values, read from the table itself.
    from docx import Document

    doc = Document(str(out))
    tables = [[cell.text for cell in row.cells] for t in doc.tables for row in t.rows]
    flat = [c for row in tables for c in row]
    assert ["Retailer", "Price (INR)", "Delivery", "Warranty"] in tables
    assert "Rs. 8,499" in flat and "Rs. 8,999" in flat
    assert EVIDENCE_LINE in text
    # 3.6 (gateway review): DOCX has no layout engine, but the file
    # itself can still overflow the page — every table's columns must
    # sum to the content width (8.5in page - 1in margins = 6.5in).
    for table in doc.tables:
        widths = [cell.width.inches for cell in table.rows[0].cells]
        assert all(w is not None for w in widths), "table column width unset"
        assert sum(widths) <= 6.5 + 0.01, f"table overflows the page: {widths}"
    ok, detail = verify_rendered_artifact(str(out), "docx", pkg)
    assert ok, detail


def test_t03_pptx_zip_slides_footers_and_numbers(tmp_path: Path):
    pkg = _build_package()
    out = Path(render_artifact(pkg, "pptx", str(tmp_path / "report.pptx")))
    assert out.read_bytes()[:2] == b"PK"
    assert zipfile.is_zipfile(out)
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert "ppt/presentation.xml" in archive.namelist()
        assert len([n for n in archive.namelist()
                    if re.match(r"ppt/slides/slide\d+\.xml$", n)]) >= 1
    from pptx import Presentation

    prs = Presentation(str(out))
    assert len(prs.slides) >= 3  # title + exec + subtopics + table + refs
    text = _norm(_pptx_text(out))
    assert "Logitech MX Master 3S" in text
    for claim in (CLAIM_1, CLAIM_2):
        assert _norm(claim) in text, f"claim missing from PPTX: {claim[:40]}"
    # Every slide carries the evidence-tier footer and its number.
    for idx, slide in enumerate(prs.slides, start=1):
        slide_text = _norm(" ".join(
            s.text_frame.text for s in slide.shapes if s.has_text_frame
        ))
        assert EVIDENCE_LINE in slide_text, f"slide {idx} lacks evidence footer"
        assert f"{idx} / {len(prs.slides)}" in slide_text, f"slide {idx} lacks number"
    ok, detail = verify_rendered_artifact(str(out), "pptx", pkg)
    assert ok, detail


def test_t04_xlsx_sheets_claims_and_values(tmp_path: Path):
    import openpyxl

    pkg = _build_package()
    out = Path(render_artifact(pkg, "xlsx", str(tmp_path / "report.xlsx")))
    assert out.read_bytes()[:2] == b"PK"
    wb = openpyxl.load_workbook(str(out), read_only=True, data_only=True)
    try:
        assert wb.sheetnames == [
            "Executive Summary", "Comparison & Metrics",
            "Verified Claims", "Sources & Provenance",
        ]
        comp = [[c for c in row] for row in
                wb["Comparison & Metrics"].iter_rows(values_only=True)]
        assert comp[0] == ["Retailer", "Price (INR)", "Delivery", "Warranty"]
        assert comp[1] == ["Amazon.in", "Rs. 8,499", "Free, 2 days", "1 year"]
        assert comp[2] == ["Flipkart", "Rs. 8,999", "Free, 3 days", "1 year"]
        claims = [[c for c in row] for row in
                  wb["Verified Claims"].iter_rows(values_only=True)]
        assert claims[0][0] == "Claim ID" and claims[0][1] == "Statement"
        by_id = {row[0]: row for row in claims[1:]}
        assert by_id["clm_1"][2] == "single_source" and by_id["clm_1"][4] == "92.0%"
        assert by_id["clm_3"][2] == "independently_corroborated"
        assert by_id["clm_3"][4] == "88.0%"
        assert by_id["clm_3"][6] == "src_2"
        sources = [[c for c in row] for row in
                   wb["Sources & Provenance"].iter_rows(values_only=True)]
        assert sources[1][3] == "https://www.amazon.in/dp/B09HMK8K8L"
        assert sources[2][3] == "https://www.flipkart.com/logitech-mx-master-3s/p/itm1a2b3c4d5e6"
        # Executive Summary carries the evidence-tier line (3.6 fix:
        # the workbook used to stamp it nowhere).
        summary = [[c for c in row] for row in
                   wb["Executive Summary"].iter_rows(values_only=True)]
        flat = [str(c) for row in summary for c in row if c is not None]
        assert any(EVIDENCE_LINE in c for c in flat)
    finally:
        wb.close()
    ok, detail = verify_rendered_artifact(str(out), "xlsx", pkg)
    assert ok, detail


def test_t05_csv_header_and_rows(tmp_path: Path):
    pkg = _build_package()
    out = Path(render_artifact(pkg, "csv", str(tmp_path / "report.csv")))
    with open(out, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["Retailer", "Price (INR)", "Delivery", "Warranty"]
    assert rows[1] == ["Amazon.in", "Rs. 8,499", "Free, 2 days", "1 year"]
    assert rows[2] == ["Flipkart", "Rs. 8,999", "Free, 3 days", "1 year"]
    assert len(rows) == 3
    # 3.6: the read-back gate used to demand a source domain in the
    # file, which a data-table CSV can never carry — every CSV
    # deliverable was dropped at finalize. The gate now checks that
    # a CSV parses with a header + data rows (see loop_research).
    ok, detail = verify_rendered_artifact(str(out), "csv", pkg)
    assert ok, detail


def test_t06_markdown_frontmatter_claims_table_and_refs(tmp_path: Path):
    pkg = _build_package()
    out = Path(render_artifact(pkg, "markdown", str(tmp_path / "report.md")))
    text = out.read_text(encoding="utf-8")
    assert "sources_count: 2" in text and "claims_count: 3" in text
    assert f"# {TITLE}" in text
    assert f"{CLAIM_1} [1]" in text
    assert f"{CLAIM_2} [2]" in text
    assert f"{CLAIM_3} [1, 2]" in text
    assert "| Retailer | Price (INR) | Delivery | Warranty |" in text
    assert "| Amazon.in | Rs. 8,499 | Free, 2 days | 1 year |" in text
    assert "| Flipkart | Rs. 8,999 | Free, 3 days | 1 year |" in text
    assert "https://www.amazon.in/dp/B09HMK8K8L" in text
    assert "https://www.flipkart.com/logitech-mx-master-3s/p/itm1a2b3c4d5e6" in text
    assert EVIDENCE_LINE in text
    ok, detail = verify_rendered_artifact(str(out), "markdown", pkg)
    assert ok, detail


def test_t07_txt_all_sections_and_line_width(tmp_path: Path):
    pkg = _build_package()
    out = Path(render_artifact(pkg, "txt", str(tmp_path / "report.txt")))
    text = out.read_text(encoding="utf-8")
    assert TITLE in text
    for claim in (CLAIM_1, CLAIM_2, CLAIM_3):
        assert _norm(claim) in _norm(text), f"claim missing from TXT: {claim[:40]}"
    assert "Retailer | Price (INR) | Delivery | Warranty" in text
    assert "Amazon.in | Rs. 8,499 | Free, 2 days | 1 year" in text
    assert "amazon.in" in text and "flipkart.com" in text
    # 3.6 regression: the footer used to run to 157 chars on one line;
    # the whole file now wraps at the renderer's 100 columns.
    assert max(len(line) for line in text.splitlines()) <= 100
    assert EVIDENCE_LINE in text
    ok, detail = verify_rendered_artifact(str(out), "txt", pkg)
    assert ok, detail


def test_t08_html_no_script_claims_table_and_footer(tmp_path: Path):
    pkg = _build_package()
    out = Path(render_artifact(pkg, "html", str(tmp_path / "report.html")))
    text = out.read_text(encoding="utf-8")
    assert "<script" not in text.lower()
    assert "javascript:" not in text.lower()
    assert f"<title>{TITLE} — PrivAgent Research</title>" in text
    assert _norm(CLAIM_1) in _norm(text)
    assert _norm(CLAIM_3) in _norm(text)
    assert "[1, 2]" in text
    assert "<th scope=\"col\">Retailer</th>" in text
    assert "<td>Rs. 8,499</td>" in text and "<td>Rs. 8,999</td>" in text
    assert "https://www.amazon.in/dp/B09HMK8K8L" in text
    assert EVIDENCE_LINE in text
    # 3.6 (gateway review): semantic structure, not just div soup.
    for tag in ("<main", "<header", "<footer", "<section", "<table"):
        assert tag in text, f"HTML lacks semantic {tag}"
    ok, detail = verify_rendered_artifact(str(out), "html", pkg)
    assert ok, detail


# ---------------------------------------------------------------------------
# T09–T12 — cross-format content rules
# ---------------------------------------------------------------------------

def test_t09_claims_and_citations_in_every_format(tmp_path: Path):
    """Each claim statement verbatim, with its citation bracket, in
    every format that renders claims (all but CSV, which is the raw
    data table only — see T05)."""
    pkg = _build_package()
    expected = [
        ("pdf", CLAIM_1, "[1]"), ("pdf", CLAIM_2, "[2]"), ("pdf", CLAIM_3, "[1, 2]"),
        ("docx", CLAIM_1, "[1]"), ("docx", CLAIM_2, "[2]"), ("docx", CLAIM_3, "[1, 2]"),
        ("markdown", CLAIM_1, "[1]"), ("markdown", CLAIM_2, "[2]"),
        ("markdown", CLAIM_3, "[1, 2]"),
        ("txt", CLAIM_1, "[1]"), ("txt", CLAIM_2, "[2]"), ("txt", CLAIM_3, "[1, 2]"),
        ("html", CLAIM_1, "[1]"), ("html", CLAIM_2, "[2]"), ("html", CLAIM_3, "[1, 2]"),
    ]
    ext = {"pdf": "pdf", "docx": "docx", "markdown": "md", "txt": "txt", "html": "html"}
    readers = {"pdf": _pdf_text, "docx": _docx_text,
               "markdown": lambda p: p.read_text(encoding="utf-8"),
               "txt": lambda p: p.read_text(encoding="utf-8"),
               "html": lambda p: p.read_text(encoding="utf-8")}
    rendered: dict[str, str] = {}
    for fmt in ext:
        out = Path(render_artifact(pkg, fmt, str(tmp_path / f"r.{ext[fmt]}")))
        rendered[fmt] = _norm(readers[fmt](out))
    for fmt, claim, cit in expected:
        assert _norm(claim) in rendered[fmt], f"{fmt}: claim missing: {claim[:40]}"
        assert cit in rendered[fmt], f"{fmt}: citation {cit} missing for: {claim[:40]}"
    # PPTX + XLSX carry claims in shapes/cells, not running text.
    pptx_out = Path(render_artifact(pkg, "pptx", str(tmp_path / "r.pptx")))
    pptx_text = _norm(_pptx_text(pptx_out))
    assert _norm(CLAIM_1) in pptx_text and "[1]" in pptx_text
    assert _norm(CLAIM_3) in pptx_text and "[1, 2]" in pptx_text
    xlsx_out = Path(render_artifact(pkg, "xlsx", str(tmp_path / "r.xlsx")))
    xlsx_blob = _norm("\n".join(_xlsx_cells(xlsx_out)))
    assert _norm(CLAIM_1) in xlsx_blob
    assert _norm(CLAIM_3) in xlsx_blob

    # 3.6 (gateway review): encoding integrity. With a rupee price
    # the claim must survive verbatim in every non-PDF format, and
    # the XLSX comparison sheet must store the pure currency amount
    # as a NUMBER (8499), not a string. PDF is the documented
    # exception: ReportLab's built-in Helvetica has no rupee glyph,
    # so "₹8,499" renders as "■8,499" there — a known product defect
    # (fix = embed a rupee-capable TTF in the PDF renderer), not
    # something this suite pins as correct.
    rupee_pkg = _build_package(price_amazon="₹8,499")
    rupee_claim = "Amazon.in lists the Logitech MX Master 3S at ₹8,499."
    for fmt, ext in [("docx", "docx"), ("markdown", "md"),
                     ("txt", "txt"), ("html", "html"), ("csv", "csv")]:
        out = Path(render_artifact(rupee_pkg, fmt, str(tmp_path / f"rs.{ext}")))
        assert "₹8,499" in _extracted_blob(out, fmt), f"rupee lost in {fmt}"
    xlsx_r = Path(render_artifact(rupee_pkg, "xlsx", str(tmp_path / "rs.xlsx")))
    assert "₹8,499" in _norm("\n".join(_xlsx_cells(xlsx_r)))
    import openpyxl

    wb = openpyxl.load_workbook(str(xlsx_r), read_only=True, data_only=True)
    try:
        comp = [[c for c in row] for row in
                wb["Comparison & Metrics"].iter_rows(values_only=True)]
        assert comp[1][1] == 8499 and isinstance(comp[1][1], int)
    finally:
        wb.close()


def test_t10_tables_have_headers_and_values_in_every_format(tmp_path: Path):
    """The comparison table — headers + both data rows — in every
    format that renders tables (all but the XLSX formula sheets,
    covered cell-by-cell in T04)."""
    pkg = _build_package()
    headers = ["Retailer", "Price (INR)", "Delivery", "Warranty"]
    row_a = ["Amazon.in", "Rs. 8,499", "Free, 2 days", "1 year"]
    row_b = ["Flipkart", "Rs. 8,999", "Free, 3 days", "1 year"]

    pdf = _norm(_pdf_text(Path(render_artifact(pkg, "pdf", str(tmp_path / "r.pdf")))))
    for token in headers + row_a + row_b:
        assert token in pdf, f"PDF table missing: {token}"
    docx = _norm(_docx_text(Path(render_artifact(pkg, "docx", str(tmp_path / "r.docx")))))
    for token in headers + row_a + row_b:
        assert token in docx, f"DOCX table missing: {token}"
    pptx = _norm(_pptx_text(Path(render_artifact(pkg, "pptx", str(tmp_path / "r.pptx")))))
    for token in headers + row_a + row_b:
        assert token in pptx, f"PPTX table missing: {token}"
    md = Path(render_artifact(pkg, "markdown", str(tmp_path / "r.md"))).read_text(encoding="utf-8")
    assert "| Retailer | Price (INR) | Delivery | Warranty |" in md
    assert "| Amazon.in | Rs. 8,499 | Free, 2 days | 1 year |" in md
    assert "| Flipkart | Rs. 8,999 | Free, 3 days | 1 year |" in md
    txt = Path(render_artifact(pkg, "txt", str(tmp_path / "r.txt"))).read_text(encoding="utf-8")
    assert "Retailer | Price (INR) | Delivery | Warranty" in txt
    assert "Amazon.in | Rs. 8,499 | Free, 2 days | 1 year" in txt
    assert "Flipkart | Rs. 8,999 | Free, 3 days | 1 year" in txt
    html = Path(render_artifact(pkg, "html", str(tmp_path / "r.html"))).read_text(encoding="utf-8")
    for token in headers:
        assert f"<th scope=\"col\">{token}</th>" in html
    for token in row_a + row_b:
        assert f"<td>{token}</td>" in html


def test_t11_evidence_tier_footer_everywhere_no_verified_deliverable(tmp_path: Path):
    """The 3.5 O5 line in every format that carries a footer, and the
    old 'VERIFIED DELIVERABLE' wording in none of them. CSV is the
    deliberate exception: it is a pure data export (header + rows),
    so it carries no footer line at all."""
    pkg = _build_package()
    for fmt, ext in [("pdf", "pdf"), ("docx", "docx"), ("pptx", "pptx"),
                     ("xlsx", "xlsx"), ("markdown", "md"), ("html", "html"),
                     ("txt", "txt"), ("csv", "csv")]:
        out = Path(render_artifact(pkg, fmt, str(tmp_path / f"r.{ext}")))
        blob = _extracted_blob(out, fmt)
        if ext in ("docx", "pptx", "xlsx"):
            # Belt and braces: the phrase could hide in a zip entry
            # the reader does not surface (e.g. core properties).
            blob += "\n" + _zip_entry_text(out)
        assert "VERIFIED DELIVERABLE" not in blob, f"old footer in {fmt}"
        assert "Confidential & Verified" not in blob, f"old footer in {fmt}"
        assert "Verified Technical Intelligence" not in blob, f"old footer in {fmt}"
        if fmt == "csv":
            assert EVIDENCE_LINE not in blob, "CSV must stay a pure data export"
        else:
            assert EVIDENCE_LINE in _norm(blob), f"evidence tier missing in {fmt}"


def test_t12_no_raw_pii_in_any_rendered_file_source_untouched(tmp_path: Path):
    """Email + phone seeded in the claim, the summary and the table
    caption must appear in NO rendered file (raw bytes AND zip
    entries); the scrub token must appear where the value was."""
    pkg = _build_package()
    assert EMAIL in pkg.to_json() and PHONE in pkg.to_json()
    for fmt, ext in [("pdf", "pdf"), ("docx", "docx"), ("pptx", "pptx"),
                     ("xlsx", "xlsx"), ("csv", "csv"), ("markdown", "md"),
                     ("html", "html"), ("txt", "txt")]:
        out = Path(render_artifact(pkg, fmt, str(tmp_path / f"r.{ext}")))
        blob = _extracted_blob(out, fmt)
        if ext in ("docx", "pptx", "xlsx"):
            # Belt and braces: a value could hide in a zip entry the
            # reader does not surface (e.g. sharedStrings.xml).
            blob += "\n" + _zip_entry_text(out)
        assert EMAIL not in blob, f"raw email leaked into {fmt}"
        assert PHONE not in blob, f"raw phone leaked into {fmt}"
        if fmt != "csv":  # CSV exports only the table values, no PII surface
            assert "[REDACTED]" in blob, f"no scrub token in {fmt}"
    # The source package is never mutated by rendering.
    assert EMAIL in pkg.to_json() and PHONE in pkg.to_json()


# ---------------------------------------------------------------------------
# T13–T16 — visual-inspection regressions (found by reading the files)
# ---------------------------------------------------------------------------

def test_t13_pdf_table_header_repeats_on_continuation_page(tmp_path: Path):
    """3.6 regression: the comparison table used to split so its
    header stayed on page 1 while both data rows flowed onto a
    near-empty page 2 (313 chars, no column labels). The header row
    must now repeat on the page carrying the data rows, and no page
    may be near-empty."""
    pkg = _build_package()
    out = Path(render_artifact(pkg, "pdf", str(tmp_path / "report.pdf")))
    pages = _pdf_pages(out)
    assert len(pages) >= 2
    for idx, page in enumerate(pages, start=1):
        assert len((page or "").strip()) >= 100, f"page {idx} is near-empty"
    data_pages = [p for p in pages if "Free, 2 days" in (p or "")]
    assert data_pages, "no page carries the table data rows"
    for page in data_pages:
        assert "Retailer" in page and "Price (INR)" in page, (
            "table data rows sit on a page without their header row"
        )


def test_t14_title_keeps_product_name_casing(tmp_path: Path):
    """3.6 regression: the document-plan title-caser mangled
    'MX Master 3S' to 'Mx Master 3s' in the PDF/DOCX title, header
    and footer. Product names keep their casing; long shouted words
    still fold ('QUANTUM MECHANICS AND AI' -> 'Quantum Mechanics
    And AI')."""
    from app.research.text_utils import smart_title_case

    assert smart_title_case("Logitech MX Master 3S price comparison") == (
        "Logitech MX Master 3S Price Comparison"
    )
    assert smart_title_case("Samsung Galaxy S23 Ultra review") == (
        "Samsung Galaxy S23 Ultra Review"
    )
    assert smart_title_case("QUANTUM MECHANICS AND AI") == "Quantum Mechanics And AI"
    pkg = _build_package()
    pdf_text = _norm(_pdf_text(Path(render_artifact(pkg, "pdf", str(tmp_path / "r.pdf")))))
    assert "MX Master 3S" in pdf_text
    assert "Mx Master 3s" not in pdf_text
    docx_text = _norm(_docx_text(Path(render_artifact(pkg, "docx", str(tmp_path / "r.docx")))))
    assert "MX Master 3S" in docx_text
    assert "Mx Master 3s" not in docx_text


def test_t15_pptx_cites_supporting_sources_too(tmp_path: Path):
    """3.6 regression: PPTX cited only each claim's primary source,
    so the corroborated claim (sources 1 AND 2) read as '[1]' on its
    slides while every other format shows '[1, 2]'."""
    pkg = _build_package()
    out = Path(render_artifact(pkg, "pptx", str(tmp_path / "report.pptx")))
    from pptx import Presentation

    prs = Presentation(str(out))
    slide_texts = [
        _norm(" ".join(s.text_frame.text for s in slide.shapes if s.has_text_frame))
        for slide in prs.slides
    ]
    # Executive summary (slide 2) and the subtopic slide both carry clm_3.
    assert any("[1, 2]" in t and "cheapest retailer" in t for t in slide_texts), (
        "no slide cites the corroborated claim as [1, 2]"
    )


def _pptx_estimated_text_height_in(shape) -> float:
    """Conservative text-height estimate for one text frame: average
    glyph width 0.6em (wide for Segoe UI), line height 1.25x. If the
    estimate fits, the real render fits with margin; if it does not,
    the slide is genuinely at risk of overflowing its box."""
    width_in = shape.width / 914400
    total = 0.0
    for para in shape.text_frame.paragraphs:
        text = "".join(run.text for run in para.runs) or para.text
        size_pt = max(
            (run.font.size.pt for run in para.runs if run.font.size),
            default=11.0,
        )
        chars_per_line = max(1, int(width_in / (size_pt * 0.6 / 72)))
        lines = max(1, -(-len(text) // chars_per_line)) if text else 1
        total += lines * size_pt * 1.25 / 72
        if para.space_before is not None:
            total += para.space_before.pt / 72
        if para.space_after is not None:
            total += para.space_after.pt / 72
    return total


def test_t16_pptx_text_fits_its_boxes(tmp_path: Path):
    """Every PPTX text frame's estimated text height must fit inside
    its box (0.05in tolerance), and the table must sit above the
    footer band (top + height <= 6.95in). Measured on the real deck:
    the fullest frame (executive summary, 555 chars) estimates
    ~2.6in in a 4.8in box."""
    from pptx import Presentation

    pkg = _build_package()
    out = Path(render_artifact(pkg, "pptx", str(tmp_path / "report.pptx")))
    prs = Presentation(str(out))
    for s_idx, slide in enumerate(prs.slides, start=1):
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                est = _pptx_estimated_text_height_in(shape)
                box_h = shape.height / 914400
                assert est <= box_h + 0.05, (
                    f"slide {s_idx}: text frame estimates {est:.2f}in "
                    f"in a {box_h:.2f}in box: {shape.text_frame.text[:60]!r}"
                )
            if shape.has_table:
                assert (shape.top + shape.height) / 914400 <= 6.95, (
                    f"slide {s_idx}: table runs into the footer band"
                )


# ---------------------------------------------------------------------------
# T17 — versioned re-render keeps v1 readable
# ---------------------------------------------------------------------------

def test_t17_versioned_rerender_keeps_v1_readable(tmp_path: Path):
    """Render v1, register it, re-render with a changed price as v2:
    v1's file must still exist and still pass the read-back gate, v2
    must carry the new price, and the rows must chain v1 -> v2."""
    tmp_db = str(tmp_path / "p36v.db")
    db.init_db(db_path=tmp_db)
    task_id = "task_p3_36_ver"
    pkg_v1 = _build_package()
    v1_path = tmp_path / "report_v1.pdf"
    render_artifact(pkg_v1, "pdf", str(v1_path))
    row_v1 = register_rendered_artifact(
        task_id=task_id, conversation_id="chat_p3_36", out_file=v1_path,
        file_format="pdf", mime_type="application/pdf",
        title="MX Master 3S comparison (PDF)", summary="v1",
        metadata={}, logical_key=f"{task_id}:pdf", version=1,
        db_path=tmp_db,
    )
    assert row_v1["version"] == 1 and row_v1["filename"] == "report_v1.pdf"

    pkg_v2 = _build_package(price_amazon="Rs. 8,299")
    v2_path = tmp_path / "report_v2.pdf"
    render_artifact(pkg_v2, "pdf", str(v2_path))
    row_v2 = register_rendered_artifact(
        task_id=task_id, conversation_id="chat_p3_36", out_file=v2_path,
        file_format="pdf", mime_type="application/pdf",
        title="MX Master 3S comparison (PDF)", summary="v2",
        metadata={}, logical_key=f"{task_id}:pdf", version=2,
        parent_artifact_id=row_v1["artifact_id"], db_path=tmp_db,
    )
    assert row_v2["version"] == 2 and row_v2["filename"] == "report_v2.pdf"
    assert row_v2["parent_artifact_id"] == row_v1["artifact_id"]

    assert v1_path.exists() and v2_path.exists()
    ok, detail = verify_rendered_artifact(str(v1_path), "pdf", pkg_v1)
    assert ok, f"v1 no longer readable after v2: {detail}"
    ok, detail = verify_rendered_artifact(str(v2_path), "pdf", pkg_v2)
    assert ok, f"v2 unreadable: {detail}"
    v1_text = _norm(_pdf_text(v1_path))
    v2_text = _norm(_pdf_text(v2_path))
    assert "Rs. 8,499" in v1_text and "Rs. 8,299" not in v1_text
    assert "Rs. 8,299" in v2_text and "Rs. 8,499" not in v2_text
    v1_row = db.get_artifact(row_v1["artifact_id"], db_path=tmp_db)
    assert v1_row is not None and v1_row["status"] == "superseded"


# ---------------------------------------------------------------------------
# T18–T19 — monitoring exports (3.4 builders, real DB rows)
# ---------------------------------------------------------------------------

def _mission(path: str, mission_id: str) -> None:
    db.init_db(path)
    now = time.time()
    with db.get_connection(path) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, conversation_id, title, target_url, trigger_type,
                interval_seconds, condition_type, condition_params,
                status, created_at)
               VALUES (?, ?, ?, ?, 'interval', 1800, 'absolute_price',
                       '{}', 'active', ?)""",
            (mission_id, "chat_36", "Onida AC watch",
             "https://www.flipkart.com/onida-ac/p/abc", now),
        )
        conn.commit()


def _event(path: str, mission_id: str, event_id: str, detected_at: float, *,
           diff: dict, notified: bool = False) -> None:
    with db.get_connection(path) as conn:
        conn.execute(
            """INSERT INTO monitoring_events
               (id, mission_id, detected_at, title, summary, diff_data,
                notification_sent, acknowledged, state_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, 0, '')""",
            (event_id, mission_id, detected_at, "price changed", "",
             json.dumps(diff), 1 if notified else 0),
        )
        conn.commit()


def _job(path: str):
    from app.scheduler import create_job

    db.init_db(path)
    chat = db.create_chat("Phase 3.6 chat", db_path=path)["id"]
    return create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)


def _run(job_id: str, chat: str, path: str, *, price: float):
    from app.hub import hub as hub_singleton
    from app.scheduler import _record_run_completion_sync

    rec = hub_singleton.new_task("check price", chat_id=chat)
    rec.state = "completed"
    rec.message = f"Onida AC is ₹{price:,.0f}"
    rec.last_observation = {
        "status": "observed", "ok": True, "price": float(price),
        "currency": "INR", "product_name": "Onida AC",
        "page_title": "Onida AC",
        "text_excerpt": f"Onida AC ₹{price:,.0f}",
        "url": "https://www.flipkart.com/onida-ac/p/abc",
        "condition": {"kind": "below_price", "threshold": 34000},
    }
    _record_run_completion_sync(job_id, rec.task_id, db_path=path)
    runs = db.list_observation_runs(job_id, db_path=path)
    assert runs, "run was not recorded"
    return runs[-1]


def test_t18_monitoring_xlsx_one_row_per_event(tmp_path: Path, monkeypatch):
    """4 stored events -> header + exactly 4 rows, the HISTORY_COLUMNS
    columns, the stored values, oldest first; the CSV has the same rows."""
    import openpyxl

    path = str(tmp_path / "p36.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    mission_id = str(uuid.uuid4())
    _mission(path, mission_id)
    base = 1_700_000_000.0
    _event(path, mission_id, "ev36_a", base, diff={
        "old_price": 35990, "new_price": 34990, "product": "Onida AC"})
    _event(path, mission_id, "ev36_b", base + 60, diff={
        "before": "In stock", "after": "Only 2 left",
        "kind": "text_change"}, notified=True)
    _event(path, mission_id, "ev36_c", base + 120, diff={
        "old_price": 34990, "new_price": 32990})
    _event(path, mission_id, "ev36_d", base + 180, diff={
        "old_price": 32990, "new_price": 31990}, notified=True)
    art_dir = tmp_path / "artifacts"
    try:
        row = export_monitoring_history(
            mission_id, "xlsx", db_path=path, artifacts_dir=art_dir)
        assert row["version"] == 1
        assert row["metadata"]["event_count"] == 4
        wb = openpyxl.load_workbook(row["filepath"], read_only=True)
        ws = wb["History"]
        values = list(ws.iter_rows(values_only=True))
        wb.close()
        assert values[0] == tuple(HISTORY_COLUMNS)
        assert len(values) == 5, "header + one row per event"
        assert [r[0] for r in values[1:]] == sorted(r[0] for r in values[1:])
        by_ts = {r[0]: r for r in values[1:]}
        first = by_ts["2023-11-14T22:13:20+00:00"]
        assert first[1] == mission_id and first[3] == "Onida AC"
        assert first[4] == "35990" and first[5] == "34990"
        assert first[6] == "recorded"
        second = by_ts["2023-11-14T22:14:20+00:00"]
        assert second[2] == "text_change" and second[6] == "notified"
        assert second[4] == "In stock" and second[5] == "Only 2 left"
        last = by_ts["2023-11-14T22:16:20+00:00"]
        assert last[4] == "32990" and last[5] == "31990" and last[6] == "notified"

        csv_row = export_monitoring_history(
            mission_id, "csv", db_path=path, artifacts_dir=art_dir)
        with open(csv_row["filepath"], newline="", encoding="utf-8") as handle:
            csv_rows = list(csv.DictReader(handle))
        xlsx_rows = [dict(zip(HISTORY_COLUMNS, r)) for r in values[1:]]
        assert csv_rows == xlsx_rows, "CSV rows must equal the XLSX rows"
    finally:
        for art_id in (row.get("artifact_id"), csv_row.get("artifact_id")):
            if art_id:
                db.delete_artifact(art_id, db_path=path)


def test_t19_run_report_md_has_metadata_and_verdict(tmp_path: Path, monkeypatch):
    """One scheduled run (baseline 35990 -> current 32990, threshold
    34000): the Markdown report carries the run metadata, baseline
    vs current and the condition verdict; its CSV matches."""
    path = str(tmp_path / "p36run.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = _job(path)
    chat = job["conversation_id"]
    _run(job["id"], chat, path, price=35990)
    current = _run(job["id"], chat, path, price=32990)
    art_dir = tmp_path / "artifacts"
    md = export_scheduled_run(
        job["id"], current["id"], "md", db_path=path, artifacts_dir=art_dir)
    csv_row = export_scheduled_run(
        job["id"], current["id"], "csv", db_path=path, artifacts_dir=art_dir)
    try:
        assert md["version"] == 1 and md["job_id"] == job["id"]
        assert md["run_id"] == current["id"]
        assert md["metadata"]["generated_from"] == {
            "kind": "scheduled_run", "job_id": job["id"],
            "run_id": current["id"]}
        text = Path(md["filepath"]).read_text(encoding="utf-8")
        assert "# Scheduled run report" in text
        assert job["id"] in text and current["id"] in text
        assert "35990" in text, "baseline price must appear"
        assert "32990" in text, "current price must appear"
        assert "Condition verdict: condition met" in text
        assert "Onida AC" in text
        assert "## Baseline vs current" in text and "## Observation" in text
        with open(csv_row["filepath"], newline="", encoding="utf-8") as handle:
            fields = {r["field"]: r["value"] for r in csv.DictReader(handle)}
        assert fields["run_id"] == current["id"]
        assert fields["job_id"] == job["id"]
        assert fields["price"] == "32990"
        assert fields["baseline_price"] == "35990"
        assert fields["verdict"] == "condition met"
        assert "32,990" in fields["observation"]
    finally:
        db.delete_artifact(md["artifact_id"], db_path=path)
        db.delete_artifact(csv_row["artifact_id"], db_path=path)


# ---------------------------------------------------------------------------
# T20 — endpoint acceptance: O2 unknown format, O3 tamper refusal, O4 preview
# ---------------------------------------------------------------------------

_CREATED: list[tuple[str, Path]] = []


def _cleanup_created() -> None:
    for art_id, path in _CREATED:
        path.unlink(missing_ok=True)
        db.delete_artifact(art_id)
    _CREATED.clear()


@pytest.fixture(autouse=True)
def _isolate_t20():
    yield
    _cleanup_created()


def _register_real_artifact(task_id: str, filename: str, content: bytes,
                           fmt: str, mime: str) -> dict:
    task_dir = ARTIFACTS_DIR / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / filename
    path.write_bytes(content)
    row = db.save_artifact({
        "task_id": task_id,
        "conversation_id": "chat_p3_36",
        "filename": filename,
        "filepath": str(path),
        "file_format": fmt,
        "mime_type": mime,
        "file_size_bytes": path.stat().st_size,
        "title": "T20 test artifact",
        "summary": "t20 test",
        "metadata": {},
        "version": 1,
        "logical_key": f"{task_id}:{fmt}",
    })
    assert row["sha256"] == hashlib.sha256(content).hexdigest()
    _CREATED.append((row["artifact_id"], path))
    return row


def test_t20_unknown_format_tampered_download_html_preview(tmp_path: Path):
    """O2: an unknown format raises before any file exists (and the
    re-export endpoint maps it to 400). O3: a download of a file whose
    bytes no longer match its row is refused with 409 — and so is its
    preview. O4: an HTML preview is served as an attachment (never
    inline), with CSP sandbox + nosniff."""
    pkg = _build_package()
    with pytest.raises(ValueError, match="unsupported deliverable format"):
        render_artifact(pkg, "odt", str(tmp_path / "out.odt"))
    assert not (tmp_path / "out.odt").exists()
    assert not (tmp_path / "out.docx").exists()
    res = client.post("/api/artifacts/art_does_not_exist/re-export",
                      json={"format": "odt"})
    assert res.status_code == 400
    assert "unsupported" in res.json()["detail"]

    # O3: real TXT artifact, clean download, then tamper.
    task_id = "task_p3_36_t20"
    row = _register_real_artifact(
        task_id, "report_v1.txt",
        b"original bytes for the tamper test" * 4, "txt",
        "text/plain; charset=utf-8")
    res = client.get(f"/api/artifacts/{row['artifact_id']}/download")
    assert res.status_code == 200
    assert res.content == b"original bytes for the tamper test" * 4
    path = Path(row["filepath"])
    path.write_bytes(b"tampered! same-ish but different bytes here!!" * 2)
    res = client.get(f"/api/artifacts/{row['artifact_id']}/download")
    assert res.status_code == 409
    assert "does not match its record" in res.json()["detail"]
    res = client.get(f"/api/artifacts/{row['artifact_id']}/preview")
    assert res.status_code == 409

    # O4: real HTML artifact — preview must be an attachment.
    html_pkg = _build_package()
    html_out = Path(render_artifact(html_pkg, "html", str(tmp_path / "r.html")))
    html_row = _register_real_artifact(
        "task_p3_36_t20_html", "report_v1.html", html_out.read_bytes(),
        "html", "text/html; charset=utf-8")
    res = client.get(f"/api/artifacts/{html_row['artifact_id']}/preview")
    assert res.status_code == 200
    assert res.headers["Content-Disposition"].startswith("attachment")
    assert res.headers["Content-Security-Policy"] == "sandbox"
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    res = client.get(f"/api/artifacts/{html_row['artifact_id']}/download")
    assert res.status_code == 200
    assert res.headers["Content-Disposition"].startswith("attachment")

    # O4 (other half): a PDF preview IS inline, with the same headers.
    pdf_out = Path(render_artifact(pkg, "pdf", str(tmp_path / "r.pdf")))
    pdf_row = _register_real_artifact(
        "task_p3_36_t20_pdf", "report_v1.pdf", pdf_out.read_bytes(),
        "pdf", "application/pdf")
    res = client.get(f"/api/artifacts/{pdf_row['artifact_id']}/preview")
    assert res.status_code == 200
    assert res.headers["Content-Disposition"].startswith("inline")
    assert res.headers["Content-Type"].startswith("application/pdf")
    assert res.headers["Content-Security-Policy"] == "sandbox"
    assert res.headers["X-Content-Type-Options"] == "nosniff"
