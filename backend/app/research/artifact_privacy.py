"""Render-time privacy for research artifacts (Phase 3, item 3.2).

Two gates, both reusing patterns already established in
:mod:`app.privacy` — no new redaction patterns are invented here:

* :func:`scrub_package` — a render-time copy of a
  :class:`~app.research.models.ResearchKnowledgePackage` with
  ``scrub_persistent`` applied over claims, evidence, tables,
  findings and summary. The stored/source package is never mutated;
  only the copy handed to a renderer is scrubbed.
* :func:`check_rendered_artifact` — a publish-time byte scan of the
  rendered file for credential-shaped patterns (the exact set
  ``classify_sensitivity`` treats as CREDENTIAL). A hit deletes the
  file and raises, so no artifact row may ever claim success for it.
"""
from __future__ import annotations

import os
import zipfile
from typing import Any

from ..privacy import PATTERNS, REDACTED, scrub_persistent
from .models import ResearchKnowledgePackage

__all__ = [
    "ArtifactBlockedError",
    "CREDENTIAL_SCAN_PATTERNS",
    "check_rendered_artifact",
    "scan_rendered_artifact",
    "scrub_package",
]


class ArtifactBlockedError(ValueError):
    """Raised when a rendered artifact must not be published."""

    pass


# Publish-time byte scan: ONLY the credential shapes the existing
# credential detection already knows — the exact set
# ``classify_sensitivity`` treats as CREDENTIAL. Patterns are taken
# from ``privacy.PATTERNS`` by name, never redefined here.
_CREDENTIAL_PATTERN_NAMES = (
    "api_key",
    "jwt",
    "aws_key",
    "slack_token",
    "private_key",
    "sensitive_kv",
)
CREDENTIAL_SCAN_PATTERNS = tuple(
    (name, PATTERNS[name]) for name in _CREDENTIAL_PATTERN_NAMES
)


def _redact_numeric_card_cells(data: dict[str, Any]) -> None:
    """Redact card-shaped numbers stored as numeric table cells.

    ``scrub_persistent`` passes ints/floats through unchanged, so a
    15-16 digit card number stored as a number (not a string) would
    survive the string scrub. Reuses the existing
    ``card_continuous`` pattern only; mutates the dumped dict in
    place (it is already a throwaway copy of the package).
    """
    card_pattern = PATTERNS["card_continuous"]
    for table in data.get("tables") or []:
        if not isinstance(table, dict):
            continue
        for row in table.get("rows") or []:
            if not isinstance(row, list):
                continue
            for idx, cell in enumerate(row):
                if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    if card_pattern.search(str(cell)):
                        row[idx] = REDACTED


def scrub_package(pkg: ResearchKnowledgePackage) -> ResearchKnowledgePackage:
    """Return a scrubbed COPY of ``pkg``; the input is never mutated.

    The package is dumped to JSON-safe data, scrubbed with
    ``scrub_persistent`` (the same redactor used for chat
    persistence: emails, phones, card numbers, API keys, JWTs,
    labelled secrets, bare OTPs, sensitive URL values), and rebuilt.
    Scrubbing happens at render time — the stored/source package
    keeps its original content.
    """
    data = pkg.model_dump(mode="json")
    _redact_numeric_card_cells(data)
    scrubbed_data = scrub_persistent(data)
    return ResearchKnowledgePackage.model_validate(scrubbed_data)


def scan_rendered_artifact(path: str) -> tuple[bool, str]:
    """Scan a rendered file's bytes for credential-shaped patterns.

    Plain-text formats are scanned as decoded bytes. ZIP containers
    (DOCX/XLSX/PPTX) are also scanned entry by entry — a credential
    in an XLSX shared-strings entry is invisible in the raw bytes.
    Returns ``(True, "clean")`` or ``(False, detail)``. Never raises:
    a missing, unreadable or corrupt file fails the scan.
    """
    try:
        with open(path, "rb") as handle:
            raw_bytes = handle.read()
    except OSError as exc:
        return False, f"unreadable: {exc}"
    text = raw_bytes.decode("utf-8", errors="replace")
    for name, pattern in CREDENTIAL_SCAN_PATTERNS:
        if pattern.search(text):
            return False, f"{name} credential pattern found in file bytes"
    if zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path, "r") as archive:
                for member in archive.namelist():
                    with archive.open(member) as entry:
                        member_text = entry.read().decode("utf-8", errors="replace")
                    for name, pattern in CREDENTIAL_SCAN_PATTERNS:
                        if pattern.search(member_text):
                            return False, (
                                f"{name} credential pattern found in {member}"
                            )
        except (OSError, zipfile.BadZipFile, ValueError) as exc:
            return False, f"unreadable zip container: {exc}"
    return True, "clean"


def check_rendered_artifact(path: str) -> None:
    """Publish-time gate: refuse (and delete) a tainted artifact.

    Scans the rendered file; on any credential-shaped hit the file
    is removed and :class:`ArtifactBlockedError` is raised, so the
    caller must not register an artifact row or report success.
    """
    clean, detail = scan_rendered_artifact(path)
    if not clean:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
        raise ArtifactBlockedError(
            f"artifact blocked: rendered file contains a credential "
            f"pattern ({detail}); no artifact published"
        )
