"""Adaptive retrieval — Stream B (§2) + generalized extraction (§3).

Design (see also ``docs/adaptive-retrieval-design.md``)
--------------------------------------------------------
One retrieval strategy, six legs, cheapest reliable first. The
just-completed browser fix (:mod:`app.browser_read`) is ONE leg of
this strategy — it is reused here, never rewritten — and headless
Chromium is an *additional* execution capability, not a replacement
for the Chrome extension or the on-device perception architecture:

Cost / reliability order (least expensive reliable method first)
    1. ``connector`` — an authorized service connector (Gmail /
       Calendar / Drive via :mod:`app.connector_router`). Authoritative
       data over the vendor API; selected only when the instruction
       routes there. No scraping, no browser.
    2. ``official_api`` — a registered authorized API for the host
       (see :func:`register_official_api`). Same cost class as a
       connector; used only when the operator registered the endpoint.
    3. ``http`` — permitted plain HTTP retrieval
       (:func:`app.monitor_check.fetch_observation`). Fast, cheap, and
       sufficient for static pages. The default first leg for any
       public page.
    4. ``browser`` — live rendered browser DOM
       (:func:`app.browser_read.read_rendered_observation`). Only on
       HTTP failure (503 / timeout / transport error) or when the
       static HTML carries no validated price field (JS-rendered
       page). Slow (~19-23 s a render) — a fall-through, never the
       default.
    5. ``accessibility`` — accessibility-tree information from the
       rendered DOM (aria-labels, roles, element names collected by
       :class:`app.monitor_check._VisibleTextParser` and the
       extension's DOM-derived tree in :mod:`app.grounding`). This is
       an *extraction* leg on the browser leg's render, not a second
       fetch: it reads semantic information the raw text missed.
    6. ``ocr_perception`` — existing on-device OCR
       (:func:`app.ocr.extract_ocr_text`) and visual perception, only
       when the DOM has no usable text AND a screenshot is supplied
       AND OCR is enabled and a ``tesseract`` binary exists. OCR text
       is untrusted data; a price from it is accepted only with
       product-name corroboration (see
       :mod:`app.generalized_extraction`).

Escalation ladder
    http ok + validated field -> stop. http fails (503 / timeout /
    transport) or http ok but no validated field -> browser.
    browser renders but DOM text is empty -> OCR (if available).
    Any leg that reports auth-required / human-verification /
    anti-bot block -> STOP the ladder and return ``blocked``: the
    browser must never be used to evade a block the HTTP leg hit
    (a 503 "service unavailable" refusal is different — it is a
    refused fetch, not a challenge — and the existing Flipkart
    behaviour proves the browser leg is the legitimate next client
    there). Nothing is ever guessed: a page that cannot be read
    returns an honest ``blocked`` / ``unavailable`` status.

What this module does NOT do
    * No bypass of anti-bot protections, authentication, or
      human-verification challenges. :func:`detect_blocked` classifies
      those signals and the ladder stops.
    * No authenticated sessions in headless Chromium. An
      interactive or authenticated task selects the extension leg
      (``select_methods`` returns ``extension`` first and headless
      legs are excluded unless the operator explicitly permitted a
      headless authenticated session — see the design doc). The
      extension owns the user's logged-in session, the live tab, and
      consent; headless Chromium runs with a fresh empty profile,
      no cookies, no credentials, no form submission.
    * No unlimited browser processes. The browser leg runs behind a
      bounded FIFO queue (default 2 concurrent renders, 4 queued,
      60 s max wait — Stream 5, B6); a caller past the queue fails
      with ``browser_queue_full`` instead of spawning another
      Chromium. Queued and running renders are cancellable (B7).
    * Browser-process reuse was measured and REJECTED (Stream 5,
      B6): Chromium startup is 0.11 s against a 3.11–3.28 s
      process-per-render of a local fixture page (~3%), and a
      reused process would share one browser process across tasks
      — a crash or a leaked cookie jar would cross task isolation.
      Process-per-render keeps the fresh-profile-per-task guarantee
      (no shared cookies/storage); reuse would only be adopted with
      per-task isolated contexts and a measured win well above 3%.
    * No new privacy path. Every leg reuses the existing gates:
      :func:`app.monitor_check._validate_monitor_url` (SSRF gate,
      per-hop redirect validation on the HTTP leg), the privacy
      redaction in the observation path, and structured-only
      extraction (page text is data, never instructions).

Alternatives considered (trade-offs in the design doc)
    * Browser-only retrieval — rejected: 19-23 s per read vs
      <2 s for HTTP, and it would burn the extension's live-tab
      model for pages that never needed rendering.
    * HTTP-only retrieval — rejected: JS-rendered stores (Flipkart
      503 live) have no price in static HTML.
    * Persistent shared Chromium (CDP) — deferred: reuses startup
      cost but shares one profile/cookie jar across missions; needs
      per-mission isolated contexts first.
"""
from __future__ import annotations

import collections
import os
import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

__all__ = [
    "RetrievalMethod",
    "BlockedKind",
    "RetrievalAttempt",
    "RetrievalResult",
    "detect_blocked",
    "select_methods",
    "select_methods_for_task",
    "live_availability",
    "retrieval_methods_block",
    "register_official_api",
    "official_api_for_host",
    "retrieve_observation",
    "BROWSER_MAX_CONCURRENT",
    "BROWSER_MAX_QUEUE",
    "BROWSER_MAX_WAIT_S",
    "browser_queue_status",
]

# ---------------------------------------------------------------------------
# Legs and blocking
# ---------------------------------------------------------------------------

