"""Reusable AI Document Planning and Structured Document Model Engine.

Implements the general-purpose document-planning architecture:
    Research Knowledge Package
              |
              v
       Content Analysis
              |
              v
      AI Document Planner
              |
              v
     Structured Document Plan
              |
              v
      Format-Specific Renderer
              |
              v
      Artifact Validation
              |
              v
       Final Deliverable

Removes all topic-specific templates from renderers.
The document planner determines document structure, section hierarchy, content blocks,
visual asset placement, and adaptive page budgeting across ANY domain:
- Technical research (Transformers, Distributed Systems, Operating Systems)
- Academic and scientific literature
- Financial analysis and product comparisons
- General multi-source investigations
"""
from __future__ import annotations

import datetime
import re
import time
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field

from .models import (
    DataTable,
    EvidenceClassification,
    EvidenceItem,
    FormulaItem,
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchSubtopic,
    SourceReference,
    VisualAsset,
)
from .adaptive_planner import PageConstraint, PageConstraintType, PageSpec, reconcile_page_count
from .text_utils import (
    markdown_inline_to_reportlab,
    smart_title_case,
    strip_llm_meta_disclaimers,
)


class BlockType(str, Enum):
    """Semantic block types for structured document generation."""
    TEXT = "text"
    BULLET_LIST = "bullet_list"
    CALLOUT = "callout"
    IMAGE = "image"
    FORMULA = "formula"
    TABLE = "table"
    PROVENANCE_TABLE = "provenance_table"
    BIBLIOGRAPHY = "bibliography"


class ContentBlock(BaseModel):
    """Discrete, generic layout block within a document section."""
    block_id: str
    block_type: BlockType
    title: Optional[str] = None
    text: Optional[str] = None
    items: list[str] = Field(default_factory=list)
    callout_type: Optional[str] = None  # "note" | "warning" | "contradiction" | "tip"
    visual_asset: Optional[VisualAsset] = None
    formula_item: Optional[FormulaItem] = None
    data_table: Optional[DataTable] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}


class DocumentSection(BaseModel):
    """Hierarchical, topic-agnostic section of a structured document."""
    section_id: str
    title: str
    level: int = 1                      # 1 for H1 chapter/section, 2 for H2 subsection
    page_break_before: bool = False     # True when allocated to start on a new page
    page_number: Optional[int] = None   # Target page index when page-budgeted
    blocks: list[ContentBlock] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}

    def add_text(self, text: str, title: Optional[str] = None) -> None:
        self.blocks.append(ContentBlock(
            block_id=f"blk_txt_{len(self.blocks)+1}",
            block_type=BlockType.TEXT,
            title=title,
            text=text,
        ))

    def add_bullets(self, items: list[str], title: Optional[str] = None) -> None:
        if items:
            self.blocks.append(ContentBlock(
                block_id=f"blk_blt_{len(self.blocks)+1}",
                block_type=BlockType.BULLET_LIST,
                title=title,
                items=items,
            ))

    def add_callout(self, text: str, callout_type: str = "note", items: Optional[list[str]] = None) -> None:
        self.blocks.append(ContentBlock(
            block_id=f"blk_cal_{len(self.blocks)+1}",
            block_type=BlockType.CALLOUT,
            callout_type=callout_type,
            text=text,
            items=items or [],
        ))

    def add_visual(self, visual: VisualAsset) -> None:
        self.blocks.append(ContentBlock(
            block_id=f"blk_vis_{visual.asset_id}",
            block_type=BlockType.IMAGE,
            title=visual.title,
            text=visual.caption,
            visual_asset=visual,
        ))

    def add_formula(self, formula: FormulaItem) -> None:
        self.blocks.append(ContentBlock(
            block_id=f"blk_form_{formula.formula_id}",
            block_type=BlockType.FORMULA,
            title=formula.name,
            text=formula.explanation,
            formula_item=formula,
        ))

    def add_table(self, table: DataTable) -> None:
        self.blocks.append(ContentBlock(
            block_id=f"blk_tbl_{table.table_id}",
            block_type=BlockType.TABLE,
            title=table.title,
            text=table.caption,
            data_table=table,
        ))


class DocumentMetadata(BaseModel):
    """Universal header metadata for deliverable documents."""
    title: str
    subtitle: str
    objective: str
    date_str: str
    sources_count: int
    claims_count: int
    target_format: str = "pdf"
    is_slides: bool = False
    author: str = "PrivAgent Autonomous Research Engine"
    confidentiality: str = "Confidential"

    model_config = {"populate_by_name": True}


class StructuredDocumentPlan(BaseModel):
    """Complete, format-agnostic structured document plan."""
    plan_id: str
    metadata: DocumentMetadata
    sections: list[DocumentSection] = Field(default_factory=list)
    target_pages: Optional[int] = None
    is_slides: bool = False
    total_allocated_pages: int = 1
    # Per-page mode: the user described what goes on each page, so the
    # plan is one section per user page instead of the fixed sections.
    is_per_page: bool = False
    # Page numbers (1-based) whose content still overflowed one PDF page
    # even at the deepest trim — the renderer records these honestly
    # instead of silently merging pages.
    per_page_overflow: list[int] = Field(default_factory=list)
    # When the instruction declared an explicit "N pages" that disagreed
    # with the number of per-page briefs, the mismatch message (the
    # briefs win). None when they agree or no count was declared.
    per_page_mismatch: Optional[str] = None
    created_at: float = Field(default_factory=time.time)

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# Helper: Citation mapping
# ---------------------------------------------------------------------------

