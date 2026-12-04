# Artifact Acceptance Tests — Phase 3, item 3.6

Acceptance tests for rendered artifacts. Unlike the other Phase 3
test files — which assert *behaviour* (the 3.2 scrub, the 3.2 byte
scan, 3.3 versioning, the 3.5 O1–O6 endpoint rules) — every test here
asserts **file contents**: each test renders a real artifact from real
content through the real pipeline and then opens the file itself
(magic bytes, extracted text via pypdf / python-docx / python-pptx /
openpyxl, sheet/cell values, CSV rows, Markdown content). An API
status or a file extension is never the assertion.

Suite: `backend/tests/test_phase3_artifact_acceptance.py` (20 tests,
T01–T20). Run it with:

```bash
cd backend && /home/hatch/.venvs/privagent/bin/python -m pytest -q -p no:cacheprovider tests/test_phase3_artifact_acceptance.py
```

## The fixture

One small research package, shared by T01–T17 and T20:

- Topic: *Logitech MX Master 3S price comparison across Amazon.in
  and Flipkart* (2 sources: `amazon.in`, `flipkart.com`).
- 3 sourced claims: 2 single-source (Amazon ₹… / Flipkart ₹…), 1
  corroborated by both sources — each carrying evidence items, because
  `ResearchClaim.validate_classification_integrity` downgrades a claim
  with no evidence items to `UNVERIFIED` / 0.4 confidence.
- 1 comparison table (Retailer / Price (INR) / Delivery / Warranty,
  2 rows).
- PII seeded in the claim, the findings summary and the table caption:
  email `researcher@example.com`, phone `+91 98765 43210`.

Monitoring fixtures (T18–T19) use the 3.4 builders against a throwaway
sqlite DB: a mission with 4 events, and a scheduled job with 2 runs
(baseline ₹35,990 → current ₹32,990, threshold ₹34,000).

## T01–T20

| # | Test | What it asserts on the file |
|---|---|---|
| T01 | PDF integrity | `%PDF-` magic, ≥1 page, ≥200 chars extracted text, all 3 claims + both source domains present, read-back gate passes. |
| T02 | DOCX integrity | `PK` zip, required parts (`[Content_Types].xml`, `word/document.xml`, header/footer), claims in paragraphs, table headers + values from the table object, evidence-tier footer; every table's column widths sum to the 6.5in content width. |
| T03 | PPTX integrity | `PK` zip, `ppt/presentation.xml` + slides, ≥3 slides, every slide carries the evidence-tier footer and its `N / total` number. |
| T04 | XLSX integrity | `PK` zip, exact 4 sheet names, comparison-sheet headers + both rows, Verified Claims classifications/confidences (`single_source` 92.0%, `independently_corroborated` 88.0%), Sources sheet URLs, evidence-tier row on Executive Summary. |
| T05 | CSV integrity | Header + 2 rows with exact values; read-back gate passes (see the gate fix below). |
| T06 | Markdown | YAML frontmatter counts, H1, claims with `[1]` / `[2]` / `[1, 2]` citations, GFM table, references URLs, evidence-tier footer. |
| T07 | TXT | Title, claims, table, sources all present; no line over 100 chars; evidence phrase intact. |
| T08 | HTML | No `<script>`, no `javascript:` hrefs, claims + citations, table cells, evidence footer, `<title>`; semantic tags `<main>`, `<header>`, `<footer>`, `<section>`, `<table>` present. |
| T09 | Claims + citations, every format | Each claim statement verbatim with its citation bracket in PDF/DOCX/PPTX/XLSX/MD/HTML/TXT (CSV is the raw data table only). Also: the rupee sign survives verbatim in all non-PDF formats, and the XLSX comparison sheet stores a pure currency amount as a number (8499). |
| T10 | Tables, every format | Headers + both data rows in PDF/DOCX/PPTX/MD/TXT/HTML (XLSX cell-by-cell in T04, CSV in T05). |
| T11 | Evidence-tier footer | The 3.5 O5 line in every format except CSV (a pure data export by design); `VERIFIED DELIVERABLE`, `Confidential & Verified` and `Verified Technical Intelligence` absent from all 8 files. |
| T12 | No raw PII | Email + phone absent from all 8 files (extracted text **and** ZIP entries); `[REDACTED]` present where the value was; source package unmutated. |
| T13 | PDF table header repeats | The comparison table's header row repeats on the page carrying its data rows; no page is near-empty (<100 chars). Regression for the `repeatRows=1` fix. |
| T14 | Title casing | `MX Master 3S` stays `MX Master 3S` (not `Mx Master 3s`) in the PDF/DOCX title; long shouted words still fold (`QUANTUM MECHANICS AND AI` → `Quantum Mechanics And AI`). Regression for the `smart_title_case` fix. |
| T15 | PPTX full citations | The corroborated claim cites `[1, 2]` on its slides, not just `[1]`. Regression for the PPTX citation fix. |
| T16 | PPTX text fit | Every text frame's estimated height (0.6em average glyph width, 1.25× line height — deliberately conservative) fits its box; tables stay above the footer band. |
| T17 | Versioned re-render | v1 file still exists and passes the read-back gate after v2 is registered; v1/v2 prices differ; rows chain parent → child, v1 `superseded`. |
| T18 | Monitoring XLSX | 4 stored events → header + exactly 4 rows, `HISTORY_COLUMNS`, exact values, oldest first; CSV rows equal XLSX rows. |
| T19 | Run-report MD | Run metadata, baseline vs current prices, `Condition verdict: condition met`; CSV field rows match. |
| T20 | Endpoints (O2/O3/O4) | Unknown format raises `ValueError` + re-export returns 400; tampered file download **and** preview return 409; HTML preview is `attachment` with CSP `sandbox` + `nosniff`; PDF preview is `inline` with the same headers. |

