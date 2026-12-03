"""Task registry + WebSocket hub.

Broadcasts TaskProgress to /ws/client, routes EXECUTE_ACTION to a live
extension socket on /ws/extension, and matches RESULTs back to waiting
loops via an asyncio.Future per action id.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Coroutine, Optional

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from .cancellation import cancelled_result, is_task_cancelled

logger = logging.getLogger(__name__)

TERMINAL_STATES = {"completed", "failed", "cancelled"}
MAX_RETAINED_TASKS = 200

# H7: how long a chat waits for the shared browser tab before it is
# told "tab busy, queued" instead of stalling. The old behaviour held
# every other chat for the full 45 s action timeout; 10 s bounds the
# stall while still letting a normal step (a few seconds) finish.
# Override with PRIVAGENT_ACTION_LOCK_WAIT_S.
ACTION_LOCK_WAIT_S = float(os.getenv("PRIVAGENT_ACTION_LOCK_WAIT_S", "10"))
# Per-action step budget: a single extension action never waits
# longer than this for its RESULT (the caller's timeout_s may ask
# for less; it may not ask for more — an unbounded wait is how one
# hung step stalled every chat).
ACTION_STEP_BUDGET_S = 45.0


@dataclass
class TaskRecord:
    task_id: str
    instruction: str
    chat_id: Optional[str] = None
    file_token: Optional[str] = None
    state: str = "planning"
    steps_done: int = 0
    message: str = ""
    cancelled: bool = False
    pending_confirmation: Optional[dict[str, Any]] = None
    confirm_event: asyncio.Event = field(default_factory=asyncio.Event)
    confirm_decision: Optional[bool] = None
    # Task 12: set by POST /api/task/{id}/confirm when the operator
    # chooses "approve this step only". The loop reads it through the
    # confirm gate and consumes it in the batch gate; it never
    # overrides a refusal or any safety gate.
    confirm_step_only: bool = False
    # Task 4: takeover — the operator has the browser while the agent
    # observes nothing. ``takeover`` is the operator-facing record
    # (kind/reason/url/started_at only — never a secret); the event +
    # decision live here so the REST takeover endpoints and the loop
    # share exactly one wait.
    takeover: Optional[dict[str, Any]] = None
    takeover_event: asyncio.Event = field(default_factory=asyncio.Event)
    takeover_decision: Optional[bool] = None
    screenshot: Optional[str] = None
    # Phase timings for the UI telemetry (milliseconds).
    planner_ms: Optional[int] = None
    observe_ms: Optional[int] = None
    act_ms: Optional[int] = None
    step_status: Optional[str] = None
    step_result_ok: Optional[bool] = None
    # Task 11: per-step loop timings summary (durations, counts,
    # action types only — never page text, names, or values).
    # In-memory only; never persisted to a checkpoint.
    timings: Optional[dict[str, Any]] = None
    created_at: float = field(default_factory=time.monotonic)
    # P5.2 Task Intent & Browser Session Management
    intent: Optional[str] = None
    session_id: Optional[str] = None
    primary_tab_id: Optional[int] = None
    child_tab_ids: list[int] = field(default_factory=list)
    terminal_emitted: bool = False
    last_observation: Any = None
    # Task 3: domain allow-list for this task (None = not configured,
    # navigation allowed everywhere with a warning at task creation).
    allowed_domains: Optional[list[str]] = None
    # Task 9: long-horizon tasks get the 100-step cap + history
    # compaction; background tasks run without a live WebSocket client
    # and are pollable via GET /api/task/{id}. Neither flag weakens
    # any gate — allow-list, confirmation, takeover and payment limits
    # apply identically.
    long_horizon: bool = False
    background: bool = False
    # Task 9: the task's own tabs. Each entry is
    # {"tab_id", "url", "title", "active"}; the primary tab is the
    # first entry. The planner prompt lists them; switch_tab /
    # select_tab may only target a tab in this registry (unknown tabs
    # are rejected before anything is sent to the extension).
    tabs: list[dict[str, Any]] = field(default_factory=list)
    # Task 14: how this task is being executed — {"via", "connector",
    # "operation", "mutating", "reason"} for a connector-routed task,
    # or {"via": "webmcp_tool", "tool": ...} / {"via": "ucp_checkout",
    # "merchant": ...} once the loop uses a standard tool. Names and
    # reasons only, never content — safe for the UI and the API.
    route: Optional[dict[str, Any]] = None
    # Compound sub-task: one clause of a multi-clause instruction run
    # as its own mission under a parent task. The parent owns the chat
    # message and the final summary; a part never adds its own user
    # message or retitles the chat.
    compound_part: bool = False
    parent_task_id: Optional[str] = None


class ActionResultSlot:
    """One in-flight extension action.

    The future is bound to the running loop (not ``get_event_loop``, which
    binds to a stale loop on Windows after the first ``asyncio.run``)."""

    def __init__(self, task_id: str = "") -> None:
        self.task_id = task_id
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()


class Hub:
    def __init__(self, max_retained_tasks: int = MAX_RETAINED_TASKS) -> None:
        self.extension_sockets: list[WebSocket] = []
        self.client_sockets: list[WebSocket] = []
        self.tasks: dict[str, TaskRecord] = {}
        self._action_results: dict[str, ActionResultSlot] = {}
        # H7 (Stream 5): the global lock no longer serialises whole
        # steps across chats. It is now only the *tab* lock — held
        # while one action is in flight, because Chrome has one
        # active tab and the extension focuses it before acting
        # (ensureTabActive), so two concurrent dispatches yank the
        # tab back and forth mid-step. Two changes bound the stall
        # it used to cause:
        #   * a caller waits at most ACTION_LOCK_WAIT_S to acquire
        #     it; on expiry it gets a TAB_BUSY value (recoverable,
        #     queued=True) instead of blocking for the 45 s action
        #     timeout — the waiting chat is told "tab busy, queued"
        #     and its loop retries, rather than stalling silently;
        #   * steps within one chat are serialised by a *per-chat*
        #     lock (see _chat_action_locks), so a chat's own steps
        #     stay ordered while another chat's hung step can no
        #     longer block them past the bounded wait.
        # Alternative considered: dropping the global lock entirely
        # and relying on per-chat locks — rejected, because two
        # chats' actions would then interleave on the one active
        # tab and each step's observation could belong to the other
        # task's tab. The bounded wait keeps the atomicity and caps
        # the cross-chat stall at ACTION_LOCK_WAIT_S.
        self._action_lock = asyncio.Lock()
        # Per-chat step locks, keyed by chat_id (task id when the
        # task has no chat). Bounded: unlocked entries are pruned
        # when the dict grows (see _chat_lock_for).
        self._chat_action_locks: dict[str, asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self._max_retained_tasks = max_retained_tasks
        # Task 3: operator-attested profile report from the extension
        # (see /api/isolation/status). Chrome does not expose the profile
        # directory to extensions, so this is a self-report, not proof.
        self.extension_profile: dict[str, Any] = {}

    def set_extension_profile(self, info: dict[str, Any]) -> None:
        if isinstance(info, dict):
            self.extension_profile = dict(info)

    # Stream C (§7): read-only helpers for background-execution
    # decisions. A background executor asks "is a user task using
    # the browser right now?" without taking the action lock or
    # starting anything — the answer decides defer vs run (see
    # app.task_types.background_browser_decision). These helpers do
    # not change locking: the global _action_lock (Phase 2 H7) is
    # untouched and owned by the 25-finding work.
    def active_user_task_ids(self, *, exclude: Optional[str] = None) -> list[str]:
        """Ids of non-terminal, non-background tasks (the user's
        live work). Background tasks are not "user tasks" — a
        monitoring tick must not defer behind another tick."""
        return [
            t.task_id for t in self.tasks.values()
            if t.task_id != exclude
            and t.state not in TERMINAL_STATES
            and not t.background
        ]

    def has_active_user_task(self, *, exclude: Optional[str] = None) -> bool:
        return bool(self.active_user_task_ids(exclude=exclude))

    @property
    def extension_ws(self) -> Optional[WebSocket]:
        """Most recent live extension socket, or None."""
        return self.extension_sockets[-1] if self.extension_sockets else None

    def set_extension(self, ws: Optional[WebSocket]) -> None:
        if ws is not None and ws not in self.extension_sockets:
            self.extension_sockets.append(ws)

    def drop_extension(self, ws: WebSocket) -> None:
        if ws in self.extension_sockets:
            self.extension_sockets.remove(ws)
            if not self.extension_sockets:
                self.extension_profile = {}

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> "asyncio.Task[Any] | None":
        """Keep a strong reference to fire-and-forget broadcasts so the
        event loop cannot garbage-collect them mid-flight.

        Returns None (and drops the broadcast) when called with no
        running event loop — a sync caller such as a script or a test
        cannot schedule one. The coroutine is closed so it never
        warns, and the drop is logged: callers must not depend on
        delivery from a sync context; the missed-event pull covers it.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                coro.close()
            except Exception:
                pass
            logger.warning("hub.spawn called with no running event loop; broadcast dropped")
            return None
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def new_task(self, instruction: str, chat_id: Optional[str] = None, allowed_domains: Optional[list[str]] = None, long_horizon: bool = False, background: bool = False) -> TaskRecord:
        self._prune_tasks()
        task = TaskRecord(task_id=uuid.uuid4().hex, instruction=instruction, chat_id=chat_id, allowed_domains=allowed_domains, long_horizon=long_horizon, background=background)
        self.tasks[task.task_id] = task
        return task

    # -- Task 9: multi-tab registry --------------------------------------
    # NOTE (Task 9 review): the loop's registry lives in the loop's
    # working memory (agentLoop._register_tab_in_memory) and is mirrored
    # onto the record by run_task's progress handler — the helpers below
    # are NOT called by the loop. They exist for tests and for any future
    # caller that owns a record directly; do not assume the loop uses them.
    def register_tab(self, task_id: str, tab_id: int, url: str = "", title: str = "", active: bool = False) -> None:
        record = self.tasks.get(task_id)
        if record is None:
            return
        for tab in record.tabs:
            if tab.get("tab_id") == tab_id:
                tab["url"] = url or tab.get("url", "")
                tab["title"] = title or tab.get("title", "")
                break
        else:
            record.tabs.append({"tab_id": tab_id, "url": url, "title": title, "active": bool(active)})
        if active:
            self.set_active_tab(task_id, tab_id)

    def set_active_tab(self, task_id: str, tab_id: int) -> bool:
        record = self.tasks.get(task_id)
        if record is None:
            return False
        found = False
        for tab in record.tabs:
            tab["active"] = tab.get("tab_id") == tab_id
            found = found or tab.get("tab_id") == tab_id
        return found

    def _prune_tasks(self) -> None:
        """Bound memory: drop the oldest terminal task records once the
        registry is over budget. Running tasks are never pruned."""
        excess = len(self.tasks) - self._max_retained_tasks
        if excess <= 0:
            return
        removable = sorted(
            (t for t in self.tasks.values() if t.state in TERMINAL_STATES),
            key=lambda t: t.created_at,
        )
        for task in removable[:excess]:
            self.tasks.pop(task.task_id, None)

    def _chat_lock_for(self, task_id: str) -> asyncio.Lock:
        """The step lock for the chat that owns *task_id*.

        Steps in one chat run in order; steps in different chats
        proceed independently up to the bounded global tab lock.
        A task with no chat gets its own lock (keyed by task id),
        so chat-less work (e.g. the reload endpoint) never blocks
        a chat and is never blocked by one.
        """
        record = self.tasks.get(task_id)
        key = (record.chat_id if record is not None and record.chat_id else task_id)
        lock = self._chat_action_locks.get(key)
        if lock is None:
            if len(self._chat_action_locks) > 500:
                # Prune entries no other task is holding.
                self._chat_action_locks = {
                    k: v for k, v in self._chat_action_locks.items() if v.locked()
                }
            lock = asyncio.Lock()
            self._chat_action_locks[key] = lock
        return lock

    async def send_action(self, task_id: str, action: dict[str, Any], timeout_s: float = 45.0,
                          lock_wait_s: float | None = None):
        """Execute one browser action, atomically per chat (H7).

        Per-chat lock first (this chat's steps stay ordered), then
        the global tab lock with a *bounded* wait: if another chat's
        step holds the tab longer than ``lock_wait_s`` (default
        :data:`ACTION_LOCK_WAIT_S`), this call returns a TAB_BUSY
        value — ``ok: False, error.code TAB_BUSY, queued: True`` —
        instead of stalling for the action timeout. Every caller
        must check ``ok`` (audited, see below): TAB_BUSY is
        recoverable, so the loop retries it; it is never a result.
        A cancelled task returns the CANCELLED value at once, and a
        cancel that lands mid-action aborts the wait (see
        :meth:`_send_action_inner`) instead of waiting out the
        timeout.

        Caller audit (all check ``ok``; a timeout/TAB_BUSY/CANCELLED
        value is never treated as a result):
        * ``agentLoop`` init_session — ``if not init_res.get("ok")``
          fails the task.
        * ``agentLoop._LiveObservation`` — requires ``ok`` and an
          observation, else re-observes / fails.
        * ``loop_helpers._execute_with_retries`` — requires ``ok``;
          TIMEOUT on a non-idempotent action returns at once,
          TAB_BUSY (recoverable) is retried with backoff.
        * ``long_memory.replay_skill_steps`` — ``ok is False``
          fails the replay step to the planner.
        * ``main.reload_extension`` — returns the result dict to its
          API caller, which sees ``ok: False`` (no silent success).
        """
        if is_task_cancelled(task_id):
            return cancelled_result()
        wait_s = ACTION_LOCK_WAIT_S if lock_wait_s is None else max(0.0, float(lock_wait_s))
        async with self._chat_lock_for(task_id):
            if is_task_cancelled(task_id):
                return cancelled_result()
            try:
                await asyncio.wait_for(self._action_lock.acquire(), timeout=wait_s)
            except asyncio.TimeoutError:
                return {"ok": False, "error": {
                    "code": "TAB_BUSY",
                    "message": "browser tab busy — another chat's step is running; queued, retry shortly",
                    "recoverable": True,
                }, "queued": True}
            try:
                return await self._send_action_inner(task_id, action, timeout_s)
            finally:
                self._action_lock.release()

    async def _send_action_inner(self, task_id: str, action: dict[str, Any], timeout_s: float = 45.0):
        if not self.extension_sockets:
            for _ in range(30):
                await asyncio.sleep(0.1)
                if self.extension_sockets:
                    break
                if is_task_cancelled(task_id):
                    return cancelled_result()
        if not self.extension_sockets:
            raise RuntimeError("EXTENSION_DISCONNECTED: Chrome extension not connected. Ensure NAVIGATOR extension is enabled at chrome://extensions")

        action_id = uuid.uuid4().hex
        slot = ActionResultSlot(task_id)
        self._action_results[action_id] = slot
        message: dict[str, Any] = {"type": "EXECUTE_ACTION", "taskId": action_id, "payload": action}
        # Task 3: pass the task's allow-list to the extension so it can
        # refuse a disallowed navigation itself (defence in depth). The
        # backend loop is the authoritative gate; the extension check
        # only matters if a bad action somehow reaches it.
        _record = self.tasks.get(task_id)
        if _record is not None and _record.allowed_domains:
            message["allowedDomains"] = list(_record.allowed_domains)

        # Prefer the newest socket, but fall back to older live ones if a
        # send fails (e.g. a half-closed socket still in the registry).
        sent = False
        last_exc: Optional[Exception] = None
        for ws in reversed(list(self.extension_sockets)):
            try:
                await ws.send_json(message)
                sent = True
                break
            except Exception as exc:  # noqa: BLE001 — any send failure means dead
                last_exc = exc
                self.drop_extension(ws)
        if not sent:
            self._action_results.pop(action_id, None)
            if not slot.future.done():
                slot.future.cancel()
            raise RuntimeError(f"EXTENSION_DISCONNECTED: send failed: {last_exc}")

        # H7: the step budget is capped — a caller may ask for less,
        # never for more than ACTION_STEP_BUDGET_S. While waiting,
        # poll the cancellation token: a cancel aborts the wait at
        # once (raising CancelledError after failing the slot) instead
        # of waiting out the timeout, and the slot is released in the
        # finally below either way. A late RESULT for a cancelled
        # task is discarded by resolve_action's caller-side check —
        # see abort_task_actions, which already fails the slot.
        budget_s = min(float(timeout_s), ACTION_STEP_BUDGET_S)
        wait_task: asyncio.Task = asyncio.ensure_future(
            asyncio.wait_for(slot.future, budget_s))
        try:
            while True:
                done, _ = await asyncio.wait({wait_task}, timeout=0.05)
                if done:
                    break
                if is_task_cancelled(task_id):
                    wait_task.cancel()
                    if not slot.future.done():
                        slot.future.cancel()
                    raise asyncio.CancelledError(f"task {task_id} cancelled")
            # The result arrived — but a cancel may have raced it.
            # A late success for a cancelled task is discarded, never
            # returned as a result (B7).
            if is_task_cancelled(task_id):
                raise asyncio.CancelledError(f"task {task_id} cancelled")
            return wait_task.result()
        except asyncio.TimeoutError:
            return {"ok": False, "error": {"code": "TIMEOUT", "message": "extension action timeout", "recoverable": True}}
        except asyncio.CancelledError:
            if not slot.future.done():
                slot.future.cancel()
            raise
        finally:
            # Never leak result slots: every action must clean up exactly once.
            self._action_results.pop(action_id, None)

    async def notify_extension(self, message: dict[str, Any]) -> None:
        """Fire-and-forget message to the extension (e.g. TAKEOVER_START).

        Unlike :meth:`send_action` this expects no RESULT: takeover
        notifications must not block the loop waiting on a browser the
        operator is currently using. Dead sockets are dropped.
        """
        if not isinstance(message, dict):
            return
        for ws in list(self.extension_sockets):
            try:
                await ws.send_json(message)
            except Exception:
                self.drop_extension(ws)

    async def broadcast_control_state(self) -> None:
        """Broadcast the current monitoring/scheduling state to clients.

        Stream C (R-03): this method did not exist, yet
        continuous_monitoring_companion called it at three sites, each
        wrapped in try/except: pass — so creating/updating a watch
        never refreshed any client and the AttributeError was swallowed
        silently. It now broadcasts a CONTROL_STATE envelope with
        mission counts + the unread-alert count, so the workspace can
        refresh watch cards and badges without a reload. Best-effort:
        a DB failure must never break the broadcast.
        """
        payload: dict[str, Any] = {"missions": [], "unread_alerts": 0}
        try:
            from . import db

            db.init_db()
            with db.get_connection() as conn:
                rows = conn.execute(
                    "SELECT id, title, status, next_run_at FROM monitoring_missions"
                    " ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
                payload["missions"] = [dict(r) for r in rows]
                try:
                    payload["unread_alerts"] = int(conn.execute(
                        "SELECT COUNT(*) FROM monitoring_events WHERE acknowledged=0"
                    ).fetchone()[0])
                except Exception:
                    pass
        except Exception:
            pass
        envelope = {"type": "CONTROL_STATE", "payload": payload}
        for ws in list(self.client_sockets):
            if getattr(ws, "client_state", None) == WebSocketState.DISCONNECTED or getattr(ws, "application_state", None) == WebSocketState.DISCONNECTED:
                if ws in self.client_sockets:
                    self.client_sockets.remove(ws)
                continue
            try:
                await ws.send_json(envelope)
            except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError, OSError):
                if ws in self.client_sockets:
                    self.client_sockets.remove(ws)
            except Exception:
                if ws in self.client_sockets:
                    self.client_sockets.remove(ws)

    async def broadcast_progress(self, task: TaskRecord) -> None:
        from .privacy import scrub_persistent
        if task.state in TERMINAL_STATES:
            if task.terminal_emitted:
                return
            task.terminal_emitted = True

        payload = {
            "type": "PROGRESS",
            "taskId": task.task_id,
            "payload": {
                "taskId": task.task_id,
                "chatId": getattr(task, "chat_id", None),
                "instruction": scrub_persistent(task.instruction),
                "taskState": task.state,
                "stepsDone": task.steps_done,
                "message": scrub_persistent(task.message),
                "screenshot": task.screenshot,
                "plannerMs": task.planner_ms,
                "observeMs": task.observe_ms,
                "actMs": task.act_ms,
                "stepStatus": task.step_status,
                "stepResultOk": task.step_result_ok,
                # Task 11: per-step loop timings (durations + counts +
                # action types only).
                "timings": task.timings,
                "intent": task.intent,
                "sessionId": task.session_id,
                "primaryTabId": task.primary_tab_id,
                "childTabIds": task.child_tab_ids,
                # Task 4: the UI shows the takeover banner from this
                # field (kind/reason/url only — never a secret).
                "takeover": task.takeover,
                # Task 9: long-horizon / background flags and the
                # task's tab registry (tab ids + urls only).
                "longHorizon": task.long_horizon,
                "background": task.background,
                "tabs": task.tabs,
                # Task 14: routing decision (connector / browser /
                # webmcp tool / ucp checkout) — names only.
                "route": task.route,
                "isBrowserTask": task.intent != "NON_BROWSER" if task.intent else True,
            },
        }
        for ws in list(self.client_sockets):
            if getattr(ws, "client_state", None) == WebSocketState.DISCONNECTED or getattr(ws, "application_state", None) == WebSocketState.DISCONNECTED:
                if ws in self.client_sockets:
                    self.client_sockets.remove(ws)
                continue
            try:
                await ws.send_json(payload)
            except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError, OSError):
                if ws in self.client_sockets:
                    self.client_sockets.remove(ws)
            except Exception:
                if ws in self.client_sockets:
                    self.client_sockets.remove(ws)

    def resolve_action(self, action_id: str, payload: dict[str, Any]) -> None:
        slot = self._action_results.pop(action_id, None)
        if slot is not None and not slot.future.done():
            slot.future.set_result(payload)

    def abort_task_actions(self, task_id: str) -> None:
        """Fail every in-flight action for a cancelled task immediately.

        Without this, `send_action` kept waiting for the extension timeout,
        so a cancel during a long action did not reach the loop until the
        action finished. The browser may already be executing that one
        action; the loop still stops before the next one.
        """
        for action_id, slot in list(self._action_results.items()):
            if slot.task_id != task_id:
                continue
            self._action_results.pop(action_id, None)
            if not slot.future.done():
                slot.future.set_result({
                    "ok": False,
                    "error": {
                        "code": "CANCELLED",
                        "message": "task cancelled",
                        "recoverable": False,
                    },
                })


hub = Hub()
