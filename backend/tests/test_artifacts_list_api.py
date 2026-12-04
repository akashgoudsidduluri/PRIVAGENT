"""3.1: Global artifacts list endpoint (GET /api/artifacts).

Paging (limit/offset/total + cap), every filter (format,
conversation_id, job_id, status, q), sort orders, empty results, and
the Phase 1 no-dead-links rule: rows whose file does not exist on
disk — or lives outside the artifacts dir — are never returned or
counted.
"""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app import db
from app.main import ARTIFACTS_DIR, app

client = TestClient(app)

_CREATED: list[tuple[str, Path]] = []


def _make(
    art_id: str,
    *,
    chat: str,
    task: str = "task_31_list",
    fmt: str = "pdf",
    title: str,
    filename: str,
    size: int = 10,
    summary: str = "",
    job_id: str | None = None,
    status: str | None = None,
    runs: int | None = None,
    version: int | None = None,
    created_at: float = 1_700_000_000.0,
    with_file: bool = True,
    filepath: str | None = None,
) -> Path:
    task_dir = ARTIFACTS_DIR / task
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / filename
    if with_file:
        path.write_bytes(b"x" * size)
    meta: dict = {}
    if job_id is not None:
        meta["job_id"] = job_id
    if status is not None:
        meta["status"] = status
    if runs is not None:
        meta["runs"] = runs
    if version is not None:
        meta["version"] = version
    db.save_artifact({
        "artifact_id": art_id,
        "task_id": task,
        "conversation_id": chat,
        "filename": filename,
        "filepath": filepath if filepath is not None else str(path),
        "file_format": fmt,
        "mime_type": "application/octet-stream",
        "file_size_bytes": size,
        "title": title,
        "summary": summary,
        "metadata": meta,
        "created_at": created_at,
    })
    _CREATED.append((art_id, path))
    return path


def _cleanup() -> None:
    for art_id, path in _CREATED:
        path.unlink(missing_ok=True)
        db.delete_artifact(art_id)
    _CREATED.clear()


def test_list_paging_total_and_limit_cap():
    chat = "chat_31_page"
    try:
        for i in range(5):
            _make(f"art_31_page_{i}", chat=chat, title=f"Page Doc {i}",
                  filename=f"page-doc-{i}.pdf", created_at=1_700_000_000.0 + i)
        res = client.get("/api/artifacts", params={"conversation_id": chat, "limit": 2})
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 5
        assert body["limit"] == 2 and body["offset"] == 0
        assert len(body["items"]) == 2
        page1 = {a["artifact_id"] for a in body["items"]}
        res2 = client.get("/api/artifacts", params={"conversation_id": chat, "limit": 2, "offset": 2})
        assert res2.json()["offset"] == 2
        page2 = {a["artifact_id"] for a in res2.json()["items"]}
        assert len(page2) == 2 and not (page1 & page2)
        res3 = client.get("/api/artifacts", params={"conversation_id": chat, "limit": 2, "offset": 4})
        assert len(res3.json()["items"]) == 1
        # Limit is capped at 100, not honoured verbatim.
        res_cap = client.get("/api/artifacts", params={"conversation_id": chat, "limit": 500})
        assert res_cap.json()["limit"] == 100
        assert res_cap.json()["total"] == 5
    finally:
        _cleanup()


def test_list_filters_format_conversation_job_status():
    chat_a = "chat_31_filt_a"
    chat_b = "chat_31_filt_b"
    try:
        _make("art_31_f_pdf_a", chat=chat_a, fmt="pdf", title="Filt PDF A",
              filename="filt-a.pdf")
        _make("art_31_f_docx_a", chat=chat_a, fmt="docx", title="Filt DOCX A",
              filename="filt-a.docx")
        _make("art_31_f_pdf_b", chat=chat_b, fmt="pdf", title="Filt PDF B",
              filename="filt-b.pdf", job_id="job_31_filt")
        _make("art_31_f_draft", chat=chat_a, fmt="pdf", title="Filt Draft",
              filename="filt-draft.pdf", status="draft")
        base = {"conversation_id": chat_a}
        assert {a["artifact_id"] for a in client.get(
            "/api/artifacts", params={**base, "format": "pdf"}).json()["items"]} == {
            "art_31_f_pdf_a", "art_31_f_draft"}
        assert {a["artifact_id"] for a in client.get(
            "/api/artifacts", params={**base, "format": "docx"}).json()["items"]} == {
            "art_31_f_docx_a"}
        assert {a["artifact_id"] for a in client.get(
            "/api/artifacts", params={"job_id": "job_31_filt"}).json()["items"]} == {
            "art_31_f_pdf_b"}
        assert client.get("/api/artifacts",
                          params={"job_id": "job_31_nope"}).json()["total"] == 0
        assert {a["artifact_id"] for a in client.get(
            "/api/artifacts", params={**base, "status": "draft"}).json()["items"]} == {
            "art_31_f_draft"}
        # No explicit status in metadata means "completed".
        assert "art_31_f_draft" not in {
            a["artifact_id"] for a in client.get(
                "/api/artifacts", params={**base, "status": "completed"}).json()["items"]}
        assert {a["artifact_id"] for a in client.get(
            "/api/artifacts", params={"conversation_id": chat_b}).json()["items"]} == {
            "art_31_f_pdf_b"}
    finally:
        _cleanup()