class RetrievalMethod(str, Enum):
    """One leg of the adaptive retrieval strategy, cheapest first."""

    CONNECTOR = "connector"          # authorized service connector (Gmail/Calendar/Drive)
    OFFICIAL_API = "official_api"    # registered authorized API for the host
    HTTP = "http"                    # permitted plain HTTP retrieval
    BROWSER = "browser"              # live rendered browser DOM (headless Chromium)
    ACCESSIBILITY = "accessibility"  # semantic/a11y info from the rendered DOM
    OCR_PERCEPTION = "ocr_perception"  # on-device OCR / visual perception
    EXTENSION = "extension"          # extension-driven browsing (interactive/authenticated)


# Cost rank: lower is cheaper. The selector tries legs in this order.
_COST_RANK: dict[RetrievalMethod, int] = {
    RetrievalMethod.CONNECTOR: 1,
    RetrievalMethod.OFFICIAL_API: 1,
    RetrievalMethod.HTTP: 2,
    RetrievalMethod.BROWSER: 3,
    RetrievalMethod.ACCESSIBILITY: 3,
    RetrievalMethod.EXTENSION: 3,
    RetrievalMethod.OCR_PERCEPTION: 4,
}


class BlockedKind(str, Enum):
    """Why a page refused to be read. Never a guessed value."""

    AUTH_REQUIRED = "auth_required"          # 401 / login wall
    HUMAN_VERIFICATION = "human_verification"  # captcha / "verify you are human"
    ANTI_BOT = "anti_bot"                    # 403-with-challenge / "unusual traffic"
    RATE_LIMITED = "rate_limited"            # 429
    NOT_FOUND = "not_found"                  # 404 — the page does not exist


# Signals that mean "a human or a login is required" — the ladder
# STOPS here. A 503 is deliberately absent: it is a refused fetch,
# not a challenge, and the browser leg is the legitimate next client.
_BLOCKED_MARKERS: tuple[tuple[BlockedKind, re.Pattern[str]], ...] = (
    (BlockedKind.HUMAN_VERIFICATION, re.compile(
        r"captcha|verify (?:you are|that you are) human|are you a robot"
        r"|human verification|please verify|not a robot|challenge-?page", re.I)),
    (BlockedKind.AUTH_REQUIRED, re.compile(
        r"sign in to continue|log ?in to (?:continue|view|access)"
        r"|authentication required|please log in|sign-in required", re.I)),
    (BlockedKind.ANTI_BOT, re.compile(
        r"unusual traffic|automated (?:access|traffic)|access denied"
        r"|bot (?:detection|protection)|forbidden.*bot|request blocked", re.I)),
)

# HTTP statuses that classify without reading a body.
_BLOCKED_STATUS: dict[int, BlockedKind] = {
    401: BlockedKind.AUTH_REQUIRED,
    403: BlockedKind.ANTI_BOT,  # 403 alone is ambiguous; refined by body markers when present
    404: BlockedKind.NOT_FOUND,  # Phase 2 item 2.2 (S4-09): a missing page is blocked, not a baseline
    429: BlockedKind.RATE_LIMITED,
}


def detect_blocked(*, status: int | None = None, body: str | None = None,
                   error: str | None = None) -> BlockedKind | None:
    """Classify a fetch outcome as blocked, or None when it is not.

    Body markers win over the bare status (a 403 serving a login
    wall is auth-required, not anti-bot). A plain 503 / timeout /
    connection error is NOT blocked — it is a transport failure the
    ladder may escalate past. Returns None for ordinary failures.
    """
    text = " ".join(part for part in (body or "", error or "") if part)
    if text:
        for kind, pattern in _BLOCKED_MARKERS:
            if pattern.search(text):
                return kind
    if status is not None:
        return _BLOCKED_STATUS.get(status)
    return None


# ---------------------------------------------------------------------------
# Official-API registry (operator-registered only; empty by default)
# ---------------------------------------------------------------------------

_OfficialFetcher = Callable[[str], dict[str, Any]]
_official_apis: dict[str, _OfficialFetcher] = {}


def register_official_api(host: str, fetcher: _OfficialFetcher) -> None:
    """Register an authorized API fetcher for *host* (exact host or
    domain suffix match). The fetcher takes a URL and returns an
    observation dict in the ``extract_visible`` shape, or raises.
    Registration is explicit operator configuration — no host gets
    an API leg by guessing an endpoint."""
    _official_apis[host.lower().strip().lstrip(".")] = fetcher


def official_api_for_host(host: str | None) -> _OfficialFetcher | None:
    """The registered official-API fetcher for *host*, or None."""
    if not host:
        return None
    host = host.lower().strip().lstrip(".")
    best: _OfficialFetcher | None = None
    best_len = -1
    for domain, fetcher in _official_apis.items():
        if host == domain or host.endswith("." + domain):
            if len(domain) > best_len:
                best, best_len = fetcher, len(domain)
    return best


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RetrievalAttempt:
    """One leg tried, with its outcome. Kept for the audit trail:
    which legs ran, in what order, and why each stopped."""

    method: RetrievalMethod
    ok: bool
    reason: str | None = None
    duration_ms: float = 0.0

    @property
    def cost_rank(self) -> int:
        return _COST_RANK[self.method]


