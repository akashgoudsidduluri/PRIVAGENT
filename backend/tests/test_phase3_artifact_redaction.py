"""Phase 3, item 3.2 — redact artifact content before rendering (E5 / A-08).

A package carrying an email address, a phone number and a
card-shaped value must render an artifact whose extracted content
contains NO raw value (only the scrub token), while the source
package is left unchanged. A publish-time byte scan must fail an
artifact containing a credential-shaped pattern — the shapes used
here are the ones the codebase already recognises
(``sk-`` + 20 chars, ``AKIA`` + 16 chars, ``4111-2222-3333-4444`` —
see ``test_privacy_failclosed.test_page_text_redaction_and_context_block``)
— with no file published and no artifact row claiming success.
"""
from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest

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

EMAIL = "admin@example.com"
PHONE = "+91 98765 43210"
CARD_DASHED = "4111-2222-3333-4444"
CARD_NUMERIC = 4111111111111111
API_KEY = "sk-1234567890abcdef1234"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


def _build_pii_package() -> ResearchKnowledgePackage:
    """Package with PII/credential-shaped values in claims, evidence,
    tables, findings and summary — every surface 3.2 must scrub."""
    pkg = ResearchKnowledgePackage(
        package_id="pkg_p3_32",
        topic=ResearchTopic(
            title="Contact channels for the Acme support team",
            objective="List how to reach Acme support",
            scope="Public contact details only",
            target_format="markdown",
            subtopics=[
                ResearchSubtopic(
                    subtopic_id="sub_1",
                    title="Support contacts",
                    status="completed",
                    findings_summary=(
                        f"Reach support at {EMAIL} or by phone."
                    ),
                    claim_ids=["clm_1"],
                )
            ],
            findings_summary=f"Primary contact is {EMAIL}.",
        ),
    )
    pkg.add_source(SourceReference(
        source_id="src_1", url="https://example.com/support",
        domain="example.com", title=f"Acme support — write to {EMAIL}",
    ))
    pkg.add_evidence(EvidenceItem(
        evidence_id="ev_1", source_id="src_1",
        quote=f"Email {EMAIL} for help; card on file ends {CARD_DASHED}.",
    ))
    pkg.add_claim(ResearchClaim(
        claim_id="clm_1",
        statement=f"Acme support is reachable at {EMAIL} and on {PHONE}.",
        classification=EvidenceClassification.SINGLE_SOURCE,
        claim_type="general",
        subtopic_id="sub_1",
        primary_source_id="src_1",
        evidence_item_ids=["ev_1"],
        confidence=0.95,
    ))
    pkg.add_claim(ResearchClaim(
        claim_id="clm_2",
        statement=f"Payments use card {CARD_DASHED}; API key is {API_KEY}.",
        classification=EvidenceClassification.SINGLE_SOURCE,
        claim_type="general",
        primary_source_id="src_1",
        evidence_item_ids=["ev_1"],
        confidence=0.95,
    ))
    pkg.add_table(DataTable(
        table_id="tbl_1",
        title="Support contacts",
        headers=["Channel", "Detail"],
        rows=[
            ["Email", EMAIL],
            ["Phone", PHONE],
            ["Card on file", CARD_DASHED],
            ["Card as number", CARD_NUMERIC],
        ],
        caption=f"Contact the team at {EMAIL}.",
        source_ids=["src_1"],
    ))
    return pkg


def _all_text(pkg: ResearchKnowledgePackage) -> str:
    return pkg.to_json()


def test_scrub_package_covers_every_surface_and_keeps_source():
    from app.research.artifact_privacy import scrub_package

    pkg = _build_pii_package()
    before = pkg.to_dict()
    scrubbed = scrub_package(pkg)
    assert scrubbed is not pkg
    blob = _all_text(scrubbed)
    for raw in (EMAIL, PHONE, CARD_DASHED, str(CARD_NUMERIC), API_KEY):
        assert raw not in blob, f"raw value survived scrub_package: {raw}"
    assert "[REDACTED]" in blob
    # Findings summary, evidence quote and source title are scrubbed too.
    assert EMAIL not in (scrubbed.topic.findings_summary or "")
    assert EMAIL not in scrubbed.evidence["ev_1"].quote
    assert EMAIL not in (scrubbed.sources["src_1"].title or "")
    # The source package is untouched.
    assert pkg.to_dict() == before