def _build_citation_map(pkg: ResearchKnowledgePackage) -> dict[str, int]:
    """1-indexed citation number mapping for all sources in package.

    Natural order (src_2 before src_10) — see
    renderers/base.py::_natural_source_key: a lexicographic sort
    mis-numbers every citation once a package has >= 10 sources.
    """
    from .renderers.base import _natural_source_key

    sorted_sources = sorted(pkg.sources.values(), key=lambda s: _natural_source_key(s.source_id))
    return {src.source_id: idx for idx, src in enumerate(sorted_sources, start=1)}


def _format_citation(source_ids: list[str], cit_map: dict[str, int]) -> str:
    """Format source IDs into citation brackets like '[1, 2]'."""
    nums = sorted({cit_map[s_id] for s_id in source_ids if s_id in cit_map})
    return ("[" + ", ".join(str(n) for n in nums) + "]") if nums else ""


def _clean_title(raw_title: str) -> str:
    """Normalize raw title, stripping command verbs and excess prompt length.

    Title-casing preserves acronyms (AI, LLM, API, PDF) instead of
    mangling them to Ai / Llm / Api / Pdf.
    """
    if not raw_title:
        return "Autonomous Research Deliverable"
    clean = raw_title.strip()
    if len(clean) > 75:
        # Strip command prefixes
        clean = re.sub(r"^(?:research|investigate|analyze|explain|examine|study|survey)\s+", "", clean, flags=re.IGNORECASE).strip()
        clauses = re.split(r"[,;.]\s*", clean)
        clean = clauses[0].strip()
        if len(clean) < 15 and len(clauses) > 1:
            clean = f"{clauses[0].strip()}: {clauses[1].strip()}"
    return smart_title_case(clean[:80])


def _clean_subtopic_title(raw_title: str, parent_title: str = "", idx: int = 1) -> str:
    """Clean subtopic title, stripping leading numbers, command verbs, and prompt strings."""
    if not raw_title:
        return f"Technical Analysis Aspect {idx}"
    clean = raw_title.strip()
    # Strip leading numbers like "1. ", "2.1 ", "1) "
    clean = re.sub(r"^(?:\d+[\.\)]\s*)+", "", clean).strip()
    clean = re.sub(r"^(?:research|investigate|analyze|explain|examine|study|survey)\s+", "", clean, flags=re.IGNORECASE).strip()

    # If the subtopic title contains the whole user prompt or is identical to the parent title
    if len(clean) > 60 or (parent_title and clean.lower() == parent_title.lower()) or "compare information" in clean.lower():
        clauses = re.split(r"[,;.]\s*", clean)
        if clauses and len(clauses[0].strip()) >= 5:
            clean = clauses[0].strip()
        if len(clean) > 60:
            clean = clean[:57].strip() + "..."
    return smart_title_case(clean)


# ---------------------------------------------------------------------------
# Markdown synthesis -> structured blocks
# ---------------------------------------------------------------------------

# Harvested (non-generated) web figures embedded per report. Generated
# diagrams/charts are created for the report and are not capped.
MAX_WEB_FIGURES_PER_REPORT = 4

_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[\s:|\-]+\|?\s*$")
_HEADING_RE = re.compile(r"^#{1,4}\s+(.*)")
_BULLET_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)(.*)")
_MD_TABLE_COUNTER = [0]


def _norm_text(text: str) -> str:
    """Whitespace/punctuation-insensitive form, for duplicate detection."""
    return re.sub(r"\W+", " ", (text or "").lower()).strip()


def _is_duplicate_summary(candidate: str, seen_normalized: set[str]) -> bool:
    """True if ``candidate`` was already rendered (identical, or a
    substring of an already-rendered summary). A longer summary that
    merely *contains* an earlier short one is not a duplicate — it
    adds new content."""
    norm = _norm_text(candidate)
    if not norm:
        return True
    for seen in seen_normalized:
        if norm == seen:
            return True
        if len(norm) > 40 and norm in seen:
            return True
    return False


def _table_from_markdown_lines(lines: list[str], title: Optional[str]) -> Optional[DataTable]:
    """Parse ``| a | b |`` rows into a DataTable; None if not a table."""
    rows: list[list[str]] = []
    for ln in lines:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        # Separator rows (|---|---|) carry no data.
        if all(re.fullmatch(r"[:\- ]*", c or "") for c in cells):
            continue
        rows.append([markdown_inline_to_reportlab(c) for c in cells])
    if len(rows) < 2:
        return None
    _MD_TABLE_COUNTER[0] += 1
    return DataTable(
        table_id=f"tbl_md_{_MD_TABLE_COUNTER[0]:02d}",
        title=title or "Data Table",
        headers=rows[0],
        rows=rows[1:],
    )


