"""Shared cancellation primitive — Stream 5 (B7).

One cancellation token/flag per task, threaded through every layer
that can outlive the operator's patience:

* the bounded browser-render queue (:mod:`app.adaptive_retrieval`),
* ``retrieve_observation()`` and the headless render behind it,
* ``hub.send_action`` / extension actions (:mod:`app.hub`),
* monitoring ticks (:mod:`app.monitoring_scheduler`),
* scheduled-job runs (:mod:`app.scheduler`).

Design
-------
The token itself is a :class:`threading.Event` so it works from sync
code (the retrieval ladder, ``subprocess``-backed renders) as well as
async code (the hub, the scheduler loops) with no event-loop
affinity. One token per id, held in a module registry; ids are task
ids for browser tasks and scheduled-job ids / mission ids for
background work — the key is just an opaque string, so every layer
can share the same vocabulary.

Cancellation is *sticky and one-way*: once cancelled, a token never
un-cancels. That is what makes the "never reported as successful"
guarantee enforceable — every layer re-checks the token *after* its
work finishes and *before* it delivers anything, and a late result
for a cancelled id is discarded (see :func:`discard_late_result`),
not delivered.

Bridging to the existing registries
-----------------------------------
The agent loop already has its own cancel set
(:mod:`app.loop_state`, ``request_cancel`` / ``is_cancelled``) and
the hub has :meth:`app.hub.Hub.abort_task_actions`. This module does
not replace either: :func:`cancel_task` fans out to all three (token
+ loop set + in-flight hub actions) so a cancel issued through any
one entry point — the ``POST /api/task/{id}/cancel`` endpoint, a
monitoring-mission cancel, a scheduled-job cancel — reaches every
layer. :func:`is_task_cancelled` likewise consults all three, so a
layer that only knows a task id sees a cancel even if it was issued
before its token existed. The loop-state / hub imports are lazy
(function-local) so this module has no import cycle with either.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Optional

__all__ = [
    "CancellationToken",
    "cancel_task",
    "cancelled_result",
    "discard_late_result",
    "get_token",
    "is_task_cancelled",
]

# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------


class CancellationToken:
    """A sticky, one-way, thread-safe cancellation flag for one id.

    Backed by :class:`threading.Event`: no event-loop affinity, so
    sync retrieval code and async hub/scheduler code share it.
    """

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        self._event = threading.Event()

    def cancel(self) -> None:
        """Cancel. Idempotent; a cancelled token never un-cancels."""
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        """Raise :class:`asyncio.CancelledError` when cancelled."""
        if self._event.is_set():
            raise asyncio.CancelledError(f"task {self.task_id} cancelled")

    def wait(self, timeout: float | None = None) -> bool:
        """Block (sync) until cancelled or *timeout* elapses.

        Returns True when cancelled, False on timeout.
        """
        return self._event.wait(timeout)

    async def wait_async(self, timeout: float | None = None) -> bool:
        """Async wait: poll the event so the loop stays responsive.

        Returns True when cancelled within *timeout*, False otherwise.
        """
        import time

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self._event.is_set():
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_tokens: dict[str, CancellationToken] = {}
_tokens_lock = threading.Lock()


def get_token(task_id: str) -> CancellationToken:
    """The token for *task_id*, creating it on first use."""
    with _tokens_lock:
        token = _tokens.get(task_id)
        if token is None:
            token = CancellationToken(task_id)
            _tokens[task_id] = token
        return token


def _drop_token(task_id: str) -> None:
    with _tokens_lock:
        _tokens.pop(task_id, None)


# ---------------------------------------------------------------------------
# Cross-layer cancel / query
# ---------------------------------------------------------------------------


def is_task_cancelled(task_id: str | None) -> bool:
    """True when *task_id* was cancelled through any entry point.

    Consults, in order: this module's token, the agent loop's cancel
    set (``loop_state.is_cancelled`` — the ``/api/task/{id}/cancel``
    endpoint writes it), and the hub task record's ``cancelled``
    flag. Any one of them saying cancelled is enough: a layer that
    checks this before delivering a result cannot report a cancelled
    task as successful.
    """
    if not task_id:
        return False
    with _tokens_lock:
        token = _tokens.get(task_id)
    if token is not None and token.is_cancelled():
        return True
    try:
        from .loop_state import is_cancelled as _loop_is_cancelled

        if _loop_is_cancelled(task_id):
            return True
    except Exception:
        pass
    try:
        from .hub import hub as _hub

        record = _hub.tasks.get(task_id)
        if record is not None and getattr(record, "cancelled", False):
            return True
    except Exception:
        pass
    return False


def cancel_task(task_id: str) -> CancellationToken:
    """Cancel *task_id* everywhere at once.

    Sets this module's token, the loop's cancel set (so the agent
    loop stops before its next step), and fails any in-flight
    extension action for the task immediately (so ``send_action``
    does not wait out its 45 s timeout). Returns the token. Does
    not touch the task record's ``state`` — the loop / the cancel
    endpoint owns the terminal-state transition, and a record must
    never be marked ``completed`` after this call.
    """
    token = get_token(task_id)
    token.cancel()
    try:
        from .loop_state import request_cancel

        request_cancel(task_id)
    except Exception:
        pass
    try:
        from .hub import hub as _hub

        _hub.abort_task_actions(task_id)
    except Exception:
        pass
    return token


def cancelled_result(reason: str = "task cancelled") -> dict[str, Any]:
    """The standard ``ok: False`` result for a cancelled operation.

    Callers must treat it exactly like any other failure result —
    never as a value to deliver as a success.
    """
    return {
        "ok": False,
        "error": {
            "code": "CANCELLED",
            "message": reason,
            "recoverable": False,
        },
    }


def discard_late_result(task_id: str | None, result: Any) -> bool:
    """True when *result* arrived for a cancelled id and must be dropped.

    The single choke point for the "late result" rule: any layer that
    finishes work for an id checks this before delivering, recording,
    or broadcasting the result. A cancelled task's late success is
    discarded, never stored as an observation, never posted to a
    chat, never written to an outbox row as a completion.
    """
    if task_id is None:
        return False
    return is_task_cancelled(task_id)