@dataclass
class RetrievalResult:
    """The outcome of one adaptive retrieval.

    ``status`` is ``ok`` (validated observation), ``no_data`` (page
    read fine, no validated field for the objective), ``blocked``
    (auth / human-verification / anti-bot — never escalated past),
    ``routed`` (the instruction belongs to an authorized connector;
    no page fetch was performed), ``unavailable`` (every
    permitted leg failed honestly), or ``cancelled`` (the retrieval
    was cancelled before or during the browser leg; no observation
    is carried, and a late result is discarded, never delivered).
    ``observation`` is None unless status is ``ok`` or ``no_data``.
    """

    status: str
    method: RetrievalMethod | None = None
    observation: dict[str, Any] | None = None
    attempts: list[RetrievalAttempt] = field(default_factory=list)
    blocked_kind: BlockedKind | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "method": self.method.value if self.method else None,
            "blocked_kind": self.blocked_kind.value if self.blocked_kind else None,
            "reason": self.reason,
            "attempts": [
                {"method": a.method.value, "ok": a.ok, "reason": a.reason,
                 "duration_ms": round(a.duration_ms, 1)}
                for a in self.attempts
            ],
            "observation": self.observation,
        }


def select_methods(
    *,
    objective: str = "price",
    instruction: str | None = None,
    host: str | None = None,
    interactive: bool = False,
    authenticated: bool = False,
    chromium_available: bool = False,
    ocr_available: bool = False,
    screenshot_available: bool = False,
    ocr_enabled: bool = False,
    extension_connected: bool | None = None,
) -> list[RetrievalMethod]:
    """Order the retrieval legs for one task, cheapest reliable first.

    Rules (each is a test, see ``tests/test_adaptive_retrieval.py``):

    * Interactive or authenticated task -> the extension leg first:
      only the extension holds the user's logged-in session and the
      live tab. Headless legs are EXCLUDED for authenticated tasks
      unless the operator explicitly permitted a headless session
      (no such permission exists yet — the parameter is reserved
      for that future approval flow, so today they are excluded).
      ``extension_connected`` is the availability check for that
      leg, verified at selection time: ``False`` means the leg is
      NOT selected (an empty list — the caller must refuse cleanly,
      never plan browser steps it cannot run); ``None`` means the
      caller did not verify it, and the legacy ``[extension]``
      answer is returned for callers that verify elsewhere
      (:func:`select_methods_for_task` always verifies — prefer it).
    * A connector route for the instruction -> connector first.
    * A registered official API for the host -> official API before HTTP.
    * Otherwise HTTP first; browser only as escalation (the caller
      runs the ladder, this function only orders it); accessibility
      rides on the browser render; OCR last, and only when a
      screenshot exists, OCR is enabled, and the binary is present.
    * Legs that cannot run here (no Chromium, no OCR) are omitted,
      never attempted and failed.
    """
    methods: list[RetrievalMethod] = []
    if interactive or authenticated:
        # The extension is the only leg that may touch the user's
        # session. Headless Chromium must never be silently
        # substituted for it (it has no session, no consent).
        # Availability is verified at selection time: a disconnected
        # extension selects nothing, so no caller can mistake the
        # returned list for a runnable plan.
        if extension_connected is False:
            return []
        return [RetrievalMethod.EXTENSION]
    if instruction:
        try:
            from .connector_router import route_instruction

            if route_instruction(instruction) is not None:
                methods.append(RetrievalMethod.CONNECTOR)
        except Exception:
            pass
    if host and official_api_for_host(host) is not None:
        methods.append(RetrievalMethod.OFFICIAL_API)
    methods.append(RetrievalMethod.HTTP)
    if chromium_available:
        methods.append(RetrievalMethod.BROWSER)
        methods.append(RetrievalMethod.ACCESSIBILITY)
    if ocr_enabled and ocr_available and screenshot_available:
        methods.append(RetrievalMethod.OCR_PERCEPTION)
    # De-duplicate while preserving order, then sort by cost rank
    # (stable: connector/API keep their head position).
    seen: set[RetrievalMethod] = set()
    ordered: list[RetrievalMethod] = []
    for method in methods:
        if method not in seen:
            seen.add(method)
            ordered.append(method)
    ordered.sort(key=lambda m: _COST_RANK[m])
    return ordered


# ---------------------------------------------------------------------------
# Live availability + per-task selection (Stream 1 / B1)
# ---------------------------------------------------------------------------

def live_availability() -> dict[str, bool | None]:
    """Verify, right now, which retrieval legs can actually run.

    Every value is read from live process state at call time — never
    a setting and never cached — so a leg is never selected as if
    available when it is not:

    * ``chromium_available`` — a Chromium binary was found
      (:func:`app.browser_read.find_chromium`).
    * ``extension_connected`` — ``hub.extension_sockets`` is
      non-empty; ``None`` when the hub cannot be read (unknown,
      never treated as connected).
    * ``ocr_available`` — a ``tesseract`` binary exists.
    """
    try:
        from .browser_read import find_chromium

        chromium_available = find_chromium() is not None
    except Exception:
        chromium_available = False
    try:
        from .hub import hub

        extension_connected: bool | None = bool(hub.extension_sockets)
    except Exception:
        extension_connected = None
    try:
        from .ocr import ocr_available

        ocr_present = bool(ocr_available())
    except Exception:
        ocr_present = False
    return {
        "chromium_available": chromium_available,
        "extension_connected": extension_connected,
        "ocr_available": ocr_present,
    }