def test_list_q_search_matches_title_filename_summary():
    chat = "chat_31_q"
    try:
        _make("art_31_q_title", chat=chat, title="ZebraQuill31 Market Report",
              filename="plain.pdf", summary="ordinary")
        _make("art_31_q_file", chat=chat, title="Ordinary Title",
              filename="zebraquill31-notes.pdf", summary="ordinary")
        _make("art_31_q_summary", chat=chat, title="Ordinary Title",
              filename="plain-two.pdf", summary="mentions ZebraQuill31 inside")
        _make("art_31_q_none", chat=chat, title="Unrelated",
              filename="plain-three.pdf", summary="nothing relevant")
        body = client.get("/api/artifacts", params={"q": "zebraquill31"}).json()
        assert {a["artifact_id"] for a in body["items"]} == {
            "art_31_q_title", "art_31_q_file", "art_31_q_summary"}
        assert body["total"] == 3
        # LIKE wildcards in the query are literal, not wildcards.
        assert client.get("/api/artifacts", params={"q": "Zebra%"}).json()["total"] == 0
        assert client.get("/api/artifacts", params={"q": "no-such-token-31"}).json() == {
            "items": [], "total": 0, "limit": 20, "offset": 0}
    finally:
        _cleanup()


def test_list_excludes_missing_and_outside_files():
    chat = "chat_31_dead"
    outside = Path("/tmp/art_31_outside.txt")
    try:
        live = _make("art_31_dead_live", chat=chat, title="Live One",
                     filename="dead-live.pdf")
        gone_path = _make("art_31_dead_gone", chat=chat, title="Gone One",
                          filename="dead-gone.pdf")
        gone_path.unlink()
        _make("art_31_dead_never", chat=chat, title="Never Existed",
              filename="dead-never.pdf", with_file=False)
        outside.write_bytes(b"outside")
        _make("art_31_dead_out", chat=chat, title="Outside Dir",
              filename="dead-out.txt", fmt="txt", filepath=str(outside))
        body = client.get("/api/artifacts", params={"conversation_id": chat}).json()
        assert body["total"] == 1
        assert [a["artifact_id"] for a in body["items"]] == ["art_31_dead_live"]
        assert live.exists()
    finally:
        outside.unlink(missing_ok=True)
        _cleanup()


def test_list_sort_orders():
    chat = "chat_31_sort"
    try:
        _make("art_31_s_alpha", chat=chat, title="Alpha", filename="s-alpha.pdf",
              size=10, created_at=1_700_000_100.0)
        _make("art_31_s_beta", chat=chat, title="Beta", filename="s-beta.pdf",
              size=50, created_at=1_700_000_200.0)
        _make("art_31_s_gamma", chat=chat, title="Gamma", filename="s-gamma.pdf",
              size=30, created_at=1_700_000_300.0)
        params = {"conversation_id": chat}
        newest = [a["artifact_id"] for a in client.get(
            "/api/artifacts", params={**params, "sort": "newest"}).json()["items"]]
        assert newest == ["art_31_s_gamma", "art_31_s_beta", "art_31_s_alpha"]
        oldest = [a["artifact_id"] for a in client.get(
            "/api/artifacts", params={**params, "sort": "oldest"}).json()["items"]]
        assert oldest == list(reversed(newest))
        by_name = [a["artifact_id"] for a in client.get(
            "/api/artifacts", params={**params, "sort": "name"}).json()["items"]]
        assert by_name == ["art_31_s_alpha", "art_31_s_beta", "art_31_s_gamma"]
        by_size = [a["artifact_id"] for a in client.get(
            "/api/artifacts", params={**params, "sort": "size"}).json()["items"]]
        assert by_size == ["art_31_s_beta", "art_31_s_gamma", "art_31_s_alpha"]
    finally:
        _cleanup()


def test_list_invalid_sort_is_422_and_empty_result_shape():
    assert client.get("/api/artifacts", params={"sort": "bogus"}).status_code == 422
    body = client.get("/api/artifacts",
                      params={"conversation_id": "chat_31_nobody_here"}).json()
    assert body == {"items": [], "total": 0, "limit": 20, "offset": 0}


def test_list_derived_status_and_version():
    chat = "chat_31_derive"
    try:
        _make("art_31_d_cum", chat=chat, title="Cumulative", filename="d-cum.md",
              fmt="markdown", runs=7)
        _make("art_31_d_ver", chat=chat, title="Versioned", filename="d-ver.pdf",
              version=3)
        _make("art_31_d_plain", chat=chat, title="Plain", filename="d-plain.pdf")
        items = {a["artifact_id"]: a for a in client.get(
            "/api/artifacts", params={"conversation_id": chat}).json()["items"]}
        assert items["art_31_d_cum"]["status"] == "completed"
        assert items["art_31_d_cum"]["version"] == 7
        assert items["art_31_d_ver"]["version"] == 3
        assert items["art_31_d_plain"]["status"] == "completed"
        assert items["art_31_d_plain"]["version"] == 1
    finally:
        _cleanup()
