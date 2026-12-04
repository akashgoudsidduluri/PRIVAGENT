"""3.4: Monitoring-history + scheduled-run exports (E7 / A-06).

- History XLSX has one row per monitoring event with the right
  columns + values read back from the file; the CSV has the same rows.
- A run report (Markdown) carries the run metadata, baseline vs
  current and the condition verdict; its CSV matches.
- A re-export creates v(n+1) and supersedes v(n) (file kept);
  provenance (generated_from) and job_id/run_id are recorded.
- Histories over the row cap need a from/to window (422 without one).
- Exported content carries no raw PII (email/phone seeded in an
  event are redacted in the file).
- The chat phrasings route to the new builders (new operation
  types + new objectives), and the named-topic research exports
  still route to EXPORT_EXISTING_PACKAGE.
"""
from __future__ import annotations

import csv
import json
import time
import uuid
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app import db
from app.hub import hub as hub_singleton
from app.intent_router import ResearchOperationType, classify_intent
from app.main import ARTIFACTS_DIR, app
from app.monitoring_export import (
    HISTORY_COLUMNS,
    MAX_EXPORT_ROWS,
    export_monitoring_history,
    export_scheduled_run,
)
from app.scheduler import _record_run_completion_sync, create_job

client = TestClient(app)

_CREATED: list[tuple[str, Path]] = []


def _track(row: dict) -> dict:
    _CREATED.append((row["artifact_id"], Path(row["filepath"])))
    return row


def _cleanup() -> None:
    for art_id, path in _CREATED:
        path.unlink(missing_ok=True)
        db.delete_artifact(art_id)
    _CREATED.clear()


def _mission(path: str, mission_id: str, title: str = "Onida AC watch") -> None:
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
            (mission_id, "chat_34", title,
             "https://www.flipkart.com/onida-ac/p/abc", now),
        )
        conn.commit()


def _event(
    path: str,
    mission_id: str,
    event_id: str,
    detected_at: float,
    *,
    diff: dict,
    notified: bool = False,
    title: str = "price changed",
    summary: str = "",
) -> None:
    with db.get_connection(path) as conn:
        conn.execute(
            """INSERT INTO monitoring_events
               (id, mission_id, detected_at, title, summary, diff_data,
                notification_sent, acknowledged, state_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, 0, '')""",
            (event_id, mission_id, detected_at, title, summary,
             json.dumps(diff), 1 if notified else 0),
        )
        conn.commit()


def _job(path: str):
    db.init_db(path)
    chat = db.create_chat("Phase 3.4 chat", db_path=path)["id"]
    return create_job(
        "Check the price of Onida 1.5 Ton AC on Flipkart "
        "https://www.flipkart.com/onida-ac/p/abc every 30 minutes",
        "every 30m", conversation_id=chat, db_path=path)


def _run(job_id: str, chat: str, path: str, *, price: float, task_suffix: str):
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


