"""Cumulative per-job "save the result" writer (Phase 1.6, S1-F2/S7-5).

An explicit save request ("save the result", "save the result as
markdown", ...) persists the job's structured result as ONE
cumulative Markdown file per job, updated IN PLACE each run — history
accumulates across runs, never one document per tick — and the
notification links to it (the artifact row is collected by the
finalizer like any other run artifact).

Jobs WITHOUT a save request produce ZERO artifacts: the writer is
only ever called when :func:`save_requested` matches the job's own
wording, so the observation contract (no artifact unless explicitly
requested) cannot regress silently.

Format: Markdown is the writer's format. A requested format the
existing renderers support is honoured — Markdown requested stays
Markdown; any other explicitly requested format is recorded in the
file header and artifact metadata, and the file is still Markdown
(no PDF/DOCX renderer exists for observation results — the header
says so instead of silently minting the wrong format).
"""
from __future__ import annotations

import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import db

#: Serialises every cumulative append (read-check-write + artifact
#: row) across threads. The in-flight guard (Phase 1.7) bounds
#: concurrency in practice, but the "idempotent per run" contract
#: must hold even if two callers race: without this lock two calls
#: with the same task id could both pass the marker check and both
#: append. Finding (a).
_CUMULATIVE_WRITE_LOCK = threading.Lock()

#: Default artifact directory — the same directory the artifact
#: download endpoint serves from (see ``app.main.ARTIFACTS_DIR``).
#: Tests monkeypatch this module attribute to a temp dir.
ARTIFACTS_DIR = Path(__file__).resolve().parents[1] / "data" / "artifacts"