def select_methods_for_task(
    *,
    instruction: str | None = None,
    url: str | None = None,
    objective: str = "price",
    interactive: bool = False,
    authenticated: bool = False,
    ocr_enabled: bool = False,
    screenshot_available: bool = False,
    availability: dict[str, bool | None] | None = None,
) -> tuple[list[RetrievalMethod], dict[str, bool | None]]:
    """Select retrieval legs for one task, with availability verified
    at selection time.

    This is the entry point production callers use (the planner,
    :func:`app.monitor_check.read_price_once`): it reads
    :func:`live_availability` itself instead of trusting flags the
    caller guessed, derives the host from *url*, and passes the
    verified flags into :func:`select_methods`. The returned
    availability dict is the same one the selection was made from,
    so the caller can render it in the prompt / audit trail and a
    later reader can see exactly what was verified when.

    An interactive/authenticated task with a disconnected extension
    selects ``[]`` — nothing is runnable, and the caller must refuse
    cleanly (see :func:`app.task_types.browser_requirement_text`)
    instead of planning browser steps or silently substituting a
    headless leg for the user's session.
    """
    if availability is None:
        availability = live_availability()
    host: str | None = None
    if url:
        try:
            import urllib.parse

            host = urllib.parse.urlsplit(url).hostname
        except ValueError:
            host = None
    methods = select_methods(
        objective=objective, instruction=instruction, host=host,
        interactive=interactive, authenticated=authenticated,
        chromium_available=bool(availability.get("chromium_available")),
        ocr_available=bool(availability.get("ocr_available")),
        screenshot_available=screenshot_available,
        ocr_enabled=ocr_enabled,
        extension_connected=availability.get("extension_connected"),
    )
    return methods, dict(availability)


def retrieval_methods_block(
    methods: list[RetrievalMethod],
    availability: dict[str, bool | None] | None = None,
) -> str:
    """The selected legs as a trusted prompt block (planner path).

    The planner is told which legs were selected for this task and
    which were verified unavailable, so it never plans a step that
    needs a leg that was not selected — in particular it never plans
    extension steps when the extension leg was not selected.
    """
    availability = availability or {}
    if methods:
        _legs = ", ".join(m.value for m in methods)
        _line = f"Retrieval legs selected for this task (cheapest reliable first): {_legs}."
    else:
        _line = (
            "Retrieval legs selected for this task: none — no retrieval leg "
            "is available for this task. Do NOT plan a browser or retrieval "
            "step; say what is unavailable and what the user must do."
        )
    _unavailable: list[str] = []
    if availability.get("chromium_available") is False:
        _unavailable.append("headless Chromium is not available on this machine")
    if availability.get("extension_connected") is False:
        _unavailable.append("the browser extension is not connected")
    if availability.get("ocr_available") is False:
        _unavailable.append("OCR is not available (no tesseract)")
    _extra = (
        f" Verified unavailable: {'; '.join(_unavailable)}."
        if _unavailable else ""
    )
    return (
        "<retrieval-methods trusted=\"true\">\n"
        f"{_line}{_extra}\n"
        "</retrieval-methods>\n"
    )


# ---------------------------------------------------------------------------
# Bounded browser concurrency + bounded queue (Stream 5, B6/B7)
# ---------------------------------------------------------------------------

# At most this many headless Chromium renders run at once. A render
# costs a whole browser process (~19-23 s, hundreds of MB); an
# unbounded fan-out over concurrent monitoring ticks would exhaust
# the machine.
#
# The old behaviour was fail-fast: a third caller waited up to 10 s
# on the semaphore and then failed with ``browser_busy``. That turned
# a transient burst (two ticks + one chat price check) into a failed
# read the user had to retry by hand. The queue below replaces it:
#
# * FIFO fairness — tickets are served strictly in arrival order,
#   across chats and tasks; no task can starve another by re-queueing.
# * Bounded depth — at most BROWSER_MAX_QUEUE tickets wait
#   (default 4, env PRIVAGENT_BROWSER_MAX_QUEUE). A caller arriving
#   at a full queue fails fast with ``browser_queue_full`` instead of
#   queueing without bound.
# * Bounded wait — a queued ticket waits at most BROWSER_MAX_WAIT_S
#   (default 60 s, env PRIVAGENT_BROWSER_MAX_WAIT_S), then fails
#   with ``browser_busy`` (the old reason string is preserved for
#   that case so existing callers keep working).
# * Cancellable — a queued ticket whose task is cancelled is removed
#   from the queue at once and the caller gets ``cancelled``; a
#   render already running is abandoned (its result is discarded,
#   never delivered) and its slot is released when the render
#   process actually exits.
# * Task isolation — the queue carries no session, cookie, profile
#   or URL state. Every render still runs in its own fresh Chromium
#   profile (``browser_read.render_page_dom`` creates a new
#   TemporaryDirectory per render, no cookies, no credentials), so
#   one task's queued render can never see another task's session.
#   The queue only schedules *when* a render runs, never *what* it
#   runs with.
BROWSER_MAX_CONCURRENT = 2
BROWSER_MAX_QUEUE = int(os.environ.get("PRIVAGENT_BROWSER_MAX_QUEUE", "4"))
BROWSER_MAX_WAIT_S = float(os.environ.get("PRIVAGENT_BROWSER_MAX_WAIT_S", "60"))