def test_rendered_markdown_contains_no_raw_pii_and_source_unchanged(tmp_path):
    from app.research.renderers import render_artifact

    pkg = _build_pii_package()
    before = pkg.to_dict()
    out = tmp_path / "report.md"
    render_artifact(pkg, "markdown", str(out))
    text = out.read_text(encoding="utf-8")
    for raw in (EMAIL, PHONE, CARD_DASHED, str(CARD_NUMERIC), API_KEY):
        assert raw not in text, f"raw value leaked into artifact: {raw}"
    assert "[REDACTED]" in text
    # The stored/source package must NOT be mutated by rendering.
    assert pkg.to_dict() == before
    assert EMAIL in _all_text(pkg)


def test_rendered_xlsx_contains_no_raw_pii(tmp_path):
    import openpyxl

    from app.research.renderers import render_artifact

    pkg = _build_pii_package()
    out = tmp_path / "report.xlsx"
    render_artifact(pkg, "xlsx", str(out))
    wb = openpyxl.load_workbook(str(out), read_only=True, data_only=True)
    try:
        cells = [
            str(v) for ws in wb.worksheets
            for row in ws.iter_rows(values_only=True)
            for v in row if v is not None
        ]
    finally:
        wb.close()
    blob = "\n".join(cells)
    for raw in (EMAIL, PHONE, CARD_DASHED, str(CARD_NUMERIC), API_KEY):
        assert raw not in blob, f"raw value leaked into XLSX: {raw}"
    assert "[REDACTED]" in blob


def test_byte_scan_detects_credential_shapes(tmp_path):
    from app.research.artifact_privacy import scan_rendered_artifact

    clean = tmp_path / "clean.md"
    clean.write_text("# Report\nNo secrets here.\n", encoding="utf-8")
    assert scan_rendered_artifact(str(clean)) == (True, "clean")

    leaked = tmp_path / "leaked.md"
    leaked.write_text(f"# Report\nKey: {API_KEY}\n", encoding="utf-8")
    ok, detail = scan_rendered_artifact(str(leaked))
    assert ok is False
    assert "api_key" in detail

    aws = tmp_path / "aws.md"
    aws.write_text(f"# Report\nKey: {AWS_KEY}\n", encoding="utf-8")
    ok, detail = scan_rendered_artifact(str(aws))
    assert ok is False
    assert "aws_key" in detail

    # ZIP containers (XLSX/DOCX/PPTX): the credential hides inside a
    # compressed entry, invisible in the raw bytes — the scan must
    # still catch it.
    zipped = tmp_path / "fake.xlsx"
    with zipfile.ZipFile(str(zipped), "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", f"<t>{AWS_KEY}</t>")
    ok, detail = scan_rendered_artifact(str(zipped))
    assert ok is False
    assert "aws_key" in detail
    assert "sharedStrings.xml" in detail

    ok, detail = scan_rendered_artifact(str(tmp_path / "missing.md"))
    assert ok is False
    assert "unreadable" in detail


def test_publish_time_scan_fails_artifact_no_file_no_row(tmp_path, monkeypatch):
    """A renderer that leaks a credential into the file must not
    publish: the file is removed and render_artifact raises, so no
    caller can register a success row for it."""
    from app.research.artifact_privacy import ArtifactBlockedError
    from app.research.renderers import render_artifact

    pkg = _build_pii_package()
    out = tmp_path / "report.md"

    from app.research.renderers import markdown_renderer as md_mod

    def _leaky_render(self, leak_pkg, output_path, **kwargs):
        Path(output_path).write_text(
            f"# Report\nLeaked key: {AWS_KEY}\n", encoding="utf-8"
        )
        return str(output_path)

    monkeypatch.setattr(md_mod.MarkdownRenderer, "render", _leaky_render)
    with pytest.raises(ArtifactBlockedError):
        render_artifact(pkg, "markdown", str(out))
    assert not out.exists()