#: Explicit save-request phrases. "save the result" is the canonical
#: wording; "save it / save this / save the output" are the same
#: request with a pronoun. A bare "save" with no object is NOT a
#: request (it could be "save money" / "save the page").
_SAVE_RE = re.compile(
    r"\bsave\s+(the\s+)?(result|results|output|outcome|it|this)\b",
    re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")


def _job_text(job: dict[str, Any]) -> str:
    return " ".join(
        str(job.get(key) or "") for key in ("objective", "instruction"))


def save_requested(job: dict[str, Any] | None) -> bool:
    """True only when the job's own wording explicitly asks for the
    result to be saved."""
    if not job:
        return False
    return bool(_SAVE_RE.search(_job_text(job)))


def requested_save_format(job: dict[str, Any] | None) -> str:
    """The format the job explicitly requested, or "markdown".

    Uses the shared explicit-format detector, so a format counts
    only when the user named it — never a pipeline default.
    """
    if not job:
        return "markdown"
    try:
        from .task_types import explicit_artifact_formats

        formats = explicit_artifact_formats(_job_text(job))
    except Exception:
        formats = []
    return formats[0] if formats else "markdown"


def _display_name(job: dict[str, Any]) -> str:
    """Human job name for the file header — never a URL, capped."""
    text = _URL_RE.sub(" ", _job_text(job))
    text = re.sub(r"\s+", " ", text).strip(" .—-")
    return text[:80] or "Scheduled job"


def _first_url(job: dict[str, Any]) -> str | None:
    m = _URL_RE.search(_job_text(job))
    return m.group(0).rstrip(").,") if m else None


def _run_marker(task_id: str) -> str:
    return f"<!-- run: {task_id} -->"


def _write_text_atomic(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically: temp file in the
    same directory + flush + fsync + ``os.replace``, so a crash
    mid-write never leaves a half-written file behind (Finding (a)).
    The temp file is removed if anything fails."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".",
                                    suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def append_cumulative_result(job: dict[str, Any], *, task_id: str,
                             outcome: str, answer: str,
                             observation: dict[str, Any] | None = None,
                             db_path: Optional[str] = None,
                             artifacts_dir: Path | None = None,
                             ) -> dict[str, Any] | None:
    """Append one run's structured result to the job's cumulative
    Markdown file (creating it on the first run) and register/update
    the single artifact row for the job.

    The whole read-check-write + artifact-row sequence runs under
    :data:`_CUMULATIVE_WRITE_LOCK` and the file write is atomic
    (temp file + ``os.replace``), so the per-task-id idempotency
    holds under concurrency and a crash cannot leave a half-written
    file. The artifact id is stable per job (``scheduled-<job_id>``),
    so ``db.save_artifact`` upserts: exactly ONE artifact row exists
    no matter how many runs append. The write is idempotent per run:
    a run whose ``<!-- run: <task_id> -->`` marker is already in the
    file appends nothing. Returns the artifact row, or None when
    this task already has its entry.
    """
    with _CUMULATIVE_WRITE_LOCK:
        return _append_cumulative_result_locked(
            job, task_id=task_id, outcome=outcome, answer=answer,
            observation=observation, db_path=db_path,
            artifacts_dir=artifacts_dir)


def _repair_missing_artifact_row(job: dict[str, Any], task_id: str,
                                 path: Path, filename: str,
                                 existing: str,
                                 db_path: Optional[str] = None,
                                 ) -> dict[str, Any] | None:
    """Rebuild the artifact row for a cumulative file that exists
    on disk but has no row (Finding (b)): a crash between the file
    write and ``db.save_artifact`` orphans the row, and later runs
    short-circuit on the run marker instead of creating it. The
    title is taken from the file's own header when parseable;
    the summary cannot be reliably attributed to one run from the
    file alone, so it is empty rather than invented."""
    job_id = str(job.get("id") or "")
    first_line = existing.split("\n", 1)[0].strip()
    header_prefix = "# Saved results — "
    if first_line.startswith(header_prefix):
        title = f"Saved results — {first_line[len(header_prefix):]}"
    else:
        title = f"Saved results — {_display_name(job)}"
    return db.save_artifact({
        "artifact_id": f"scheduled-{job_id}",
        "task_id": task_id,
        "conversation_id": job.get("conversation_id") or "",
        "filename": filename,
        "filepath": str(path),
        "file_format": "markdown",
        "mime_type": "text/markdown",
        "file_size_bytes": len(existing.encode("utf-8")),
        "title": title,
        "summary": "",
        "metadata": {"job_id": job_id, "cumulative": True,
                     "requested_format": requested_save_format(job),
                     "saved_format": "markdown",
                     "runs": existing.count("<!-- run: ")},
    }, db_path=db_path)


def _append_cumulative_result_locked(job: dict[str, Any], *, task_id: str,
                                     outcome: str, answer: str,
                                     observation: dict[str, Any] | None = None,
                                     db_path: Optional[str] = None,
                                     artifacts_dir: Path | None = None,
                                     ) -> dict[str, Any] | None:
    """Inner append: caller must hold :data:`_CUMULATIVE_WRITE_LOCK`."""
    job_id = str(job.get("id") or "")
    if not job_id or not task_id:
        return None
    directory = Path(artifacts_dir) if artifacts_dir is not None else ARTIFACTS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"scheduled-{job_id}.md"
    path = directory / filename
    requested_format = requested_save_format(job)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if _run_marker(task_id) in existing:
        # Finding (b): a crash between the file write and
        # db.save_artifact leaves a file with no row. The row
        # already existing is the normal path (no extra write);
        # a missing row is rebuilt from the file on disk so the
        # orphan can never persist past the next call.
        row = db.get_artifact(f"scheduled-{job_id}", db_path=db_path)
        if row is not None:
            return row
        return _repair_missing_artifact_row(
            job, task_id, path, filename, existing, db_path=db_path)
    obs = observation if isinstance(observation, dict) else {}
    facts: list[str] = []
    if obs.get("status"):
        facts.append(f"Status: {obs['status']}")
    if obs.get("page_title"):
        facts.append(f"Page title: {obs['page_title']}")
    if obs.get("price") is not None:
        facts.append(f"Price: {obs['price']}")
    if obs.get("text_hash"):
        facts.append(f"Text hash: {str(obs['text_hash'])[:12]}")
    if obs.get("url"):
        facts.append(f"URL: {obs['url']}")
    entry_lines = [
        _run_marker(task_id),
        f"## Run {now} — {outcome}",
        "",
        (answer or "").strip() or f"Run {outcome}.",
        "",
    ]
    if facts:
        entry_lines += [f"- {fact}" for fact in facts] + [""]
    entry = "\n".join(entry_lines)
    if not existing:
        url = _first_url(job) or "—"
        format_note = (
            "" if requested_format == "markdown"
            else f" (requested format: {requested_format}; saved as "
                 "Markdown — no PDF/DOCX renderer exists for "
                 "observation results)")
        header = (
            f"# Saved results — {_display_name(job)}\n\n"
            f"Job: `{job_id}` · Schedule: {job.get('schedule') or '—'} · "
            f"Source: {url}\n\n"
            f"Format: Markdown{format_note}\n\n"
            "One entry per run, newest last. This file is updated in "
            "place — no new document is created per run.\n\n"
        )
        content = header + entry
    else:
        content = existing.rstrip("\n") + "\n\n" + entry
    _write_text_atomic(path, content)
    runs = content.count("<!-- run: ")
    return db.save_artifact({
        "artifact_id": f"scheduled-{job_id}",
        "task_id": task_id,
        "conversation_id": job.get("conversation_id") or "",
        "filename": filename,
        "filepath": str(path),
        "file_format": "markdown",
        "mime_type": "text/markdown",
        "file_size_bytes": len(content.encode("utf-8")),
        "title": f"Saved results — {_display_name(job)}",
        "summary": (answer or "").strip()[:200],
        "metadata": {"job_id": job_id, "cumulative": True,
                     "requested_format": requested_format,
                     "saved_format": "markdown", "runs": runs},
    }, db_path=db_path)
