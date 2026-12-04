"""Plain-text (.txt) research deliverable renderer.

Emits the canonical ResearchKnowledgePackage as wrapped plain text:
no markdown, no HTML, no ANSI. The Sources section is always present
(and lists each source domain verbatim) so the generic read-back gate
in :func:`app.loop_research.verify_rendered_artifact` — >=200 chars
and >=1 source domain — can pass on a real .txt file.
"""
from __future__ import annotations

import datetime
import textwrap
from typing import Any

from ..models import ResearchKnowledgePackage
from .base import BaseRenderer


class TxtRenderer(BaseRenderer):
    """Generates plain-text research reports (.txt)."""

    def render(self, pkg: ResearchKnowledgePackage, output_path: str, **kwargs: Any) -> str:
        out_file = self.prepare_output_path(output_path)
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        cit_map = self.build_citation_map(pkg)
        ordered_sources = self.get_ordered_sources(pkg, cit_map)
        lines: list[str] = []

        # Header block
        title = pkg.topic.title or "Research Report"
        lines.append(title)
        lines.append("=" * len(title))
        lines.append(textwrap.fill(f"Objective: {pkg.topic.objective or 'N/A'}", 100))
        lines.append(f"Generated: {now_str}")
        lines.append(
            f"Sources: {len(pkg.sources)} | Claims: {len(pkg.claims)} | Tables: {len(pkg.tables)}"
        )
        lines.append("")

        # Executive summary
        if pkg.topic.findings_summary or pkg.topic.scope:
            lines.append("EXECUTIVE SUMMARY")
            lines.append("-" * 17)
            if pkg.topic.findings_summary:
                lines.append(textwrap.fill(pkg.topic.findings_summary, 100))
            if pkg.topic.scope:
                lines.append("")
                lines.append(textwrap.fill(f"Scope: {pkg.topic.scope}", 100))
            lines.append("")

        # Key findings (up to 8 claims)
        if pkg.claims:
            lines.append("KEY FINDINGS")
            lines.append("-" * 12)
            for claim in list(pkg.claims.values())[:8]:
                source_ids = [s for s in ([claim.primary_source_id] + list(claim.supporting_source_ids)) if s]
                cits = self.format_citation_brackets(source_ids, cit_map)
                line = f"- [{claim.claim_type}] {claim.statement} {cits}".strip()
                lines.append(textwrap.fill(line, 100, subsequent_indent="  "))
            lines.append("")

        # Data tables
        if pkg.tables:
            lines.append("DATA TABLES")
            lines.append("-" * 11)
            for table in pkg.tables:
                lines.append(f"Table: {table.title or 'Untitled'}")
                if table.headers:
                    header_row = " | ".join(str(h) for h in table.headers)
                    lines.append(header_row)
                    lines.append("-" * len(header_row))
                    for row in table.rows:
                        lines.append(" | ".join(str(v) for v in row))
                if table.caption:
                    lines.append(textwrap.fill(f"Caption: {table.caption}", 100))
                lines.append("")

        # Formulas
        if pkg.formulas:
            lines.append("FORMULAS")
            lines.append("-" * 8)
            for f in pkg.formulas:
                lines.append(f"{f.name}: {f.latex}")
                if f.explanation:
                    lines.append(textwrap.fill(f"Explanation: {f.explanation}", 100))
                lines.append("")

        # Sources — always present: the read-back gate needs a domain.
        lines.append("SOURCES")
        lines.append("-" * 7)
        for num, src in ordered_sources:
            lines.append(f"[{num}] {src.domain} — {src.title or src.domain}")
            lines.append(f"    URL: {src.url}")
        if not ordered_sources:
            lines.append("No sources cited.")
        lines.append("")
        # 3.5 O5: honest evidence-tier footer (no blanket verified claim).
        # 3.6: the footer used to run to ~157 chars on one line. Split
        # it at the separator instead of textwrap.fill: wrapping the
        # whole line can split "N source(s) cited" across two lines,
        # which breaks the evidence-tier phrase (and its readers).
        # Both lines stay well under the 100-column wrap used above.
        lines.append(
            f"PrivAgent Autonomous Research Engine — generated {now_str} |"
        )
        lines.append(self.evidence_tier_line(pkg))

        out_file.write_text("\n".join(lines), encoding="utf-8")
        return str(out_file)
