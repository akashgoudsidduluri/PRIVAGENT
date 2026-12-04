"""Phase 3, item 3.5 O4 — safe preview.

The preview endpoint serves inline ONLY for a MIME allow-list
(pdf, plain text, csv, markdown, raster images). ``text/html`` — and
everything not listed, including the office formats — is served as an
attachment, so a rendered artifact can never execute script in this
origin. Every preview response carries ``Content-Security-Policy:
sandbox`` and ``X-Content-Type-Options: nosniff``. The
Content-Disposition filename is validated with the 3.3 PATCH rename
refusal rules plus no CR/LF/quote: a traversal/CRLF filename is
refused (422) and never reaches a response header.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import ARTIFACTS_DIR, app

client = TestClient(app)

_CREATED: list[tuple[str, Path]] = []


def _seed(filename: str, mime: str, content: bytes = b"o4-test-bytes") -> dict:
    task_dir = ARTIFACTS_DIR / "task_p3_35_o4"
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / filename
    path.write_bytes(content)
    row = db.save_artifact({
        "task_id": "task_p3_35_o4",
        "conversation_id": "chat_35_o4",
        "filename": filename,
        "filepath": str(path),
        "file_format": Path(filename).suffix.lstrip(".") or "bin",
        "mime_type": mime,
        "file_size_bytes": path.stat().st_size,
        "title": f"O4 {filename}",
        "summary": "o4 test",
        "metadata": {},
        "version": 1,
    })
    _CREATED.append((row["artifact_id"], path))
    return row


@pytest.fixture(autouse=True)
def _isolate():
    yield
    for art_id, path in _CREATED:
        path.unlink(missing_ok=True)
        db.delete_artifact(art_id)
    _CREATED.clear()


@pytest.mark.parametrize("filename,mime", [
    ("report_v1.pdf", "application/pdf"),
    ("notes_v1.txt", "text/plain; charset=utf-8"),
    ("data_v1.csv", "text/csv; charset=utf-8"),
    ("shot_v1.png", "image/png"),
])
def test_allow_listed_types_preview_inline(filename: str, mime: str):
    row = _seed(filename, mime)
    res = client.get(f"/api/artifacts/{row['artifact_id']}/preview")
    assert res.status_code == 200, res.text
    assert res.headers["content-disposition"].startswith("inline;")
    assert res.headers["content-security-policy"] == "sandbox"
    assert res.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("filename,mime", [
    ("page_v1.html", "text/html; charset=utf-8"),
    ("deck_v1.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    ("doc_v1.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ("sheet_v1.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ("vector_v1.svg", "image/svg+xml"),
])
def test_non_allow_listed_types_preview_as_attachment(filename: str, mime: str):
    row = _seed(filename, mime)
    res = client.get(f"/api/artifacts/{row['artifact_id']}/preview")
    assert res.status_code == 200, res.text
    assert res.headers["content-disposition"].startswith("attachment;")
    assert res.headers["content-security-policy"] == "sandbox"
    assert res.headers["x-content-type-options"] == "nosniff"


def test_html_preview_is_never_inline():
    row = _seed("page_v1.html", "text/html; charset=utf-8")
    res = client.get(f"/api/artifacts/{row['artifact_id']}/preview")
    assert "inline" not in res.headers["content-disposition"]


def test_crlf_filename_is_refused_and_never_reaches_headers():
    evil = 'evil"\r\nX-Injected: yes.txt'
    row = _seed(evil, "text/plain; charset=utf-8")
    res = client.get(f"/api/artifacts/{row['artifact_id']}/preview")
    assert res.status_code == 422
    assert "x-injected" not in res.headers
    for value in res.headers.values():
        assert "\r" not in value and "\n" not in value
    res = client.get(f"/api/artifacts/{row['artifact_id']}/download")
    assert res.status_code == 422


def test_traversal_filename_is_refused():
    row = _seed("../escape_v1.txt", "text/plain; charset=utf-8")
    res = client.get(f"/api/artifacts/{row['artifact_id']}/preview")
    assert res.status_code == 422