## Numbering note — the audit plan's T01–T20

`~/workspace/audit-8c5482e/ARTIFACT_ACCEPTANCE_TESTS.md` (the audit
plan, 266 lines) defines a *broader* T01–T20 covering chat flows,
notifications, the workspace UI, restart persistence, rename/delete
and dedup. This suite implements the **file-content acceptance
subset** of that plan, numbered T01–T20 as specified in the Phase 3
item 3.6 brief. Overlap with the audit plan:

| Audit-plan test | Status in 3.6 |
|---|---|
| T01–T03 (PDF/DOCX/PPTX content) | Covered by 3.6 T01–T03 (+ T09–T12). |
| T04 (versioning) | Covered by 3.6 T17. |
| T07 (monitoring XLSX/CSV) | Covered by 3.6 T18. |
| T08(b) (run report) | Covered by 3.6 T19 (builder level; the chat-flow half is not 3.6). |
| T17 (redaction) | Covered by 3.6 T12 for email/phone; OTP + token shapes are covered by `test_phase3_artifact_redaction.py` (3.2), not duplicated here. |
| T18 (unknown format) | Covered by 3.6 T20 (O2). |
| T19 (preview safety) | Covered by 3.6 T20 (O4), including the PDF-inline half. |
| T20 (download validity/tamper) | Covered by 3.6 T20 (O3). Note: the audit plan also expects the row to be marked `failed`; the implemented behaviour refuses with 409 and leaves the row untouched — the 409 refusal is what is pinned. |
| T05 (dedup), T06 (rename/delete), T09–T16, L1–L3 | **Not** in 3.6: covered by other Phase 3 items/tests, or laptop-only (L1–L3). |

## Visual inspection — findings, measurements, fixes

Samples (rendered by the real pipelines, runtime data, never
committed) live in `~/workspace/audit-8c5482e/phase3-samples/`:
`research-report.pdf` (6,837 B, 3 pp.), `research-report.docx`
(40,143 B), `research-report.pptx` (36,688 B, 6 slides),
`monitoring-history_v1.xlsx` (5,150 B, header + 4 rows),
`scheduled-run-report_v1.md` (796 B, 25 lines, verdict
`condition met`).

Findings, all measured by extracting text/layout programmatically
(page/paragraph/slide/cell inventories, line lengths, table shapes):