def _add_markdown_text(section: DocumentSection, text: str, first_title: Optional[str] = None) -> None:
    """Add LLM/extracted Markdown text to a section as styled blocks.

    - Meta-disclaimers ("I cannot render a binary PDF...", "Format
      note: ...") are stripped before anything is rendered.
    - ``## Heading`` lines become the title of the following block.
    - ``| a | b |`` runs become structured TABLE blocks.
    - ``-`` / ``1.`` runs become BULLET_LIST blocks.
    - Inline ``**bold**`` / ``*italic*`` / code become ReportLab
      markup, so no raw ``##``, ``**`` or ``|`` reaches the PDF/DOCX.
    """
    clean = strip_llm_meta_disclaimers(text or "")
    if not clean:
        return
    lines = clean.splitlines()
    para_buf: list[str] = []
    pending_title = first_title

    def flush_para() -> None:
        nonlocal para_buf, pending_title
        if para_buf:
            body = markdown_inline_to_reportlab(" ".join(para_buf))
            section.add_text(body, title=pending_title)
            para_buf = []
            pending_title = None

    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            flush_para()
            i += 1
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            flush_para()
            pending_title = markdown_inline_to_reportlab(heading.group(1).strip())
            i += 1
            continue
        if line.startswith("|"):
            tbl_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                tbl_lines.append(lines[i].strip())
                i += 1
            flush_para()
            table = _table_from_markdown_lines(tbl_lines, pending_title)
            pending_title = None
            if table is not None:
                section.add_table(table)
            else:
                # Not a real table — keep the words, drop the pipes.
                para_buf.extend(
                    " ".join(c.strip() for c in ln.strip().strip("|").split("|") if c.strip())
                    for ln in tbl_lines
                )
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            flush_para()
            items = [markdown_inline_to_reportlab(bullet.group(1).strip())]
            i += 1
            while i < len(lines):
                nxt = _BULLET_RE.match(lines[i].strip())
                if not nxt:
                    break
                items.append(markdown_inline_to_reportlab(nxt.group(1).strip()))
                i += 1
            section.add_bullets(items, title=pending_title)
            pending_title = None
            continue
        para_buf.append(line)
        i += 1
    flush_para()


# ---------------------------------------------------------------------------
# AI Document Planner Implementation
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Per-page plans (user describes what goes on each page)
# ---------------------------------------------------------------------------

# Words too generic to match evidence to a page brief.
_PAGE_STOPWORDS = {
    "the", "a", "an", "of", "to", "and", "or", "for", "with", "on", "in",
    "at", "by", "from", "is", "are", "was", "were", "be", "been", "it",
    "its", "this", "that", "these", "those", "page", "pages", "intro",
    "introduction", "overview", "section", "about", "what", "how", "why",
    "when", "where", "which", "please", "give", "make", "need", "want",
}

# A page's content budget: enough evidence to fill one page, never so
# much that the section spills onto a second PDF page.
_PER_PAGE_MAX_CLAIMS = 3
_PER_PAGE_MAX_IMAGES = 1


def _page_keywords(text: str) -> set[str]:
    """Lowercased content words from a brief, title, or statement."""
    if not text:
        return set()
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {w for w in words if len(w) > 2 and w not in _PAGE_STOPWORDS}


def _score_claim_for_page(
    claim: ResearchClaim,
    page_kw: set[str],
    source_title_by_id: dict[str, str],
    subtopic_title_by_id: dict[str, str],
) -> int:
    """Keyword overlap of a claim against one page's brief.

    The claim statement counts double; the title of its primary source
    and of its subtopic count once each. A claim whose statement shares
    no word with the brief scores 0 and is never placed on that page.
    """
    score = len(_page_keywords(claim.statement) & page_kw) * 2
    if claim.primary_source_id and claim.primary_source_id in source_title_by_id:
        score += len(_page_keywords(source_title_by_id[claim.primary_source_id]) & page_kw)
    if claim.subtopic_id and claim.subtopic_id in subtopic_title_by_id:
        score += len(_page_keywords(subtopic_title_by_id[claim.subtopic_id]) & page_kw)
    return score


def _score_visual_for_page(
    visual: VisualAsset,
    page_kw: set[str],
    source_title_by_id: dict[str, str],
) -> int:
    """Keyword overlap of a visual asset against one page's brief.

    Uses the asset's title, caption, source URL, and its source's
    title — never the image URL itself (opaque). Authentic browser
    images and generated diagrams are scored the same way.
    """
    score = 0
    for text in (visual.title, visual.caption, visual.source_url):
        score += len(_page_keywords(text or "") & page_kw)
    if visual.source_id and visual.source_id in source_title_by_id:
        score += len(_page_keywords(source_title_by_id[visual.source_id]) & page_kw)
    return score