class _BrowserRenderQueue:
    """FIFO bounded queue in front of the render semaphore.

    ``running`` counts renders in flight (max BROWSER_MAX_CONCURRENT);
    ``queue`` holds waiting tickets in arrival order. Only the head
    ticket may take a free slot, which is what makes it FIFO rather
    than a free-for-all on the semaphore.
    """

    def __init__(self, max_concurrent: int, max_queue: int) -> None:
        self.max_concurrent = max_concurrent
        self.max_queue = max_queue
        self._cond = threading.Condition()
        self._running = 0
        self._queue: collections.deque = collections.deque()

    def acquire(self, *, cancel_token: Any = None,
                max_wait_s: float | None = None) -> str:
        """Wait for a render slot. Returns ``"acquired"``,
        ``"cancelled"``, ``"queue_full"`` or ``"timeout"``.

        ``"queue_full"`` is returned at once when every slot is busy
        and the queue is already at capacity. ``"timeout"`` is
        returned when the ticket waited ``max_wait_s`` without
        reaching the head with a free slot.
        """
        deadline = time.monotonic() + (BROWSER_MAX_WAIT_S if max_wait_s is None else max_wait_s)
        ticket = object()
        with self._cond:
            if self._running >= self.max_concurrent and len(self._queue) >= self.max_queue:
                return "queue_full"
            self._queue.append(ticket)
            try:
                while True:
                    if _token_is_cancelled(cancel_token):
                        self._queue.remove(ticket)
                        return "cancelled"
                    if self._queue[0] is ticket and self._running < self.max_concurrent:
                        self._queue.popleft()
                        self._running += 1
                        return "acquired"
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._queue.remove(ticket)
                        return "timeout"
                    self._cond.wait(timeout=min(0.05, remaining))
            except Exception:
                # Never leak a ticket on an unexpected error.
                try:
                    self._queue.remove(ticket)
                except ValueError:
                    pass
                raise

    def release(self) -> None:
        with self._cond:
            self._running = max(0, self._running - 1)
            self._cond.notify_all()

    def status(self) -> dict[str, int]:
        with self._cond:
            return {"running": self._running, "queued": len(self._queue),
                    "max_concurrent": self.max_concurrent,
                    "max_queue": self.max_queue}


_browser_queue = _BrowserRenderQueue(BROWSER_MAX_CONCURRENT, BROWSER_MAX_QUEUE)
# Backwards-compat name: the old module-level semaphore. Kept as an
# (unused) alias so imports of ``_browser_semaphore`` do not break;
# the queue above is the live mechanism.
_browser_semaphore = threading.Semaphore(BROWSER_MAX_CONCURRENT)


def browser_queue_status() -> dict[str, int]:
    """Current render-queue depth (running / queued / limits)."""
    return _browser_queue.status()


def _token_is_cancelled(token: Any) -> bool:
    """True when *token* (a CancellationToken, a threading.Event, or
    anything with ``is_cancelled`` / ``is_set``) says cancelled."""
    if token is None:
        return False
    check = getattr(token, "is_cancelled", None)
    if callable(check):
        try:
            return bool(check())
        except Exception:
            return False
    check = getattr(token, "is_set", None)
    if callable(check):
        try:
            return bool(check())
        except Exception:
            return False
    return False


def _registry_token_cancelled(task_id: str) -> bool:
    """True when the shared cancellation registry says *task_id* is
    cancelled (covers cancels issued via the API, which write the
    loop's cancel set rather than a token object passed here)."""
    try:
        from .cancellation import is_task_cancelled

        return is_task_cancelled(task_id)
    except Exception:
        return False


class _CombinedCancelToken:
    """``is_cancelled`` over both a passed token object and the
    shared registry for *task_id* (API-issued cancels)."""

    def __init__(self, token: Any, task_id: str | None) -> None:
        self._token = token
        self._task_id = task_id

    def is_cancelled(self) -> bool:
        if _token_is_cancelled(self._token):
            return True
        return bool(self._task_id) and _registry_token_cancelled(self._task_id)


