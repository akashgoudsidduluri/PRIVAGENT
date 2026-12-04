"""Startup orphan reconciliation for artifacts (Phase 3, item 3.5 O3).

Runs once at backend startup (see ``app.main._lifespan``): every
artifact row whose file is missing from disk is marked ``missing``
(a new status — see :func:`app.db.mark_artifact_missing` — because
neither ``completed`` nor ``superseded`` says "file gone" honestly),
and every file in the artifacts dir with no row is logged, never
silently deleted. Nothing is deleted here: a row keeps pointing at
its (absent) path for forensics, and an unrowed file stays on disk
until an operator decides.

Skipped under pytest (like the secret migration and the scheduler):
the function is unit-tested directly against a temp DB + temp dir.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("navigator.artifacts")


def reconcile_artifact_orphans(
    artifacts_dir: str | Path,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Reconcile artifact rows against files on disk.

    Returns ``{"marked_missing": [artifact_ids], "unrowed_files":
    [paths], "checked_rows": n, "checked_files": m}``. Rows whose
    file is missing but whose status is already ``superseded`` or
    ``missing`` are left alone (already not-live); only live rows
    (``ready``/``completed``) are marked.
    """
    from . import db

    artifacts_dir = Path(artifacts_dir).resolve()
    rows = db.list_all_artifact_rows(db_path=db_path)
    marked: list[str] = []
    known_files: set[str] = set()
    for row in rows:
        filepath = str(row.get("filepath") or "")
        if not filepath:
            continue
        try:
            resolved = str(Path(filepath).resolve())
        except Exception:
            resolved = filepath
        known_files.add(resolved)
        status = str(row.get("status") or "")
        if status in ("ready", "completed"):
            if not Path(filepath).is_file():
                if db.mark_artifact_missing(str(row["artifact_id"]), db_path=db_path):
                    marked.append(str(row["artifact_id"]))
                    logger.warning(
                        "artifact %s marked missing: file not on disk: %s",
                        row["artifact_id"], filepath,
                    )
    unrowed: list[str] = []
    if artifacts_dir.is_dir():
        for path in sorted(artifacts_dir.rglob("*")):
            if not path.is_file():
                continue
            try:
                resolved = str(path.resolve())
            except Exception:
                resolved = str(path)
            if resolved not in known_files:
                unrowed.append(resolved)
                logger.warning(
                    "unrowed artifact file on disk (kept, not deleted): %s",
                    resolved,
                )
    return {
        "marked_missing": marked,
        "unrowed_files": unrowed,
        "checked_rows": len(rows),
        "checked_files": len(known_files) + len(unrowed),
    }