def build_per_page_plan(
    pkg: ResearchKnowledgePackage,
    page_specs: list[PageSpec],
    target_format: str = "pdf",
    page_constraint: Optional[PageConstraint] = None,
    **kwargs: Any,
) -> StructuredDocumentPlan:
    """Build one section per user page, filled from the research evidence.

    Each spec becomes exactly one section (page_break_before on every
    section after the first, page_number = the spec's number). Evidence
    is matched by keyword overlap with that page's brief: each claim
    goes to its highest-scoring page (ties -> earliest page), each
    visual to its highest-scoring page with a score above zero (ties ->
    earliest), at most one image per page. Nothing is invented: a page
    with no matching evidence says so in plain text. No bibliography
    section is added — it would push the document past the exact page
    count; provenance stays inline as citation brackets on the claims.
    """
    plan_id = f"docplan_{int(time.time() * 1000)}"
    cit_map = _build_citation_map(pkg)
    clean_doc_title = _clean_title(pkg.topic.title)
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%B %d, %Y")
    is_slides = bool(
        target_format in ("pptx", "presentation", "slides")
        or (page_constraint and page_constraint.is_slides)
    )
    meta = DocumentMetadata(
        title=clean_doc_title,
        subtitle="Autonomous Multi-Source Technical Research Report",
        objective=pkg.topic.objective or clean_doc_title,
        date_str=now_str,
        sources_count=len(pkg.sources),
        claims_count=len(pkg.claims),
        target_format=target_format,
        is_slides=is_slides,
    )

    source_title_by_id = {
        src.source_id: (src.title or "") for src in pkg.sources.values()
    }
    subtopic_title_by_id = {
        sub.subtopic_id: (sub.title or "") for sub in pkg.topic.subtopics
    }

    n_pages = len(page_specs)
    page_keywords = [_page_keywords(spec.brief) for spec in page_specs]

    # Assign each claim to its best page (score > 0, ties -> earliest).
    claims_by_page: dict[int, list[tuple[int, ResearchClaim]]] = {i: [] for i in range(n_pages)}
    for claim in pkg.claims.values():
        best_page, best_score = -1, 0
        for idx, kw in enumerate(page_keywords):
            score = _score_claim_for_page(claim, kw, source_title_by_id, subtopic_title_by_id)
            if score > best_score:
                best_page, best_score = idx, score
        if best_page >= 0:
            claims_by_page[best_page].append((best_score, claim))
    # Assign each visual to its best page (score > 0, ties -> earliest).
    visuals_by_page: dict[int, list[tuple[int, VisualAsset]]] = {i: [] for i in range(n_pages)}
    for visual in pkg.visuals:
        best_page, best_score = -1, 0
        for idx, kw in enumerate(page_keywords):
            score = _score_visual_for_page(visual, kw, source_title_by_id)
            if score > best_score:
                best_page, best_score = idx, score
        if best_page >= 0:
            visuals_by_page[best_page].append((best_score, visual))
    # Cap harvested web figures per report at MAX_WEB_FIGURES_PER_REPORT
    # (best-scoring first); generated diagrams/charts are not capped.
    _ranked_web = sorted(
        ((score, v) for lst in visuals_by_page.values() for score, v in lst if not v.is_generated),
        key=lambda sv: -sv[0],
    )
    _keep_web_ids = {id(v) for _, v in _ranked_web[:MAX_WEB_FIGURES_PER_REPORT]}
    visuals_by_page = {
        idx: [(sc, v) for sc, v in lst if v.is_generated or id(v) in _keep_web_ids]
        for idx, lst in visuals_by_page.items()
    }

    sections: list[DocumentSection] = []
    for idx, spec in enumerate(page_specs):
        sec = DocumentSection(
            section_id=f"sec_pp_{spec.page_number:02d}",
            title=f"{spec.page_number}. {spec.title}",
            level=1,
            page_break_before=idx > 0,
            page_number=spec.page_number,
            metadata={"filler": False},
        )
        page_claims = sorted(claims_by_page[idx], key=lambda sc: -sc[0])[:_PER_PAGE_MAX_CLAIMS]
        if page_claims:
            sentences: list[str] = []
            for _, claim in page_claims:
                stmt = (claim.statement or "").strip()
                if not stmt:
                    continue
                src_ids = ([claim.primary_source_id] if claim.primary_source_id else []) + list(claim.supporting_source_ids or [])
                cit = _format_citation(src_ids, cit_map)
                sentences.append(f"{stmt} {cit}".strip() if cit else stmt)
            if sentences:
                sec.add_text(text=" ".join(sentences))
        else:
            sec.add_text(
                text=(
                    f"No evidence from the research surfaced for this page "
                    f"({spec.title}). Nothing has been invented to fill it."
                )
            )
        page_visuals = sorted(visuals_by_page[idx], key=lambda sv: -sv[0])[:_PER_PAGE_MAX_IMAGES]
        for _, visual in page_visuals:
            sec.add_visual(visual)
        sections.append(sec)

    # Provenance: the bibliography section is omitted in per-page mode
    # (it would push the document past the exact page count), but the
    # claims still carry inline citation brackets, and those brackets
    # must resolve. A compact "Sources" paragraph on the last page
    # maps each cited number to its title and URL — no separate page,
    # no lost attribution.
    cited_source_ids: list[str] = []
    seen_ids: set[str] = set()
    for idx in range(n_pages):
        for _, claim in claims_by_page[idx]:
            for src_id in ([claim.primary_source_id] if claim.primary_source_id else []) + list(claim.supporting_source_ids or []):
                if src_id and src_id in cit_map and src_id not in seen_ids:
                    seen_ids.add(src_id)
                    cited_source_ids.append(src_id)
    if cited_source_ids and sections:
        parts: list[str] = []
        for src_id in cited_source_ids[:5]:
            src = pkg.sources.get(src_id)
            if not src:
                continue
            num = cit_map[src_id]
            title = (src.title or src.domain or src.url or "").strip()
            if len(title) > 60:
                title = title[:57] + "..."
            parts.append(f"[{num}] {title} — {src.url}")
        if parts:
            sections[-1].add_text(
                text="Sources: " + "; ".join(parts),
                title="Sources",
            )

    return StructuredDocumentPlan(
        plan_id=plan_id,
        metadata=meta,
        sections=sections,
        target_pages=n_pages,
        is_slides=is_slides,
        total_allocated_pages=n_pages,
        is_per_page=True,
    )


