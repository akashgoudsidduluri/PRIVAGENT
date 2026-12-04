"""Document Renderers Package: DOCX, PDF, PPTX, XLSX, CSV, Markdown, HTML, and TXT."""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

from ..models import ResearchKnowledgePackage
from .base import BaseRenderer
from .csv_renderer import CsvRenderer
from .docx_renderer import DocxRenderer
from .html_renderer import HtmlRenderer
from .markdown_renderer import MarkdownRenderer
from .pdf_renderer import PdfRenderer
from .pptx_renderer import PptxRenderer
from .txt_renderer import TxtRenderer
from .xlsx_renderer import XlsxRenderer

RENDERER_REGISTRY: dict[str, type[BaseRenderer]] = {
    "docx": DocxRenderer,
    "doc": DocxRenderer,
    "word": DocxRenderer,
    "pdf": PdfRenderer,
    "pptx": PptxRenderer,
    "ppt": PptxRenderer,
    "presentation": PptxRenderer,
    "slides": PptxRenderer,
    "xlsx": XlsxRenderer,
    "xls": XlsxRenderer,
    "excel": XlsxRenderer,
    "xcel": XlsxRenderer,
    "spreadsheet": XlsxRenderer,
    "csv": CsvRenderer,
    "markdown": MarkdownRenderer,
    "md": MarkdownRenderer,
    "html": HtmlRenderer,
    "txt": TxtRenderer,
    "text": TxtRenderer,
}


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so a rename survives a crash (same
    pattern as the PATCH rename in ``app.main``). A failed fsync must
    not turn a completed publish into an error — the rename already
    happened via os.replace."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_publish(tmp_path: Path, final_path: Path) -> None:
    """Publish a fully written temp file: fsync its bytes, then
    ``os.replace`` onto the final path (atomic on one filesystem),
    then fsync the directory so the rename itself is durable."""
    with tmp_path.open("rb") as fh:
        os.fsync(fh.fileno())
    os.replace(tmp_path, final_path)
    _fsync_dir(final_path.parent)


def render_artifact(
    pkg: ResearchKnowledgePackage,
    deliverable_format: str,
    output_path: str,
    **kwargs: Any,
) -> str:
    """Unified dispatcher: Render a canonical ResearchKnowledgePackage into requested format.

    Phase 3 (3.2): the package is scrubbed FIRST — a scrubbed copy
    (see :mod:`app.research.artifact_privacy`) is what the renderer
    sees, so emails, phones, card numbers and credential-shaped
    values never reach a rendered file, while the caller's package
    is left untouched. After rendering, the file's bytes are scanned
    for credential-shaped patterns; a hit deletes the file and
    raises :class:`ArtifactBlockedError`, so no artifact row may
    claim success for it.

    Phase 3 (3.5 O3): the publish is atomic. The renderer writes to
    a temp file in the same directory; the byte-scan runs on the
    temp file, and only a clean file is published via temp-file +
    ``os.replace`` + fsync — a crash or a blocked scan can never
    leave a half-written or flagged file at the final path, and no
    reader ever observes a partial artifact there.
    """
    from ..artifact_privacy import check_rendered_artifact, scrub_package

    safe_pkg = scrub_package(pkg)
    clean_fmt = (deliverable_format or "docx").lower().strip(" .")
    # 3.5 O2: no silent DOCX fallback — an unknown format is a caller
    # bug / bad request, and rendering it as a DOCX lied about the
    # deliverable. Callers that take a user-supplied format map this
    # ValueError to HTTP 400 (see POST /api/artifacts/{id}/re-export).
    renderer_cls = RENDERER_REGISTRY.get(clean_fmt)
    if renderer_cls is None:
        raise ValueError(f"unsupported deliverable format: {deliverable_format!r}")
    final_path = Path(output_path).resolve()
    final_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = final_path.with_name(
        f".{final_path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    )
    try:
        renderer = renderer_cls()
        renderer.render(safe_pkg, str(tmp_path), **kwargs)
        check_rendered_artifact(str(tmp_path))
        _atomic_publish(tmp_path, final_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return str(final_path)


__all__ = [
    "BaseRenderer",
    "CsvRenderer",
    "DocxRenderer",
    "HtmlRenderer",
    "MarkdownRenderer",
    "PdfRenderer",
    "PptxRenderer",
    "RENDERER_REGISTRY",
    "TxtRenderer",
    "XlsxRenderer",
    "render_artifact",
]