def test_history_xlsx_one_row_per_event_with_correct_columns_and_values(
    tmp_path, monkeypatch
):
    path = str(tmp_path / "p34.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    mission_id = str(uuid.uuid4())
    _mission(path, mission_id)
    base = 1_700_000_000.0
    _event(path, mission_id, "ev34_a", base, diff={
        "old_price": 35990, "new_price": 34990, "product": "Onida AC",
    })
    _event(path, mission_id, "ev34_b", base + 60, diff={
        "before": "In stock", "after": "Only 2 left",
        "kind": "text_change",
    }, notified=True)
    _event(path, mission_id, "ev34_c", base + 120, diff={
        "old_price": 34990, "new_price": 32990,
    })
    try:
        row = _track(export_monitoring_history(
            mission_id, "xlsx", db_path=path))
        assert row["version"] == 1
        assert row["filename"] == f"monitoring_history_{mission_id}_v1.xlsx"
        assert row["status"] == "completed"
        assert row["metadata"]["generated_from"] == {
            "kind": "monitoring_history", "mission_id": mission_id}
        assert row["metadata"]["event_count"] == 3
        assert row["job_id"] is None and row["run_id"] is None

        wb = openpyxl.load_workbook(row["filepath"], read_only=True)
        ws = wb["History"]
        values = list(ws.iter_rows(values_only=True))
        assert values[0] == tuple(HISTORY_COLUMNS)
        assert len(values) == 4, "header + one row per event"
        by_ts = {r[0]: r for r in values[1:]}
        first = by_ts["2023-11-14T22:13:20+00:00"]
        assert first[1] == mission_id
        assert first[2] == "monitor"
        assert first[3] == "Onida AC"
        assert first[4] == "35990" and first[5] == "34990"
        assert first[6] == "recorded"
        second = by_ts["2023-11-14T22:14:20+00:00"]
        assert second[2] == "text_change"
        assert second[4] == "In stock" and second[5] == "Only 2 left"
        assert second[6] == "notified"
        third = by_ts["2023-11-14T22:15:20+00:00"]
        assert third[4] == "34990" and third[5] == "32990"
    finally:
        _cleanup()


def test_history_csv_has_the_same_rows_as_xlsx(tmp_path, monkeypatch):
    path = str(tmp_path / "p34csv.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    mission_id = str(uuid.uuid4())
    _mission(path, mission_id)
    base = 1_700_000_000.0
    _event(path, mission_id, "ev34_a", base, diff={
        "old_price": 35990, "new_price": 34990, "product": "Onida AC"})
    _event(path, mission_id, "ev34_b", base + 60, diff={
        "before": "In stock", "after": "Only 2 left"})
    try:
        xlsx = _track(export_monitoring_history(
            mission_id, "xlsx", db_path=path))
        csv_row = _track(export_monitoring_history(
            mission_id, "csv", db_path=path))
        with open(csv_row["filepath"], newline="", encoding="utf-8") as handle:
            csv_rows = list(csv.DictReader(handle))
        wb = openpyxl.load_workbook(xlsx["filepath"], read_only=True)
        xlsx_rows = [
            dict(zip(HISTORY_COLUMNS, r))
            for r in wb["History"].iter_rows(min_row=2, values_only=True)
        ]
        assert csv_rows == xlsx_rows, "CSV rows must equal the XLSX rows"
        assert csv_rows[0]["previous"] == "35990"
        assert csv_rows[0]["current"] == "34990"
        assert csv_rows[1]["previous"] == "In stock"
    finally:
        _cleanup()


def test_run_report_md_and_csv(tmp_path, monkeypatch):
    path = str(tmp_path / "p34run.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = _job(path)
    chat = job["conversation_id"]
    _run(job["id"], chat, path, price=35990, task_suffix="a")
    current = _run(job["id"], chat, path, price=32990, task_suffix="b")
    try:
        md = _track(export_scheduled_run(
            job["id"], current["id"], "md", db_path=path))
        assert md["version"] == 1
        assert md["filename"].startswith("run_report_")
        assert md["filename"].endswith("_v1.md")
        assert md["job_id"] == job["id"]
        assert md["run_id"] == current["id"]
        assert md["metadata"]["generated_from"] == {
            "kind": "scheduled_run", "job_id": job["id"],
            "run_id": current["id"]}

        text = Path(md["filepath"]).read_text(encoding="utf-8")
        assert "# Scheduled run report" in text
        assert job["id"] in text
        assert current["id"] in text
        assert "35990" in text, "baseline price must appear"
        assert "32990" in text, "current price must appear"
        assert "Condition verdict: condition met" in text
        assert "Onida AC" in text

        csv_row = _track(export_scheduled_run(
            job["id"], current["id"], "csv", db_path=path))
        with open(csv_row["filepath"], newline="", encoding="utf-8") as handle:
            fields = {r["field"]: r["value"] for r in csv.DictReader(handle)}
        assert fields["run_id"] == current["id"]
        assert fields["job_id"] == job["id"]
        assert fields["price"] == "32990"
        # The finalizer records the prior run's price as previous_price.
        assert fields["previous_price"] == "35990"
        assert fields["baseline_price"] == "35990"
        assert fields["verdict"] == "condition met"
        assert "32,990" in fields["observation"]
    finally:
        _cleanup()


def test_reexport_creates_v2_and_supersedes_v1_file_kept(tmp_path, monkeypatch):
    path = str(tmp_path / "p34ver.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    mission_id = str(uuid.uuid4())
    _mission(path, mission_id)
    _event(path, mission_id, "ev34_a", 1_700_000_000.0, diff={
        "old_price": 35990, "new_price": 34990})
    job = _job(path)
    current = _run(job["id"], job["conversation_id"], path,
                   price=35990, task_suffix="a")
    try:
        v1 = _track(export_monitoring_history(
            mission_id, "xlsx", db_path=path))
        v2 = _track(export_monitoring_history(
            mission_id, "xlsx", db_path=path))
        assert v2["version"] == 2
        assert v2["parent_artifact_id"] == v1["artifact_id"]
        assert v2["filename"].endswith("_v2.xlsx")
        assert db.get_artifact(v1["artifact_id"])["status"] == "superseded"
        assert Path(v1["filepath"]).exists(), "superseded file is kept"
        assert db.get_artifact(v2["artifact_id"])["status"] == "completed"

        r1 = _track(export_scheduled_run(
            job["id"], current["id"], "md", db_path=path))
        r2 = _track(export_scheduled_run(
            job["id"], current["id"], "md", db_path=path))
        assert r2["version"] == 2
        assert r2["parent_artifact_id"] == r1["artifact_id"]
        assert db.get_artifact(r1["artifact_id"])["status"] == "superseded"
    finally:
        _cleanup()


def test_row_cap_requires_from_to(tmp_path, monkeypatch):
    assert MAX_EXPORT_ROWS == 5000
    path = str(tmp_path / "p34cap.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    mission_id = str(uuid.uuid4())
    _mission(path, mission_id)
    base = 1_700_000_000.0
    for i in range(6):
        _event(path, mission_id, f"ev34_cap{i}", base + i * 60, diff={
            "old_price": 100 + i, "new_price": 99 + i})
    from app import monitoring_export

    monkeypatch.setattr(monitoring_export, "MAX_EXPORT_ROWS", 5)
    # Six events, no window: refused.
    res = client.get(f"/api/monitoring/{mission_id}/history/export",
                     params={"format": "xlsx"})
    assert res.status_code == 422
    assert "from/to" in res.json()["detail"]
    # The same history with a window covering two events: works.
    res = client.get(
        f"/api/monitoring/{mission_id}/history/export",
        params={"format": "csv", "from": base, "to": base + 60},
    )
    assert res.status_code == 200, res.text
    row = res.json()
    assert row["metadata"]["event_count"] == 2
    _track(row)
    # A window that still exceeds the cap is refused too.
    res = client.get(
        f"/api/monitoring/{mission_id}/history/export",
        params={"format": "csv", "from": base, "to": base + 600},
    )
    assert res.status_code == 422


def test_export_redacts_pii_in_rows_and_title(tmp_path, monkeypatch):
    path = str(tmp_path / "p34pii.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    mission_id = str(uuid.uuid4())
    _mission(path, mission_id, title="watch for someone@example.com")
    _event(path, mission_id, "ev34_pii", 1_700_000_000.0, diff={
        "before": "contact someone@example.com or +91 98765 43210",
        "after": "price dropped",
    })
    try:
        row = _track(export_monitoring_history(
            mission_id, "xlsx", db_path=path))
        wb = openpyxl.load_workbook(row["filepath"], read_only=True)
        cell_text = " ".join(
            str(c) for r in wb["History"].iter_rows(values_only=True) for c in r
        )
        assert "someone@example.com" not in cell_text
        assert "98765 43210" not in cell_text
        assert "[REDACTED]" in cell_text
        assert "someone@example.com" not in row["title"]

        csv_row = _track(export_monitoring_history(
            mission_id, "csv", db_path=path))
        csv_text = Path(csv_row["filepath"]).read_text(encoding="utf-8")
        assert "someone@example.com" not in csv_text
        assert "98765 43210" not in csv_text
        assert "[REDACTED]" in csv_text
    finally:
        _cleanup()


def test_endpoints_404_and_bad_format(tmp_path, monkeypatch):
    path = str(tmp_path / "p34err.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    assert client.get(
        "/api/monitoring/no-such-mission/history/export").status_code == 404
    mission_id = str(uuid.uuid4())
    _mission(path, mission_id)
    res = client.get(f"/api/monitoring/{mission_id}/history/export",
                     params={"format": "pdf"})
    assert res.status_code == 422
    job = _job(path)
    assert client.get(
        f"/api/scheduled/no-such-job/runs/obsrun_x/export").status_code == 404
    current = _run(job["id"], job["conversation_id"], path,
                   price=35990, task_suffix="a")
    assert client.get(
        f"/api/scheduled/{job['id']}/runs/obsrun_nope/export").status_code == 404
    res = client.get(
        f"/api/scheduled/{job['id']}/runs/{current['id']}/export",
        params={"format": "xlsx"})
    assert res.status_code == 422


def test_run_export_endpoint_returns_artifact_and_downloads(tmp_path, monkeypatch):
    path = str(tmp_path / "p34dl.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    job = _job(path)
    current = _run(job["id"], job["conversation_id"], path,
                   price=32990, task_suffix="a")
    try:
        res = client.get(
            f"/api/scheduled/{job['id']}/runs/{current['id']}/export",
            params={"format": "md"})
        assert res.status_code == 200, res.text
        row = res.json()
        _track(row)
        assert row["artifact_id"].startswith("art_")
        assert row["version"] == 1
        dl = client.get(f"/api/artifacts/{row['artifact_id']}/download")
        assert dl.status_code == 200
        assert b"# Scheduled run report" in dl.content
        assert current["id"].encode() in dl.content
        assert b"Condition verdict:" in dl.content
    finally:
        _cleanup()


def test_routing_sends_monitoring_exports_to_new_builders():
    mission = "11111111-2222-3333-4444-555555555555"
    job = "0123456789abcdef0123456789abcdef"
    hist = classify_intent(
        f"export the monitoring history for mission {mission} as xlsx")
    assert hist.operation_type == ResearchOperationType.EXPORT_MONITORING_HISTORY
    assert hist.objective is not None
    assert hist.objective.primary_intent == "export_monitoring_history"
    assert hist.objective.entities["mission_id"] == mission
    assert hist.requested_format == "xlsx"

    hist2 = classify_intent("export the watch history as csv")
    assert hist2.operation_type == ResearchOperationType.EXPORT_MONITORING_HISTORY
    assert hist2.objective.primary_intent == "export_monitoring_history"

    run = classify_intent(
        f"export run obsrun_abcdef0123456789 of job {job} as md")
    assert run.operation_type == ResearchOperationType.EXPORT_SCHEDULED_RUN
    assert run.objective is not None
    assert run.objective.primary_intent == "export_scheduled_run"
    assert run.objective.entities["run_id"] == "obsrun_abcdef0123456789"
    assert run.objective.entities["job_id"] == job

    # The named-topic research exports (Phase 1 emergency patch C /
    # 2.3) still route to the research export sink, untouched.
    for text in (
        "export the FastAPI research as PDF",
        "export the previous analysis as a pdf",
        "bro generate a pdf man",
    ):
        cls = classify_intent(text)
        assert cls.operation_type == ResearchOperationType.EXPORT_EXISTING_PACKAGE, text
        assert cls.operation_type != ResearchOperationType.EXPORT_MONITORING_HISTORY
        assert cls.operation_type != ResearchOperationType.EXPORT_SCHEDULED_RUN

    # A real watch ask is still a watch, not an export.
    watch = classify_intent(
        "watch the price of Sony headphones every 10 minutes")
    assert watch.objective is not None
    assert watch.objective.primary_intent == "monitor_product"