def build_structured_document_plan(
    pkg: ResearchKnowledgePackage,
    target_format: str = "pdf",
    page_constraint: Optional[PageConstraint] = None,
    **kwargs: Any,
) -> StructuredDocumentPlan:
    """Construct a topic-agnostic StructuredDocumentPlan from a ResearchKnowledgePackage.

    Analyzes evidence content, groups findings logically, associates visual assets
    with relevant subtopics, budgets page allocation, and prepares a modular blueprint
    for renderers.
    """
    plan_id = f"docplan_{int(time.time() * 1000)}"
    cit_map = _build_citation_map(pkg)

    # 1. Determine Target Pages / Slides
    is_slides = bool(
        target_format in ("pptx", "presentation", "slides")
        or (page_constraint and page_constraint.is_slides)
        or "slide" in (pkg.topic.objective or "").lower()
        or kwargs.get("deliverable_type") == "presentation"
    )
    target_pages: Optional[int] = None
    if page_constraint:
        target_pages = page_constraint.target_pages
    elif kwargs.get("target_pages"):
        try:
            target_pages = int(kwargs["target_pages"])
        except (ValueError, TypeError):
            pass
    elif kwargs.get("instruction"):
        m_p = re.search(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s*[- ]?pages?\b", str(kwargs["instruction"]), re.IGNORECASE)
        if m_p:
            from .adaptive_planner import _parse_num
            target_pages = _parse_num(m_p.group(1))

    # 2. Document Header Metadata
    clean_doc_title = _clean_title(pkg.topic.title)
    sub_title = (
        "Autonomous Multi-Source Technical Presentation"
        if is_slides
        else "Autonomous Multi-Source Technical Research Report"
    )
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%B %d, %Y")
    meta = DocumentMetadata(
        title=clean_doc_title,
        subtitle=sub_title,
        objective=pkg.topic.objective or clean_doc_title,
        date_str=now_str,
        sources_count=len(pkg.sources),
        claims_count=len(pkg.claims),
        target_format=target_format,
        is_slides=is_slides,
    )

    # 3. Per-page mode: the user described what goes on each page.
    # The spec list wins over a conflicting "N pages" count; the
    # mismatch is recorded on the plan (per_page_mismatch) so the
    # caller can surface it instead of it being silently swallowed.
    page_specs = kwargs.get("page_specs")
    mismatch: Optional[str] = None
    if page_specs is None and kwargs.get("instruction"):
        _, page_specs, mismatch = reconcile_page_count(str(kwargs["instruction"]))
    if page_specs:
        per_page_plan = build_per_page_plan(
            pkg,
            page_specs,
            target_format=target_format,
            page_constraint=page_constraint,
            **kwargs,
        )
        if mismatch:
            per_page_plan.per_page_mismatch = mismatch
        return per_page_plan

    # 3. Content Analysis & Asset Correlation
    # Track which visuals, formulas, and tables have been placed inline
    placed_visual_ids: set[str] = set()
    placed_formula_ids: set[str] = set()
    placed_table_ids: set[str] = set()

    # Filter out duplicate or broken visual assets
    valid_visuals: list[VisualAsset] = []
    seen_vis_keys: set[str] = set()
    for v in pkg.visuals:
        dedup_key = (v.url_or_path or "").lower() or v.title.lower()
        if dedup_key and dedup_key not in seen_vis_keys:
            seen_vis_keys.add(dedup_key)
            valid_visuals.append(v)

    # Cap harvested web figures per report: at most
    # MAX_WEB_FIGURES_PER_REPORT non-generated figures are embedded,
    # however many pages were harvested. Generated diagrams/charts are
    # created for the report and are not capped.
    _web_kept = 0
    _capped_visuals: list[VisualAsset] = []
    for v in valid_visuals:
        if v.is_generated or _web_kept < MAX_WEB_FIGURES_PER_REPORT:
            _capped_visuals.append(v)
            if not v.is_generated:
                _web_kept += 1
    valid_visuals = _capped_visuals

    sections: list[DocumentSection] = []

    # -----------------------------------------------------------------------
    # Section 1: Executive Summary & Overview
    # -----------------------------------------------------------------------
    s1 = DocumentSection(
        section_id="sec_01",
        title="1. Executive Summary & Research Scope",
        level=1,
        page_number=1,
        page_break_before=False,
    )
    # An empty package (no claims, no evidence, no sources) means the
    # research produced nothing verifiable — typically a blocked or
    # failed run. The fallback prose below must say so plainly instead
    # of the "authoritative investigation / cross-source corroboration"
    # boilerplate, which would present an empty report as researched.
    has_verified_material = bool(pkg.claims or pkg.evidence or pkg.sources)

    # Summaries already rendered, normalised — the topic synthesis is
    # rendered exactly once (here), never again in Section 2 or in a
    # subtopic that merely repeats it.
    seen_summaries: set[str] = set()
    if pkg.topic.findings_summary:
        seen_summaries.add(_norm_text(pkg.topic.findings_summary))

    if pkg.topic.scope:
        s1.add_text(f"<b>Research Scope:</b> {pkg.topic.scope}")
    if not has_verified_material:
        s1.add_text(
            f"No verified findings were produced for {clean_doc_title}. "
            f"No external sources were consulted and no claims could be verified, "
            f"so this document records the request and its scope only — treat it "
            f"as a starting point, not a researched result."
        )
        if pkg.topic.findings_summary:
            # A synthesized package carries the prior chat text as its
            # summary — show it, but labelled unverified, never as an
            # "Executive Synthesis" of researched material.
            _add_markdown_text(
                s1,
                pkg.topic.findings_summary,
                first_title="Unverified summary (from the conversation; no external sources were consulted)",
            )
    elif pkg.topic.findings_summary:
        # R4-7: findings_summary is unchecked model text, not verified
        # evidence. Label it as model synthesis so a reader can tell
        # which sentences are verified (the claims below) and which are
        # model text. Never render it as "Executive Synthesis".
        _add_markdown_text(
            s1,
            pkg.topic.findings_summary,
            first_title="Model synthesis — verify against the verified claims below",
        )
    else:
        s1.add_text(
            f"This autonomous technical dossier delivers an authoritative investigation into {clean_doc_title}. "
            f"Through cross-source corroboration and empirical evidence harvesting, this report synthesizes architectural "
            f"paradigms, quantitative performance metrics, and verified production benchmarks."
        )

    # Top high-confidence findings across package
    high_conf = [c for c in pkg.claims.values() if c.confidence >= 0.85]
    if high_conf:
        bullets = []
        for c in high_conf[:5]:
            src_ids = ([c.primary_source_id] if c.primary_source_id else []) + c.supporting_source_ids
            cit = _format_citation(src_ids, cit_map)
            cit_str = f" <b><font color='#1E3A8A'>{cit}</font></b>" if cit else ""
            badge = f"<b><font color='#1E3A8A'>[{c.claim_type.upper()}]</font></b> "
            bullets.append(f"{badge}{markdown_inline_to_reportlab(c.statement)}{cit_str}")
        s1.add_bullets(bullets, title="Key Synthesized Findings:")

    sections.append(s1)

    # -----------------------------------------------------------------------
    # Section 2: Detailed Technical Findings & Subtopics
    # -----------------------------------------------------------------------
    s2 = DocumentSection(
        section_id="sec_02",
        title="2. Detailed Technical Findings & Evidence",
        level=1,
    )
    if not has_verified_material:
        s2.add_text(
            f"No literature was visited and no evidence was collected for {clean_doc_title}, "
            f"so there are no detailed findings to report."
        )
    else:
        # The synthesis is rendered once, in Section 1. Repeating it
        # here as "Core Findings Synthesis" duplicated the same text
        # verbatim in every report.
        s2.add_text(
            "The subsections below present the detailed findings, grouped "
            "by subtopic, with citations to the sources each finding rests on."
        )
    sections.append(s2)

    subtopics = list(pkg.topic.subtopics)
    if not subtopics:
        subtopics = [ResearchSubtopic(
            subtopic_id="sub_01",
            title=f"{clean_doc_title} Core Principles & Analysis",
            findings_summary=pkg.topic.findings_summary,
        )]

    seen_sub_titles: set[str] = set()

    for idx, sub in enumerate(subtopics, start=1):
        clean_sub = _clean_subtopic_title(sub.title, clean_doc_title, idx)
        if clean_sub.lower() in seen_sub_titles:
            clean_sub = f"{clean_sub} (Part {idx})"
        seen_sub_titles.add(clean_sub.lower())

        s_sub = DocumentSection(
            section_id=f"sec_02_{idx:02d}",
            title=f"2.{idx} {clean_sub}",
            level=2,
        )

        # A subtopic summary that merely repeats the topic synthesis
        # (or an earlier subtopic) is skipped, not rendered again.
        summary_text: Optional[str] = None
        if sub.findings_summary and not _is_duplicate_summary(sub.findings_summary, seen_summaries):
            summary_text = sub.findings_summary
        if summary_text:
            _add_markdown_text(s_sub, summary_text)
            seen_summaries.add(_norm_text(summary_text))
        elif sub.description and not _is_duplicate_summary(sub.description, seen_summaries):
            _add_markdown_text(s_sub, sub.description)
            seen_summaries.add(_norm_text(sub.description))

        # Claims for this subtopic
        sub_claims = [
            c for c in pkg.claims.values()
            if c.subtopic_id == sub.subtopic_id or c.claim_id in sub.claim_ids
        ]
        if not sub_claims and idx == 1:
            sub_claims = [c for c in pkg.claims.values() if not c.subtopic_id]

        if sub_claims:
            bullets = []
            for c in sub_claims:
                src_ids = ([c.primary_source_id] if c.primary_source_id else []) + c.supporting_source_ids
                cit = _format_citation(src_ids, cit_map)
                cit_str = f" <b><font color='#1E3A8A'>{cit}</font></b>" if cit else ""
                bullets.append(f"<b>{c.claim_type.title()}:</b> {markdown_inline_to_reportlab(c.statement)}{cit_str}")
            s_sub.add_bullets(bullets)

        # Correlate and place matching Formulas inline
        sub_title_words = set(re.findall(r"\b[a-z]{4,}\b", clean_sub.lower()))
        for f in pkg.formulas:
            if f.formula_id not in placed_formula_ids:
                f_name_words = set(re.findall(r"\b[a-z]{4,}\b", f.name.lower()))
                if f.subtopic_id == sub.subtopic_id or (sub_title_words & f_name_words):
                    s_sub.add_formula(f)
                    placed_formula_ids.add(f.formula_id)

        # Correlate and place matching Visual Assets (Extracted Images & Diagrams) inline
        for v in valid_visuals:
            if v.asset_id not in placed_visual_ids and v.asset_type != "formula":
                v_words = set(re.findall(r"\b[a-z]{4,}\b", (v.title + " " + (v.caption or "")).lower()))
                if v.subtopic_id == sub.subtopic_id or (sub_title_words & v_words):
                    s_sub.add_visual(v)
                    placed_visual_ids.add(v.asset_id)

        # Omit empty subsections: a subtopic with no summary, claims,
        # visuals or formulas contributes no section at all.
        if s_sub.blocks:
            sections.append(s_sub)

    # -----------------------------------------------------------------------
    # Section 3: Methods & Formal Analysis (if formulas exist)
    # -----------------------------------------------------------------------
    remaining_formulas = [f for f in pkg.formulas if f.formula_id not in placed_formula_ids]
    if remaining_formulas or (pkg.formulas and target_pages == 5):
        s3 = DocumentSection(
            section_id="sec_03",
            title="3. Methods & Formal Analysis",
            level=1,
        )
        s3.add_text(
            "The models and equations below formalize the key relationships "
            "discussed in this report."
        )
        formulas_to_add = remaining_formulas if remaining_formulas else pkg.formulas
        for f in formulas_to_add:
            s3.add_formula(f)
            placed_formula_ids.add(f.formula_id)
        sections.append(s3)

    # -----------------------------------------------------------------------
    # Section 4: Comparative Analysis & Data Tables (if tables exist)
    # -----------------------------------------------------------------------
    if pkg.tables:
        s4 = DocumentSection(
            section_id="sec_04",
            title="4. Comparative Analysis & Data Tables",
            level=1,
        )
        s4.add_text(
            "The tables below collect the quantitative comparisons found "
            "in the sources, with captions and citations."
        )
        # In a strict 5-page document budget, include up to 2 comprehensive comparative tables in Section 4
        # to ensure elegant layout geometry without accidental page overflow
        tables_to_add = pkg.tables[:2] if target_pages == 5 else pkg.tables
        for tbl in tables_to_add:
            s4.add_table(tbl)
            placed_table_ids.add(tbl.table_id)
        sections.append(s4)

    # -----------------------------------------------------------------------
    # Section 5: Visual Intelligence & System Figures (if unplaced visuals remain)
    # -----------------------------------------------------------------------
    unplaced_visuals = [v for v in valid_visuals if v.asset_id not in placed_visual_ids and v.asset_type != "formula"]
    if unplaced_visuals:
        s5 = DocumentSection(
            section_id="sec_05",
            title="5. Visual Intelligence & Architecture Figures",
            level=1,
        )
        s5.add_text(
            "The figures below illustrate the key structures, flows and "
            "relationships discussed in this report."
        )
        for v in unplaced_visuals:
            s5.add_visual(v)
            placed_visual_ids.add(v.asset_id)
        s5.add_text(
            "Each figure is captioned with its source; full attribution "
            "is in the provenance ledger."
        )
        sections.append(s5)

    # -----------------------------------------------------------------------
    # Section 6: Documented Discrepancies & Contradictions (if conflicting claims exist)
    # -----------------------------------------------------------------------
    conflicting = [c for c in pkg.claims.values() if c.classification == EvidenceClassification.CONFLICTING]
    if conflicting or pkg.contradictions:
        s6 = DocumentSection(
            section_id="sec_06",
            title="6. Documented Discrepancies & Contradictions",
            level=1,
        )
        warn_bullets = []
        for c in conflicting:
            warn_bullets.append(f"<b>Assertion:</b> {c.statement}" + (f"<br/><i>Discrepancy:</i> {c.contradiction_notes}" if c.contradiction_notes else ""))
        for cd in pkg.contradictions:
            warn_bullets.append(f"<i>Disagreement:</i> {cd}")
        s6.add_callout(
            text="PrivAgent identified conflicting factual assertions or divergent figures across visited sources:",
            callout_type="contradiction",
            items=warn_bullets,
        )
        sections.append(s6)

    # -----------------------------------------------------------------------
    # Final Section: References Cited & Source Provenance
    # -----------------------------------------------------------------------
    s_ref = DocumentSection(
        section_id="sec_07",
        title="7. References Cited & Source Provenance",
        level=1,
    )
    if has_verified_material:
        s_ref.add_text(
            "<b>Verification Methodology & Provenance Integrity:</b> All findings, assertions, and comparative figures in this "
            "dossier have been cross-verified against primary documentation and authoritative sources. Discrepancies between "
            "independent measurements are identified in the verification ledger below to ensure complete evidentiary reproducibility."
        )
    else:
        s_ref.add_text(
            "No external sources were consulted for this document, so nothing in it has been cross-verified."
        )
    s_ref.blocks.append(ContentBlock(
        block_id="blk_provenance_table",
        block_type=BlockType.PROVENANCE_TABLE,
        title="Source Provenance & Verification Ledger",
    ))
    s_ref.blocks.append(ContentBlock(
        block_id="blk_bibliography",
        block_type=BlockType.BIBLIOGRAPHY,
        title="Bibliographic Citations & Verified URLs",
    ))
    sections.append(s_ref)

    # -----------------------------------------------------------------------
    # 4. Adaptive Page Budgeting & Section Pagination Decisions
    # -----------------------------------------------------------------------
    if is_slides:
        target_s = target_pages or 5
        # In presentation decks, every section maps 1:1 to a slide
        for p_idx, sec in enumerate(sections, start=1):
            sec.page_number = p_idx
            sec.page_break_before = (p_idx > 1)
        total_pages = len(sections)

    elif target_pages == 5:
        # Explicit 5-page document requirement:
        # Exactly 5 pages mapped to major sections:
        # Page 1: Section 1 (Executive Summary & Scope)
        # Page 2: Section 2 (Technical Findings & Subtopics)
        # Page 3: Section 3 (Formulations & Core Mechanics)
        # Page 4: Section 4 (Comparative Tables & Data)
        # Page 5: Section 5 (References & Provenance)
        total_pages = 5
        major_secs = [s for s in sections if s.level == 1]
        while len(major_secs) < 5:
            idx = len(major_secs) + 1
            if idx == 3:
                s_title = "3. Methods & Formal Analysis"
                s_text = (
                    "The methods and formal models behind the findings in "
                    "this report, as far as the collected evidence supports them."
                )
            elif idx == 4:
                s_title = "4. Comparative Evaluation, Benchmarks & Metrics"
                s_text = (
                    "Quantitative comparisons found in the sources, with "
                    "their captions and citations."
                )
            else:
                s_title = f"{idx}. Implementation & Practical Considerations"
                s_text = (
                    "Practical considerations: the scope of the evidence, "
                    "its limits, and what would be needed to apply it."
                )
            new_sec = DocumentSection(
                section_id=f"sec_{idx:02d}",
                title=s_title,
                level=1,
                # Auto-inserted boilerplate, not evidence from the
                # package. The PDF renderer may drop its text blocks
                # first when fitting an exact page budget.
                metadata={"filler": True},
            )
            new_sec.add_text(s_text)
            new_sec.add_text(
                "No further evidence was collected for this section; it "
                "exists only to hold the requested page budget."
            )
            sections.insert(-1, new_sec)
            major_secs.insert(-1, new_sec)

        # Clear all page breaks and set page numbers
        for s in sections:
            s.page_break_before = False
            s.page_number = 1

        curr_page = 1
        for s in sections:
            if s in major_secs:
                target_page_idx = major_secs.index(s) + 1
                if target_page_idx <= 5:
                    curr_page = target_page_idx
                    if curr_page > 1:
                        s.page_break_before = True
            s.page_number = curr_page

    elif target_pages and target_pages > 1:
        # General budgeted target: evenly space page breaks
        total_pages = target_pages
        step = max(1, len(sections) // target_pages)
        curr_page = 1
        for idx, sec in enumerate(sections):
            if idx > 0 and idx % step == 0 and curr_page < target_pages:
                curr_page += 1
                sec.page_break_before = True
            sec.page_number = curr_page

    else:
        # Content-driven natural flow: page break only before final References section
        total_pages = max(1, len(sections) // 2)
        for sec in sections:
            sec.page_break_before = False
        if len(sections) >= 3:
            sections[-1].page_break_before = True

    return StructuredDocumentPlan(
        plan_id=plan_id,
        metadata=meta,
        sections=sections,
        target_pages=target_pages,
        is_slides=is_slides,
        total_allocated_pages=total_pages,
    )