def test_finalize_records_failure_and_registers_nothing(tmp_path, monkeypatch):
    """End to end through _finalize_research_artifacts: a credential
    in the rendered bytes is an accurate failure — an error entry,
    no artifact row, no file left behind."""
    import app.db as db_mod
    from app.loop_research import _finalize_research_artifacts
    from app.research.renderers import markdown_renderer as md_mod

    pkg = _build_pii_package()
    instruction = "Research Acme support contacts and give me a markdown report."
    task_id = "task_p3_32_blocked"
    wm = {
        "research_knowledge_package": pkg.to_dict(),
        "requested_format": "markdown",
        "instruction": instruction,
    }
    saved: list[dict] = []
    monkeypatch.setattr(db_mod, "save_artifact", lambda rec, db_path=None: saved.append(rec) or rec)
    monkeypatch.setattr(db_mod, "save_research_package", lambda *a, **k: None)

    def _leaky_render(self, leak_pkg, output_path, **kwargs):
        Path(output_path).write_text(
            f"# Report\nLeaked key: {AWS_KEY}\n", encoding="utf-8"
        )
        return str(output_path)

    monkeypatch.setattr(md_mod.MarkdownRenderer, "render", _leaky_render)
    artifacts_dir = Path(__file__).resolve().parents[1] / "data" / "artifacts" / task_id
    try:
        art = _finalize_research_artifacts(task_id, "chat_p3_32", wm)
        assert art is None
        assert saved == [], "no artifact row may claim success"
        errors = wm.get("research_artifact_errors") or []
        assert errors, "failure must be recorded, not silent"
        assert "credential" in str(errors[0].get("error", "")).lower()
        assert not list(artifacts_dir.glob("*.md")), "no file may be published"
    finally:
        shutil.rmtree(artifacts_dir, ignore_errors=True)


def test_comparison_package_scrubs_tracker_pii():
    from app.loop_research import build_comparison_package

    instruction = (
        "Find the lowest price for the Logitech MX Master 3S wireless mouse "
        "across Amazon.in and Flipkart. Give the detailed comparison in a xcel."
    )
    tracker = {"required_sites": {
        "amazon": {"site_key": "amazon", "name": "Amazon", "domains": ["amazon.in"],
                   "default_url": "https://www.amazon.in/s?k=logitech+mx+master+3s",
                   "status": "completed",
                   "data": {"price": "₹8,499", "url": "https://www.amazon.in/dp/B09X",
                            "variant": f"Graphite — questions to {EMAIL}",
                            "image": "https://m.media-amazon.com/images/I/amz.jpg"}},
        "flipkart": {"site_key": "flipkart", "name": "Flipkart", "domains": ["flipkart.com"],
                     "default_url": "https://www.flipkart.com/search?q=logitech+mx+master+3s",
                     "status": "completed",
                     "data": {"price": "₹8,999", "url": "https://www.flipkart.com/product/p/itm1",
                              "variant": "Graphite", "image": ""}},
    }, "total_count": 2}
    pkg = build_comparison_package(
        "task_p3_32_cmp", instruction, tracker,
        summary_msg=f"Amazon is cheapest at ₹8,499 — call {PHONE} to order.",
    )
    assert pkg is not None
    blob = _all_text(pkg)
    assert EMAIL not in blob
    assert PHONE not in blob
    assert "[REDACTED]" in blob
    # The tracker itself is untouched.
    assert EMAIL in tracker["required_sites"]["amazon"]["data"]["variant"]


def test_job_spreadsheet_scrubs_listing_pii(tmp_path):
    import openpyxl

    from app.extractors.resume import ResumeProfile
    from app.research.job_discovery import (
        JobListing,
        build_job_package,
        render_job_spreadsheet,
    )

    profile = ResumeProfile(
        name="Test Candidate", email="candidate@example.com",
        skills=["Python"], target_roles=["Python Developer"],
    )
    job = JobListing(
        title="Python Developer", company="Acme",
        url="https://example.com/jobs/1", source="RemoteOK",
        snippet=f"Apply by emailing {EMAIL} or calling {PHONE}.",
        salary=f"Card {CARD_DASHED} on file",
        score=70, matched_skills=["Python"],
        match_reasons=["skill match in title/tags: Python (+15)"],
    )
    pkg = build_job_package(profile, [job], [
        {"source": "Test", "status": "ok", "fetched": 1},
    ])
    assert EMAIL in _all_text(pkg)  # build step keeps source text
    out = tmp_path / "jobs.xlsx"
    render_job_spreadsheet(pkg, str(out))
    wb = openpyxl.load_workbook(str(out), read_only=True, data_only=True)
    try:
        cells = [
            str(v) for ws in wb.worksheets
            for row in ws.iter_rows(values_only=True)
            for v in row if v is not None
        ]
    finally:
        wb.close()
    blob = "\n".join(cells)
    for raw in (EMAIL, PHONE, CARD_DASHED):
        assert raw not in blob, f"raw value leaked into job XLSX: {raw}"
    assert "[REDACTED]" in blob
    # The source package is unchanged by the render.
    assert EMAIL in _all_text(pkg)
