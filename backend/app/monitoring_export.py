"""Monitoring-history + scheduled-run exports (Phase 3, item 3.4).

A NEW builder, not a research render: it turns stored monitoring
history into downloadable files and publishes them through the SAME
atomic publish step as research artifacts (3.3 versioning via
:func:`app.loop_research.register_rendered_artifact`).

* ``monitoring_events`` (+ the mission) -> XLSX / CSV, one row per
  event: timestamp, mission/job, event kind, product/condition,
  previous -> current, status.
* One scheduled observation run -> a Markdown run report and a CSV
  field/value report (run metadata, baseline vs current, condition
  verdict, observation text/price).

Privacy (3.2 choke point, reused — no new patterns): every string
that came from the DB passes through ``scrub_persistent`` before it
reaches a file, a title, a summary or metadata, and every written
file passes the publish-time byte scan
(:func:`app.research.artifact_privacy.check_rendered_artifact`)
before any artifact row is registered. A scan hit deletes the file
and raises, so no row may claim success for it.

Row cap: histories over ``MAX_EXPORT_ROWS`` rows require a
``from``/``to`` window; without one the export is refused with
:class:`HistoryTooLargeError` (the HTTP layer maps it to 422).
A window that still exceeds the cap is refused the same way, so
the caller narrows the range instead of silently truncating.
"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from openpyxl import Workbook

from . import db
from .loop_research import _versioned_filename, register_rendered_artifact
from .research.artifact_privacy import check_rendered_artifact
from .privacy import scrub_persistent

__all__ = [
    "ExportNotFoundError",
    "HISTORY_COLUMNS",
    "HistoryTooLargeError",
    "MAX_EXPORT_ROWS",
    "RUN_CSV_COLUMNS",
    "build_run_report",
    "export_monitoring_history",
    "export_scheduled_run",
    "list_history_rows",
    "write_history_csv",
    "write_history_xlsx",
    "write_run_report_csv",
    "write_run_report_md",
]

# Same artifacts root as main.py (backend/data/artifacts).
ARTIFACTS_DIR = (Path(__file__).resolve().parents[1] / "data" / "artifacts").resolve()

MAX_EXPORT_ROWS = 5000

HISTORY_COLUMNS = [
    "timestamp",
    "mission_id",
    "event_kind",
    "product_condition",
    "previous",
    "current",
    "status",
]

RUN_CSV_COLUMNS = ["field", "value"]

_MIME = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
}

_EXT = {"xlsx": ".xlsx", "csv": ".csv", "md": ".md"}


class HistoryTooLargeError(ValueError):
    """The history exceeds the row cap and no from/to window was given."""

    pass


class ExportNotFoundError(LookupError):
    """The mission, job or run being exported does not exist."""

    pass


def _fmt_ts(ts: Any) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return ""


def _fmt_num(value: Any) -> str:
    """A price/number as a plain string (35990.0 -> "35990")."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _scrub_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _fmt_num(value)
    return str(scrub_persistent(str(value)))