1. **PDF table split without its header (fixed).** The comparison
   table split so its header stayed on page 1 while both data rows
   flowed onto page 2 — which held only 313 chars / 12 lines with no
   column labels. Fix: `repeatRows=1` on the PDF data table and the
   provenance ledger (`pdf_renderer.py`). After the fix page 2 holds
   573 chars / 19 lines with the header repeated. Page 2 is still the
   sparsest page; that is flow, not loss — nothing is truncated.
   Pinned by T13.
2. **Title-caser mangled product names (fixed).** The document plan
   title-cased the topic title, turning `MX Master 3S` into
   `Mx Master 3s` in the PDF/DOCX title, header and footer.
   Fix: `smart_title_case` now preserves model-number tokens (digit +
   uppercase, e.g. `3S`, `S23`) and short (≤2-char) all-caps
   initialisms (`MX`), while long shouted words still fold
   (`text_utils.py`). Pinned by T14. Residual: `iPhone` still becomes
   `Iphone` (pre-existing CamelCase-branch limitation, out of scope).
3. **PPTX cited only the primary source (fixed).** A corroborated
   claim read as `[1]` on its slides while every other format shows
   `[1, 2]`. Fix: PPTX now uses the shared `format_citation_brackets`
   helper in all three claim loops (`pptx_renderer.py`). Pinned by
   T15.
4. **TXT footer ran to 157 chars on one line (fixed).** The renderer
   wraps body text at 100 columns but the footer was a single line.
   Fix: the footer is now two lines (generated-line, then the
   evidence-tier line intact — a plain `textwrap.fill` would have
   split `N source(s) cited` across lines and broken the O5 test)
   (`txt_renderer.py`). Whole file now ≤98 chars/line. Pinned by T07.
5. **XLSX stamped the evidence tier nowhere (fixed).** Every other
   format carries the 3.5 O5 line; the workbook had no trace of it.
   Fix: an `Evidence tier` row on the Executive Summary sheet, with
   wrapping (`xlsx_renderer.py`). Pinned by T04. CSV deliberately has
   no footer line — it is a pure data export.
6. **CSV could never pass the read-back gate (fixed).** The finalize
   loop runs `verify_rendered_artifact` for every format, and the
   shared text branch demanded a source domain in the file — which a
   data-table CSV can never carry. Every CSV deliverable rendered
   fine and was then dropped with `CSV cites none of the package
   sources`. Fix: the CSV branch now checks that the file parses with
   a header + ≥1 data row (`loop_research.py`). No existing test
   pinned the old behaviour. Pinned by T05.
7. **Rupee sign renders as a black square in PDF (FOUND, NOT fixed).**
   `₹8,499` in a claim extracts from the PDF as `■8,499` (U+25A0):
   ReportLab's built-in Helvetica (WinAnsi) has no ₹ glyph. All other
   formats render ₹ correctly (pinned by T09: ₹ verbatim in
   DOCX/XLSX/MD/TXT/HTML/CSV, and the XLSX sheet stores a pure
   currency amount as the number 8499). The fix — embedding a
   rupee-capable TTF in the PDF renderer — changes font metrics for
   every PDF and is a follow-up item, not a 3.6 change; it is
   deliberately **not** pinned as correct behaviour here.
8. **PDF footer does not overlap the page number (measured, no fix
   needed).** The 121-char footer line at 8pt Helvetica is 443.3pt
   wide; it ends at x=497.3 while `Page N of 3` starts at x=517.1 —
   a ~20pt gap.
9. **PPTX text fit (measured, no fix needed).** Fullest frame is the
   executive summary (555 chars, estimates ~2.6in in a 4.8in box at
   the conservative 0.6em estimate). All frames pass T16.
10. **Section numbers skip (observed, not changed).** With no
    formulas/visuals/contradictions the PDF/MD number sections
    1, 2, 4, 7 — the plan's fixed numbering, not a rendering defect.

## Deliberate omissions

- No test pins the PDF rupee glyph (see finding 7) — pinning `■`
  would enshrine the wrong output.
- No tagged-PDF / bookmark assertions: ReportLab's
  `SimpleDocTemplate` produces neither; that is a feature, not an
  acceptance check on current behaviour.
- XLSX summary formulas (`AVERAGE`/`MIN`/`MAX`) are covered by
  `test_document_renderers.py`, not repeated here; the 3.6 fixture
  keeps a single table as specified.