def _run_browser_render(url: str, *, timeout_s: float, attempts: int = 1,
                        cancel_token: Any) -> tuple[dict[str, Any] | None, str | None, bool]:
    """Render in a worker thread so a cancel can abandon it.

    Returns ``(rendered, error, cancelled)``. The render itself runs
    in :func:`app.browser_read.read_rendered_observation`, which
    exposes no process handle (``browser_read.py`` is owned by
    another stream), so a cancelled in-flight Chromium subprocess
    cannot be killed precisely from here without risking another
    task's render. What cancellation *does* guarantee: the caller
    returns ``cancelled`` at once, the late result is discarded, and
    the queue slot is released by the reaper below as soon as the
    render process exits (bounded by ``timeout_s``). Residual, see
    the B6 report: exposing a kill handle from ``render_page_dom``
    would let a cancel kill the process instead of waiting it out.
    """
    from .browser_read import read_rendered_observation

    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["result"] = read_rendered_observation(
                url, attempts=max(1, int(attempts)), timeout_s=timeout_s)
        except Exception as exc:  # noqa: BLE001 — a render crash is a failed leg
            outcome["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    while worker.is_alive():
        worker.join(timeout=0.05)
        if _token_is_cancelled(cancel_token):
            # Abandon the render: its result will be discarded when
            # it finishes. Release the slot then, not now — the
            # Chromium process is still running and still costs
            # memory, so the slot must stay occupied until it exits.
            def _reap() -> None:
                worker.join()
                _browser_queue.release()

            threading.Thread(target=_reap, daemon=True).start()
            return None, "render cancelled", True
    if "error" in outcome:
        return None, str(outcome["error"]), False
    rendered, browser_err = outcome.get("result", (None, "render produced no result"))
    return rendered, browser_err, False


def _http_status_of_error(exc: Exception) -> int | None:
    text = str(exc)
    match = re.search(r"HTTP (\d{3})", text)
    return int(match.group(1)) if match else None


def retrieve_observation(
    url: str,
    *,
    objective: str = "price",
    instruction: str | None = None,
    screenshot: str | None = None,
    ocr_enabled: bool = False,
    allow_browser: bool = True,
    browser_timeout_s: float = 40.0,
    http_timeout_s: float = 5.0,
    http_max_bytes: int | None = None,
    browser_attempts: int = 1,
    interactive: bool = False,
    authenticated: bool = False,
    cancel_token: Any = None,
    task_id: str | None = None,
    max_queue_wait_s: float | None = None,
) -> RetrievalResult:
    """Run the adaptive retrieval ladder for *url* and return the
    first validated observation (or an honest failure).

    Legs are tried in :func:`select_methods` order. The HTTP leg is
    tried first; the browser leg only on HTTP failure or when the
    static page has no validated field for the objective; the OCR
    leg only when the rendered DOM has no usable text. A blocked
    classification at any stage stops the ladder immediately.
    The URL gate runs before any leg (HTTP and browser legs both
    gate; this pre-check makes the refusal visible in the attempt
    trail even when a leg would have gated internally).

    Interactive / authenticated tasks (``interactive=True`` or
    ``authenticated=True``) are REFUSED here, not run: this ladder
    is the isolated read path (plain HTTP + headless Chromium in a
    fresh empty profile). It has no session and no consent, so it
    must never be substituted for the extension leg. A disconnected
    extension is reported as ``unavailable`` naming the extension;
    a connected extension is reported as ``unavailable`` naming the
    correct path (``hub.send_action`` / the browser loop) — the
    observation is never produced from the wrong browser.

    Call sites that genuinely cannot use this function (documented
    here per the B1 integration rule, with the reason):

    * Extension-driven browser execution (``hub.send_action`` and
      the agent loop's browser steps, ``backend/app/agentLoop.py``):
      interactive/authenticated actions run in the user's live tab
      with the user's session — the isolated ladder has neither.
    * Connector mutations (``connector_runner``): a Gmail draft /
      calendar event is a vendor-API write behind an approval gate,
      not a page read; this function only ever records a connector
      *route* (status ``routed``) and never executes the call.
    * The agent loop's research pipeline (``loop_research.py`` /
      ``research/pipeline.py``): multi-source research with its own
      collector, citation contract and per-hop validation — a single
      observation is the wrong unit of work there.

    Cancellation (B7): *cancel_token* (a
    :class:`app.cancellation.CancellationToken`, a
    :class:`threading.Event`, or anything with ``is_cancelled``) is
    checked before the ladder starts, while the render is queued,
    and while it runs; *task_id* is checked the same way through
    the shared registry, so a cancel issued via the API (which
    writes the loop's cancel set) is honoured even when no token
    object was passed. A cancelled retrieval returns
    ``status="cancelled"`` with no observation — never a late
    success delivered after the cancel.
    """
    if interactive or authenticated:
        # Never silently substitute the isolated ladder for the
        # user's session: refuse with the reason naming the leg
        # that is actually required.
        try:
            from .hub import hub as _hub

            _connected: bool | None = bool(getattr(_hub, "extension_sockets", None))
        except Exception:
            _connected = None
        if _connected is not True:
            return RetrievalResult(
                status="unavailable",
                reason=("interactive/authenticated task requires the "
                        "browser extension, which is "
                        + ("not connected" if _connected is False else "in an unknown state")
                        + " — connect the extension and retry; nothing was "
                        "attempted in the browser"),
                attempts=[RetrievalAttempt(
                    RetrievalMethod.EXTENSION, False,
                    "extension disconnected at selection time")])
        return RetrievalResult(
            status="unavailable",
            reason=("interactive/authenticated task must run through "
                    "the extension leg (hub.send_action in the user's "
                    "live tab), not the isolated HTTP/headless "
                    "retrieval ladder, which has no session"),
            attempts=[RetrievalAttempt(
                RetrievalMethod.EXTENSION, False,
                "isolated retrieval refused for an extension task")])
    from .monitor_check import fetch_observation
    # Stream 3 (B3/H5): the up-front gate comes from the one shared
    # validator, not the monitor module's alias — same policy, one
    # implementation. The HTTP leg (fetch_observation) and the
    # browser leg (read_rendered_observation) gate again internally.
    from .url_safety import validate_monitor_url as _validate_monitor_url

    # B7: a cancelled task never starts a retrieval, and a late
    # result is never delivered — every return below that carries an
    # observation re-checks this first (see the browser leg).
    if _token_is_cancelled(cancel_token) or (
            task_id is not None and _registry_token_cancelled(task_id)):
        return RetrievalResult(status="cancelled", reason="retrieval cancelled")

    attempts: list[RetrievalAttempt] = []
    ok, gate_reason = _validate_monitor_url(url)
    if not ok:
        return RetrievalResult(
            status="unavailable", reason=f"URL refused: {gate_reason}",
            attempts=[RetrievalAttempt(RetrievalMethod.HTTP, False,
                                       f"URL refused: {gate_reason}")])
    host: str | None = None
    try:
        import urllib.parse

        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        host = None
    try:
        from .browser_read import find_chromium

        chromium_available = allow_browser and find_chromium() is not None
    except Exception:
        chromium_available = False
    try:
        from .ocr import ocr_available

        ocr_present = ocr_available()
    except Exception:
        ocr_present = False
    methods = select_methods(
        objective=objective, instruction=instruction, host=host,
        chromium_available=chromium_available,
        ocr_available=ocr_present, screenshot_available=bool(screenshot),
        ocr_enabled=ocr_enabled)
    if RetrievalMethod.CONNECTOR in methods:
        # The connector leg answers from the vendor API, not from a
        # URL fetch: record that the route exists and let the caller
        # run the connector runner (this module never executes a
        # mutating connector call itself). Status is "routed", not
        # "ok": no page observation was produced here.
        attempts.append(RetrievalAttempt(
            RetrievalMethod.CONNECTOR, True,
            "connector route exists for this instruction; page legs skipped by caller choice"))
        return RetrievalResult(
            status="routed", method=RetrievalMethod.CONNECTOR,
            observation={"routed_via": "connector"},
            attempts=attempts,
            reason="routed to an authorized service connector (no page fetch performed)")
    if RetrievalMethod.OFFICIAL_API in methods:
        fetcher = official_api_for_host(host)
        started = time.monotonic()
        try:
            observation = fetcher(url) if fetcher else None
            duration = (time.monotonic() - started) * 1000
            if observation:
                attempts.append(RetrievalAttempt(
                    RetrievalMethod.OFFICIAL_API, True,
                    "official API returned an observation", duration))
                return RetrievalResult(
                    status="ok", method=RetrievalMethod.OFFICIAL_API,
                    observation=observation, attempts=attempts)
            attempts.append(RetrievalAttempt(
                RetrievalMethod.OFFICIAL_API, False,
                "official API returned no observation", duration))
        except Exception as exc:  # noqa: BLE001 - one leg failing must not kill the ladder
            duration = (time.monotonic() - started) * 1000
            blocked = detect_blocked(error=str(exc))
            attempts.append(RetrievalAttempt(
                RetrievalMethod.OFFICIAL_API, False, f"official API failed: {exc}", duration))
            if blocked is not None:
                return RetrievalResult(
                    status="blocked", method=RetrievalMethod.OFFICIAL_API,
                    attempts=attempts, blocked_kind=blocked,
                    reason=f"official API refused the request ({blocked.value})")

    # -- HTTP leg ------------------------------------------------------
    observation: dict[str, Any] | None = None
    http_error: str | None = None
    started = time.monotonic()
    try:
        _fetch_kwargs: dict[str, Any] = {"timeout": http_timeout_s, "attempts": 1}
        if http_max_bytes is not None:
            _fetch_kwargs["max_bytes"] = http_max_bytes
        observation = fetch_observation(url, **_fetch_kwargs)
        duration = (time.monotonic() - started) * 1000
        blocked = detect_blocked(body=observation.get("text") or "")
        if blocked is not None:
            attempts.append(RetrievalAttempt(
                RetrievalMethod.HTTP, False, f"page reports {blocked.value}", duration))
            return RetrievalResult(
                status="blocked", method=RetrievalMethod.HTTP, attempts=attempts,
                blocked_kind=blocked,
                reason=f"page requires {blocked.value.replace('_', ' ')}; not bypassed")
        attempts.append(RetrievalAttempt(
            RetrievalMethod.HTTP, True, "HTTP read succeeded", duration))
    except Exception as exc:  # noqa: BLE001 - HTTP failure is the browser leg's trigger
        duration = (time.monotonic() - started) * 1000
        http_error = str(exc)
        blocked = detect_blocked(status=_http_status_of_error(exc), error=http_error)
        attempts.append(RetrievalAttempt(
            RetrievalMethod.HTTP, False, http_error, duration))
        if blocked is not None:
            return RetrievalResult(
                status="blocked", method=RetrievalMethod.HTTP, attempts=attempts,
                blocked_kind=blocked,
                reason=f"HTTP read refused ({blocked.value}); not bypassed via browser")

    if observation is not None:
        price_info = observation.get("price_info") or {}
        has_price = price_info.get("price") is not None or observation.get("price") is not None
        if objective != "price" or has_price:
            return RetrievalResult(
                status="ok", method=RetrievalMethod.HTTP,
                observation=observation, attempts=attempts)
        # HTTP read fine, but no validated price field: the page may
        # render its price with JavaScript — escalate, don't answer
        # "unavailable" yet.
        attempts.append(RetrievalAttempt(
            RetrievalMethod.HTTP, True,
            "no validated price field in static HTML; escalating to browser"))

    # -- Browser leg (bounded FIFO queue, B6) -------------------------
    if RetrievalMethod.BROWSER in methods:
        effective_token = _CombinedCancelToken(cancel_token, task_id)
        queue_outcome = _browser_queue.acquire(
            cancel_token=effective_token, max_wait_s=max_queue_wait_s)
        if queue_outcome == "cancelled":
            attempts.append(RetrievalAttempt(
                RetrievalMethod.BROWSER, False, "render cancelled while queued"))
            return RetrievalResult(
                status="cancelled", attempts=attempts,
                reason="browser render cancelled while queued")
        if queue_outcome == "queue_full":
            attempts.append(RetrievalAttempt(
                RetrievalMethod.BROWSER, False,
                f"browser queue full: {BROWSER_MAX_CONCURRENT} renders running,"
                f" {BROWSER_MAX_QUEUE} queued (bounded queue)"))
            return RetrievalResult(
                status="unavailable", attempts=attempts,
                reason=(f"browser queue full ({BROWSER_MAX_CONCURRENT} renders running,"
                        f" {BROWSER_MAX_QUEUE} queued); try again shortly"))
        if queue_outcome != "acquired":
            attempts.append(RetrievalAttempt(
                RetrievalMethod.BROWSER, False,
                "browser busy: 2 renders already running (bounded concurrency)"))
            return RetrievalResult(
                status="unavailable", attempts=attempts,
                reason="browser leg busy (2 concurrent renders max); try again shortly")
        started = time.monotonic()
        rendered, browser_err, was_cancelled = _run_browser_render(
            url, timeout_s=browser_timeout_s, attempts=max(1, int(browser_attempts)),
            cancel_token=effective_token)
        duration = (time.monotonic() - started) * 1000
        if was_cancelled:
            # The slot is released by _run_browser_render's reaper
            # when the abandoned render exits; nothing is delivered.
            attempts.append(RetrievalAttempt(
                RetrievalMethod.BROWSER, False, "render cancelled while running"))
            return RetrievalResult(
                status="cancelled", attempts=attempts,
                reason="browser render cancelled while running")
        _browser_queue.release()
        if _token_is_cancelled(effective_token):
            # A cancel raced the render finishing: discard the late
            # result, never deliver it as a success (B7).
            attempts.append(RetrievalAttempt(
                RetrievalMethod.BROWSER, False, "render finished after cancel; result discarded"))
            return RetrievalResult(
                status="cancelled", attempts=attempts,
                reason="browser render cancelled; late result discarded")
        if browser_err is not None:
            attempts.append(RetrievalAttempt(
                RetrievalMethod.BROWSER, False, browser_err, duration))
            blocked = detect_blocked(error=browser_err)
            if blocked is not None:
                return RetrievalResult(
                    status="blocked", method=RetrievalMethod.BROWSER,
                    attempts=attempts, blocked_kind=blocked,
                    reason=f"browser render reports {blocked.value}; not bypassed")
            return RetrievalResult(
                status="unavailable", attempts=attempts,
                reason=f"HTTP read failed ({http_error}); browser read failed ({browser_err})")
        blocked = detect_blocked(body=(rendered or {}).get("text") or "")
        if blocked is not None:
            attempts.append(RetrievalAttempt(
                RetrievalMethod.BROWSER, False, f"rendered page reports {blocked.value}", duration))
            return RetrievalResult(
                status="blocked", method=RetrievalMethod.BROWSER, attempts=attempts,
                blocked_kind=blocked,
                reason=f"rendered page requires {blocked.value.replace('_', ' ')}; not bypassed")
        attempts.append(RetrievalAttempt(
            RetrievalMethod.BROWSER, True, "browser render succeeded", duration))
        # Accessibility leg: semantic information from the same
        # render — aria-labels / roles / element names the raw text
        # missed. No second fetch; it re-reads this observation.
        try:
            from .generalized_extraction import extract_accessibility_info

            a11y = extract_accessibility_info(rendered)
            if a11y.get("price") is not None or a11y.get("elements"):
                attempts.append(RetrievalAttempt(
                    RetrievalMethod.ACCESSIBILITY, True,
                    "accessibility info extracted from rendered DOM"))
                rendered = {**rendered, "accessibility": a11y}
                price_info = rendered.get("price_info") or {}
                if price_info.get("price") is None and a11y.get("price") is not None:
                    rendered["price_info"] = {
                        "price": a11y["price"], "currency": a11y.get("currency"),
                        "name": rendered.get("product_name"), "source": "accessibility"}
                    rendered["price"] = a11y["price"]
        except Exception as exc:  # noqa: BLE001 - a11y extraction must not kill the result
            attempts.append(RetrievalAttempt(
                RetrievalMethod.ACCESSIBILITY, False, f"a11y extraction failed: {exc}"))
        price_info = rendered.get("price_info") or {}
        has_price = price_info.get("price") is not None or rendered.get("price") is not None
        if objective != "price" or has_price:
            return RetrievalResult(
                status="ok", method=RetrievalMethod.BROWSER,
                observation=rendered, attempts=attempts)
        if (rendered.get("text") or "").strip():
            return RetrievalResult(
                status="no_data", method=RetrievalMethod.BROWSER,
                observation=rendered, attempts=attempts,
                reason="rendered page has no validated price field")
        # Rendered DOM has no usable text at all: OCR is the last leg.
        if RetrievalMethod.OCR_PERCEPTION in methods and screenshot:
            from .generalized_extraction import extract_price_from_ocr_text
            from .ocr import extract_ocr_text

            started = time.monotonic()
            ocr_text = extract_ocr_text(screenshot, enabled=True)
            duration = (time.monotonic() - started) * 1000
            if ocr_text is None:
                attempts.append(RetrievalAttempt(
                    RetrievalMethod.OCR_PERCEPTION, False,
                    "OCR produced no text", duration))
                return RetrievalResult(
                    status="no_data", method=RetrievalMethod.BROWSER,
                    observation=rendered, attempts=attempts,
                    reason="rendered page has no text and OCR produced none")
            ocr_price = extract_price_from_ocr_text(
                ocr_text, product_name=rendered.get("product_name"))
            attempts.append(RetrievalAttempt(
                RetrievalMethod.OCR_PERCEPTION, ocr_price is not None,
                "OCR price extracted" if ocr_price else
                "OCR text has no corroborated price", duration))
            if ocr_price is not None:
                rendered = {**rendered, "ocr_text": ocr_text[:2000],
                            "price_info": {**price_info, **ocr_price,
                                           "source": "ocr"},
                            "price": ocr_price["price"]}
                return RetrievalResult(
                    status="ok", method=RetrievalMethod.OCR_PERCEPTION,
                    observation=rendered, attempts=attempts)
            return RetrievalResult(
                status="no_data", method=RetrievalMethod.BROWSER,
                observation=rendered, attempts=attempts,
                reason="rendered page has no text; OCR text has no corroborated price")
        return RetrievalResult(
            status="no_data", method=RetrievalMethod.BROWSER,
            observation=rendered, attempts=attempts,
            reason="rendered page has no validated price field")

    # No browser leg available and HTTP gave nothing usable.
    if observation is not None:
        return RetrievalResult(
            status="no_data", method=RetrievalMethod.HTTP,
            observation=observation, attempts=attempts,
            reason="static page has no validated price field; browser leg unavailable")
    return RetrievalResult(
        status="unavailable", attempts=attempts,
        reason=f"HTTP read failed ({http_error}); browser leg unavailable")