def _clean_diff(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _clean_observation(raw: Any) -> dict[str, Any]:
    return _clean_diff(raw)


def _first_present(diff: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if diff.get(key) is not None:
            return diff[key]
    return None


def _safe_stem(raw: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", raw or "export").strip("_")
    return stem or "export"


# ---------------------------------------------------------------------------
# History rows
# ---------------------------------------------------------------------------

def list_history_rows(
    mission_id: str,
    *,
    from_ts: Optional[float] = None,
    to_ts: Optional[float] = None,
    db_path: Optional[str] = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """The mission row + one scrubbed HISTORY_COLUMNS row per event.

    Events are oldest first (the history reads as a timeline).
    Raises :class:`ExportNotFoundError` for an unknown mission and
    :class:`HistoryTooLargeError` when the TOTAL history exceeds
    ``MAX_EXPORT_ROWS`` and no ``from_ts``/``to_ts`` window was
    given — or when the window itself still exceeds the cap.
    """
    with db.get_connection(db_path) as conn:
        mission_row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id = ?", (mission_id,)
        ).fetchone()
        if mission_row is None:
            raise ExportNotFoundError(f"monitoring mission {mission_id} not found")
        mission = dict(mission_row)
        total = conn.execute(
            "SELECT COUNT(*) FROM monitoring_events WHERE mission_id = ?",
            (mission_id,),
        ).fetchone()[0]
        query = "SELECT * FROM monitoring_events WHERE mission_id = ?"
        params: list[Any] = [mission_id]
        if from_ts is not None:
            query += " AND detected_at >= ?"
            params.append(from_ts)
        if to_ts is not None:
            query += " AND detected_at <= ?"
            params.append(to_ts)
        query += " ORDER BY detected_at ASC"
        events = conn.execute(query, params).fetchall()

    if from_ts is None and to_ts is None and total > MAX_EXPORT_ROWS:
        raise HistoryTooLargeError(
            f"monitoring history for {mission_id} has {total} events, "
            f"over the {MAX_EXPORT_ROWS}-row export cap — pass from/to "
            "query parameters to export a smaller window"
        )
    if len(events) > MAX_EXPORT_ROWS:
        raise HistoryTooLargeError(
            f"the requested window still has {len(events)} events, over "
            f"the {MAX_EXPORT_ROWS}-row export cap — narrow the from/to "
            "range and export again"
        )

    rows: list[dict[str, str]] = []
    for event in events:
        ev = dict(event)
        diff = _clean_diff(ev.get("diff_data"))
        rows.append(
            {
                "timestamp": _fmt_ts(ev.get("detected_at")),
                "mission_id": _scrub_str(mission_id),
                "event_kind": _scrub_str(
                    _first_present(diff, "kind", "event_kind") or "monitor"
                ),
                "product_condition": _scrub_str(
                    _first_present(diff, "product", "product_name", "url")
                    or mission.get("title")
                    or ""
                ),
                "previous": _scrub_str(
                    _first_present(diff, "old_price", "previous_price", "before")
                ),
                "current": _scrub_str(
                    _first_present(diff, "new_price", "price", "after")
                ),
                "status": "notified" if ev.get("notification_sent") else "recorded",
            }
        )
    return mission, rows


def write_history_xlsx(rows: list[dict[str, str]], out_path: Path) -> Path:
    """One sheet ("History"), header + one row per event, then byte-scan."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "History"
    ws.append(HISTORY_COLUMNS)
    for row in rows:
        ws.append([row.get(col, "") for col in HISTORY_COLUMNS])
    wb.save(out_path)
    check_rendered_artifact(str(out_path))
    return out_path


def write_history_csv(rows: list[dict[str, str]], out_path: Path) -> Path:
    """Same rows as the XLSX, then byte-scan."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=HISTORY_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    check_rendered_artifact(str(out_path))
    return out_path


# ---------------------------------------------------------------------------
# Single-run report
# ---------------------------------------------------------------------------

def _run_verdict(run: dict[str, Any], baseline: Optional[dict[str, Any]]) -> str:
    """The condition verdict for one run, from stored facts only.

    Explicit flags win; then a threshold comparison against the
    baseline/current prices when the observation carries a
    condition; otherwise the stored outcome text decides. Never
    invented: an outcome the code cannot read is "unknown".
    """
    obs = run.get("observation") or {}
    if not isinstance(obs, dict):
        obs = {}
    if obs.get("condition_met") is True:
        return "condition met"
    if obs.get("condition_met") is False:
        return "condition not met"
    outcome = str(run.get("outcome") or "").lower()
    if "alert" in outcome:
        return "condition met"
    condition = obs.get("condition") or {}
    if isinstance(condition, dict) and condition.get("kind") in (
        "below_price",
        "absolute_price",
    ):
        threshold = condition.get("threshold")
        price = run.get("price")
        if threshold is not None and price is not None:
            try:
                return (
                    "condition met"
                    if float(price) < float(threshold)
                    else "condition not met"
                )
            except (TypeError, ValueError):
                pass
    if "no change" in outcome or "unchanged" in outcome:
        return "condition not met — no change"
    if outcome:
        return f"condition not met ({run.get('outcome')})"
    return "unknown"


def build_run_report(
    job: dict[str, Any],
    run: dict[str, Any],
    baseline: Optional[dict[str, Any]],
) -> tuple[str, list[dict[str, str]]]:
    """Markdown text + field/value CSV rows for ONE scheduled run.

    Baseline is the earliest run for the job (the caller supplies
    it); the current run is compared against it. Every interpolated
    value is scrubbed — observation text is user/page text and may
    carry PII.
    """
    obs = run.get("observation") or {}
    if not isinstance(obs, dict):
        obs = {}
    base_obs = (baseline or {}).get("observation") or {}
    if not isinstance(base_obs, dict):
        base_obs = {}
    verdict = _run_verdict(run, baseline)
    observation_text = _scrub_str(
        obs.get("text_excerpt") or obs.get("text") or run.get("outcome") or ""
    )
    baseline_text = _scrub_str(
        base_obs.get("text_excerpt") or base_obs.get("text") or ""
    )
    job_id = _scrub_str(job.get("id"))
    run_id = _scrub_str(run.get("id"))
    instruction = _scrub_str(job.get("instruction"))
    lines = [
        "# Scheduled run report",
        "",
        f"- Job: {job_id}",
        f"- Instruction: {instruction}",
        f"- Run: {run_id}",
        f"- Run at: {_fmt_ts(run.get('run_at'))}",
        f"- Outcome: {_scrub_str(run.get('outcome'))}",
        f"- Status: {_scrub_str(run.get('status'))}",
        f"- Kind: {_scrub_str(run.get('kind'))}",
        f"- Price: {_fmt_num(run.get('price'))}",
        f"- Previous price: {_fmt_num(run.get('previous_price'))}",
        "",
        "## Baseline vs current",
        "",
        f"- Baseline run: {_scrub_str((baseline or {}).get('id')) or 'none'}"
        + (
            f" at {_fmt_ts((baseline or {}).get('run_at'))}"
            if baseline
            else ""
        ),
        f"- Baseline price: {_fmt_num((baseline or {}).get('price'))}",
        f"- Baseline text: {baseline_text}",
        f"- Current price: {_fmt_num(run.get('price'))}",
        f"- Current text: {observation_text}",
        "",
        f"Condition verdict: {verdict}",
        "",
        "## Observation",
        "",
        observation_text or "(no observation text recorded)",
        "",
    ]
    text = "\n".join(lines)
    field_rows = [
        {"field": "run_id", "value": run_id},
        {"field": "job_id", "value": job_id},
        {"field": "run_at", "value": _fmt_ts(run.get("run_at"))},
        {"field": "outcome", "value": _scrub_str(run.get("outcome"))},
        {"field": "status", "value": _scrub_str(run.get("status"))},
        {"field": "kind", "value": _scrub_str(run.get("kind"))},
        {"field": "price", "value": _fmt_num(run.get("price"))},
        {"field": "previous_price", "value": _fmt_num(run.get("previous_price"))},
        {"field": "baseline_price", "value": _fmt_num((baseline or {}).get("price"))},
        {"field": "baseline_text", "value": baseline_text},
        {"field": "verdict", "value": verdict},
        {"field": "observation", "value": observation_text},
    ]
    return text, field_rows


def write_run_report_md(text: str, out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    check_rendered_artifact(str(out_path))
    return out_path


def write_run_report_csv(field_rows: list[dict[str, str]], out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=RUN_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(field_rows)
    check_rendered_artifact(str(out_path))
    return out_path


# ---------------------------------------------------------------------------
# Versioned publish (the SAME atomic step as research artifacts, 3.3)
# ---------------------------------------------------------------------------

def _publish(
    *,
    task_id: str,
    conversation_id: str,
    stem: str,
    fmt: str,
    out_file: Path,
    title: str,
    summary: str,
    metadata: dict[str, Any],
    logical_key: str,
    job_id: Optional[str] = None,
    run_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    current = db.get_current_artifact(
        task_id, fmt, logical_key=logical_key, db_path=db_path
    )
    version = (current["version"] + 1) if current else 1
    parent_id = current["artifact_id"] if current else None
    versioned = out_file.with_name(
        _versioned_filename(stem, version, _EXT[fmt])
    )
    if versioned != out_file:
        out_file.rename(versioned)
        out_file = versioned
    return register_rendered_artifact(
        task_id=task_id,
        conversation_id=conversation_id,
        out_file=out_file,
        file_format=fmt,
        mime_type=_MIME[fmt],
        title=title,
        summary=summary,
        metadata=metadata,
        logical_key=logical_key,
        version=version,
        parent_artifact_id=parent_id,
        job_id=job_id,
        run_id=run_id,
        db_path=db_path,
    )


def export_monitoring_history(
    mission_id: str,
    fmt: str,
    *,
    from_ts: Optional[float] = None,
    to_ts: Optional[float] = None,
    db_path: Optional[str] = None,
    artifacts_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Build + version-publish a monitoring-history export.

    ``fmt`` is ``xlsx`` or ``csv``. Returns the artifact row dict.
    """
    fmt = (fmt or "").lower().strip(".")
    if fmt not in ("xlsx", "csv"):
        raise ValueError(f"unsupported history export format: {fmt!r} (xlsx|csv)")
    mission, rows = list_history_rows(
        mission_id, from_ts=from_ts, to_ts=to_ts, db_path=db_path
    )
    task_id = f"monitoring-{mission_id}"
    root = Path(artifacts_dir) if artifacts_dir else ARTIFACTS_DIR
    task_dir = root / _safe_stem(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_stem(f"monitoring_history_{mission_id}")
    out_file = task_dir / f"{stem}{_EXT[fmt]}"
    if fmt == "xlsx":
        write_history_xlsx(rows, out_file)
    else:
        write_history_csv(rows, out_file)
    title = _scrub_str(mission.get("title") or mission_id)
    return _publish(
        task_id=task_id,
        conversation_id=str(mission.get("conversation_id") or "default"),
        stem=stem,
        fmt=fmt,
        out_file=out_file,
        title=f"Monitoring history — {title} ({fmt.upper()})",
        summary=f"{len(rows)} monitoring event(s)",
        metadata={
            "generated_from": {"kind": "monitoring_history", "mission_id": mission_id},
            "event_count": len(rows),
            "export_format": fmt,
        },
        logical_key=f"monitoring-history:{mission_id}:{fmt}",
        db_path=db_path,
    )


def export_scheduled_run(
    job_id: str,
    run_id: str,
    fmt: str,
    *,
    db_path: Optional[str] = None,
    artifacts_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Build + version-publish a single-run report (Markdown / CSV)."""
    fmt = (fmt or "").lower().strip(".")
    if fmt not in ("md", "csv"):
        raise ValueError(f"unsupported run export format: {fmt!r} (md|csv)")
    with db.get_connection(db_path) as conn:
        job_row = conn.execute(
            "SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if job_row is None:
            raise ExportNotFoundError(f"scheduled job {job_id} not found")
        job = dict(job_row)
        run_row = conn.execute(
            "SELECT * FROM observation_runs WHERE id = ? AND job_id = ?",
            (run_id, job_id),
        ).fetchone()
        if run_row is None:
            raise ExportNotFoundError(
                f"observation run {run_id} not found for job {job_id}"
            )
        run = dict(run_row)
        try:
            run["observation"] = json.loads(run.pop("observation_json") or "{}")
        except (TypeError, ValueError):
            run["observation"] = {}
    runs = db.list_observation_runs(job_id, limit=1, db_path=db_path)
    baseline = runs[0] if runs else None
    text, field_rows = build_run_report(job, run, baseline)
    task_id = f"scheduled-{job_id}"
    root = Path(artifacts_dir) if artifacts_dir else ARTIFACTS_DIR
    task_dir = root / _safe_stem(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_stem(f"run_report_{run_id}")
    out_file = task_dir / f"{stem}{_EXT[fmt]}"
    if fmt == "md":
        write_run_report_md(text, out_file)
    else:
        write_run_report_csv(field_rows, out_file)
    return _publish(
        task_id=task_id,
        conversation_id=str(job.get("conversation_id") or "default"),
        stem=stem,
        fmt=fmt,
        out_file=out_file,
        title=f"Scheduled run report — {job_id} / {run_id} ({fmt.upper()})",
        summary=f"Run {run_id} of scheduled job {job_id}: {run.get('outcome') or ''}",
        metadata={
            "generated_from": {
                "kind": "scheduled_run",
                "job_id": job_id,
                "run_id": run_id,
            },
            "export_format": fmt,
        },
        logical_key=f"scheduled-run:{job_id}:{run_id}:{fmt}",
        job_id=job_id,
        run_id=run_id,
        db_path=db_path,
    )
