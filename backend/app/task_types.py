"""Task-type taxonomy, routing table and output contracts (Stream C).

Why this module exists: monitoring objectives were routed into research
missions that produced PPTX files, because there was no single place
that decided what kind of task an instruction *is*. The objective
builder (`objective.py`), the legacy intent router (`intent_router.py`)
and the scheduler (`scheduler.py::_run_price_job_direct`) each
re-derived a type from raw text, with different rules, at different
times — creation vs execution — so the same wording could be a monitor
at creation and a research mission at execution (see
``docs/stream-c-task-routing-design.md`` §1 for the file:line evidence).

This module is the one routing table. It is stdlib-only and imports
nothing from ``app`` so it can be imported by the scheduler, the
monitoring loop, the research pipeline and tests without creating an
import cycle, and so the forthcoming 25-finding work can change the
provider / auth / classifier layers without touching routing.

Rules enforced here (and only here):

* A task type is decided from the *structured objective*
  (``primary_intent``), never by re-matching keywords in raw text.
* A monitoring / observation task returns a structured observation,
  a verification status, a condition evaluation and a notification
  decision. It never produces an artifact, a watch, or a job.
* A research task produces research results (sources + claims +
  synthesis). It produces an artifact only when one was explicitly
  requested (see :func:`artifact_explicitly_requested`).
* An artifact task produces an artifact only when one was explicitly
  requested.
* Background execution never touches the user's live browser tab:
  monitoring ticks use the isolated observation path (plain HTTP,
  then headless Chromium in a fresh profile) and never the extension.
  When the browser a leg needs is unavailable, the result is an
  honest ``browser_disconnected`` status — never a fabricated
  observation.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional
from urllib.parse import parse_qsl, urlsplit, urlunsplit, urlencode

__all__ = [
    "TaskType",
    "RoutingDecision",
    "MonitoringObservation",
    "OutputContract",
    "OUTPUT_CONTRACTS",
    "TASK_TYPE_BY_OBJECTIVE_INTENT",
    "MONITORING_INTENTS",
    "classify_task_type",
    "artifact_explicitly_requested",
    "explicit_artifact_formats",
    "build_observation",
    "evaluate_observation_condition",
    "StructuredResult",
    "normalize_observation",
    "render_presentation",
    "CANONICAL_CONDITION_TYPES",
    "CONDITION_KIND_ALIASES",
    "background_browser_decision",
    "browser_requirement_text",
    "BROWSER_DISCONNECTED",
]


class TaskType(str, Enum):
    """The kind of work a task is. One value, decided once, carried
    with the task — never re-derived from raw text at execution time."""

    OBSERVATION = "observation"
    WATCH_MANAGEMENT = "watch_management"
    RESEARCH = "research"
    ARTIFACT = "artifact"
    BROWSER_ACTION = "browser_action"
    CONVERSATIONAL = "conversational"
    EMAIL_SCAN = "email_scan"
    SCHEDULE_MANAGEMENT = "schedule_management"
    CONNECTOR = "connector"


# Objective intents that are observations when *executed* (a scheduled
# run, a monitoring tick, a one-off check). Note ``monitor_*`` as a
# *creation* turn is WATCH_MANAGEMENT — creating the watch — while
# the same intent as a scheduled job's payload is OBSERVATION: the
# job re-checks the page, it does not create a new watch every tick.
# The distinction is the caller's context (``execution_context`` in
# :func:`classify_task_type`), not the wording.
MONITORING_INTENTS = frozenset({
    "price_check",
    "monitor_product",
    "monitor_website",
    "monitor_new_listings",
    "simple_search",
})

TASK_TYPE_BY_OBJECTIVE_INTENT: dict[str, TaskType] = {
    # Observation family.
    "price_check": TaskType.OBSERVATION,
    "monitor_product": TaskType.OBSERVATION,
    "monitor_website": TaskType.OBSERVATION,
    "monitor_new_listings": TaskType.OBSERVATION,
    "simple_search": TaskType.OBSERVATION,
    # Watch lifecycle (creation turns; see classify_task_type for the
    # execution-context override of monitor_*).
    "update_monitor": TaskType.WATCH_MANAGEMENT,
    "pause_monitor": TaskType.WATCH_MANAGEMENT,
    "resume_monitor": TaskType.WATCH_MANAGEMENT,
    "cancel_monitor": TaskType.WATCH_MANAGEMENT,
    "list_monitors": TaskType.WATCH_MANAGEMENT,
    # Research / artifact.
    "research": TaskType.RESEARCH,
    "artifact_request": TaskType.ARTIFACT,
    # Browser / conversational / email / schedule / connector.
    "browser_task": TaskType.BROWSER_ACTION,
    "greet": TaskType.CONVERSATIONAL,
    "capability_query": TaskType.CONVERSATIONAL,
    "conversational": TaskType.CONVERSATIONAL,
    "memory_recall": TaskType.CONVERSATIONAL,
    "memory_store": TaskType.CONVERSATIONAL,
    "monitor_inbox": TaskType.EMAIL_SCAN,
    "configure_email_polling": TaskType.EMAIL_SCAN,
    "schedule_task": TaskType.SCHEDULE_MANAGEMENT,
    "update_schedule": TaskType.SCHEDULE_MANAGEMENT,
    "cancel_schedule": TaskType.SCHEDULE_MANAGEMENT,
    "connector_task": TaskType.CONNECTOR,
    "mcp_task": TaskType.CONNECTOR,
    "ask_user_answer": TaskType.CONVERSATIONAL,
}


@dataclass(frozen=True)
class OutputContract:
    """What a task of one type may and must produce.

    ``allowed_outputs`` is the closed list for the type; anything not
    on it is a routing bug, not a feature. ``forbidden_outputs`` names
    the classic misroutings explicitly so tests can assert on them.
    """

    task_type: TaskType
    allowed_outputs: tuple[str, ...]
    forbidden_outputs: tuple[str, ...]
    completion: str


OUTPUT_CONTRACTS: dict[TaskType, OutputContract] = {
    TaskType.OBSERVATION: OutputContract(
        task_type=TaskType.OBSERVATION,
        allowed_outputs=("observation", "verification_status",
                         "condition_evaluation", "notification_decision"),
        forbidden_outputs=("artifact", "watch", "scheduled_job",
                           "research_package"),
        completion="a structured observation with a verification status "
                   "and a condition evaluation, returned to the caller; "
                   "no artifact, watch or job created",
    ),
    TaskType.WATCH_MANAGEMENT: OutputContract(
        task_type=TaskType.WATCH_MANAGEMENT,
        allowed_outputs=("watch_row", "baseline_observation",
                         "baseline_pending"),
        forbidden_outputs=("artifact", "research_package"),
        completion="the watch row verified by re-read, with a baseline "
                   "observation or an honest baseline_pending state",
    ),
    TaskType.RESEARCH: OutputContract(
        task_type=TaskType.RESEARCH,
        allowed_outputs=("research_results", "sources", "claims",
                         "synthesis", "artifact"),
        forbidden_outputs=("watch", "scheduled_job"),
        completion="research results with >=3 accepted sources; an "
                   "artifact only when explicitly requested",
    ),
    TaskType.ARTIFACT: OutputContract(
        task_type=TaskType.ARTIFACT,
        allowed_outputs=("artifact",),
        forbidden_outputs=("watch", "scheduled_job", "research_package"),
        completion="a verified artifact file (read-back gate passed) "
                   "for the explicitly requested format",
    ),
    TaskType.BROWSER_ACTION: OutputContract(
        task_type=TaskType.BROWSER_ACTION,
        allowed_outputs=("browser_observation", "browser_outcome"),
        forbidden_outputs=("artifact", "watch", "scheduled_job"),
        completion=">=1 verified browser observation and the requested "
                   "outcome; a promise sentence is never completion",
    ),
    TaskType.CONVERSATIONAL: OutputContract(
        task_type=TaskType.CONVERSATIONAL,
        allowed_outputs=("text_answer",),
        forbidden_outputs=("artifact", "watch", "scheduled_job",
                           "browser_action"),
        completion="a substantive text answer; live facts it did not "
                   "check are labelled unverified",
    ),
    TaskType.EMAIL_SCAN: OutputContract(
        task_type=TaskType.EMAIL_SCAN,
        allowed_outputs=("scan_summary", "classified_items",
                         "mission_row"),
        forbidden_outputs=("artifact", "research_package"),
        completion="a scan summary with classified items; never an "
                   "auto-trash on a fallback-classified verdict",
    ),
    TaskType.SCHEDULE_MANAGEMENT: OutputContract(
        task_type=TaskType.SCHEDULE_MANAGEMENT,
        allowed_outputs=("scheduled_job", "receipt"),
        forbidden_outputs=("artifact", "watch", "research_package"),
        completion="a persisted job row with next_run_at and a receipt; "
                   "the job payload's own task type is classified and "
                   "persisted separately at creation",
    ),
    TaskType.CONNECTOR: OutputContract(
        task_type=TaskType.CONNECTOR,
        allowed_outputs=("connector_receipt",),
        forbidden_outputs=("browser_action", "artifact"),
        completion="an execution receipt (id, status) from the "
                   "connector; never a silent fallback to the browser",
    ),
}


# ---------------------------------------------------------------------------
# Artifact explicitness
# ---------------------------------------------------------------------------

_FORMAT_RES = (
    ("pdf", re.compile(r"\bpdf\b", re.IGNORECASE)),
    ("docx", re.compile(r"\b(?:docx|doc\b|word\s+document)\b", re.IGNORECASE)),
    ("pptx", re.compile(r"\b(?:pptx|ppt\b|powerpoint|presentation|slides?|slide\s*deck)\b", re.IGNORECASE)),
    ("xlsx", re.compile(r"\b(?:xlsx|xls\b|excel|spreadsheet|workbook)\b", re.IGNORECASE)),
    ("csv", re.compile(r"\bcsv\b", re.IGNORECASE)),
    ("markdown", re.compile(r"\b(?:markdown|\.md\b)\b", re.IGNORECASE)),
    ("html", re.compile(r"\bhtml\b", re.IGNORECASE)),
)
_ARTIFACT_VERB_RE = re.compile(
    r"\b(?:generate|create|prepare|make|build|produce|export|render|"
    r"compile|download|give(?:\s+me)?|send(?:\s+me)?|provide|turn|"
    r"save|write|put|format)\b",
    re.IGNORECASE,
)
# A bare deliverable noun with a topic introducer ("a ppt on X",
# "report on X") — the same shape intent_router treats as a
# deliverable request. Without a topic introducer ("report writing
# techniques") it is not a request.
_BARE_DELIVERABLE_RE = re.compile(
    r"\b(?:pdf|docx|pptx|xlsx|csv|presentation|slides?|spreadsheet|"
    r"report|document)\b.{0,40}?\b(?:on|about|for)\b",
    re.IGNORECASE,
)


_TOKEN_FORMAT_RES = (
    ("pdf", re.compile(r"\bpdf\b", re.IGNORECASE)),
    ("docx", re.compile(r"\bdocx\b", re.IGNORECASE)),
    ("pptx", re.compile(r"\bpptx?\b", re.IGNORECASE)),
    ("xlsx", re.compile(r"\bxlsx?\b", re.IGNORECASE)),
    ("csv", re.compile(r"\bcsv\b", re.IGNORECASE)),
    ("markdown", re.compile(r"\bmarkdown\b", re.IGNORECASE)),
    ("html", re.compile(r"\bhtml\b", re.IGNORECASE)),
)
_NOUN_FORMAT_RES = (
    ("pptx", re.compile(r"\b(?:presentation|slides?|slide\s*deck|powerpoint)\b", re.IGNORECASE)),
    ("xlsx", re.compile(r"\b(?:spreadsheet|workbook|excel)\b", re.IGNORECASE)),
    ("docx", re.compile(r"\b(?:word\s+document|report|document)\b", re.IGNORECASE)),
)


def explicit_artifact_formats(text: str | None,
                              objective: Any = None) -> list[str]:
    """Formats the user explicitly requested, in canonical order.

    A format counts only when the text names it: a bare format token
    (``pdf``, ``pptx``, ``xlsx``…) is explicit on its own, while a
    deliverable *noun* (``presentation``, ``report``) counts only
    with a creation verb ("generate a presentation") or a topic
    introducer ("report on X") — so "report writing techniques"
    does not mint a file. The structured objective's
    ``artifact:<fmt>`` deliverables also count. A default invented
    by a pipeline is not a request and never appears here.
    """
    found: list[str] = []
    raw = (text or "").strip()
    if raw:
        for fmt, rx in _TOKEN_FORMAT_RES:
            if rx.search(raw):
                found.append(fmt)
        if not found:
            has_verb = bool(_ARTIFACT_VERB_RE.search(raw))
            bare = bool(_BARE_DELIVERABLE_RE.search(raw))
            if has_verb or bare:
                for fmt, rx in _NOUN_FORMAT_RES:
                    if rx.search(raw):
                        found.append(fmt)
        # De-duplicate, canonical order.
        order = [f for f, _ in _FORMAT_RES]
        found = [f for f in order if f in found]
    deliverables: list[str] = []
    if objective is not None:
        if isinstance(objective, dict):
            deliverables = list(objective.get("deliverables") or [])
        else:
            deliverables = list(getattr(objective, "deliverables", None) or [])
    for item in deliverables:
        if isinstance(item, str) and item.startswith("artifact:"):
            fmt = item.split(":", 1)[1].strip().lower()
            alias = {"ppt": "pptx", "doc": "docx", "xls": "xlsx",
                     "presentation": "pptx", "spreadsheet": "xlsx",
                     "report": "docx", "document": "docx"}
            fmt = alias.get(fmt, fmt)
            if fmt and fmt not in found:
                found.append(fmt)
    return found


def artifact_explicitly_requested(text: str | None,
                                  objective: Any = None,
                                  *,
                                  requested_format: str | None = None,
                                  deliverable_type: str | None = None) -> bool:
    """True only when an artifact was explicitly requested.

    ``requested_format`` / ``deliverable_type`` count only when they
    came from explicit text: the intent router sets them from a
    format/deliverable the user named (e.g. "presentation" → pptx),
    so a caller passing them has already resolved explicitness.
    A pipeline default (``detect_all_requested_formats`` with its
    ``default="pdf"/"docx"``) must never be passed here — callers
    that invent a format must not launder it through this function.
    """
    if explicit_artifact_formats(text, objective):
        return True
    if requested_format:
        canon = (requested_format or "").lower().strip(" .")
        alias = {"word": "docx", "doc": "docx", "report": "docx",
                 "document": "docx", "presentation": "pptx",
                 "slides": "pptx", "ppt": "pptx", "excel": "xlsx",
                 "spreadsheet": "xlsx", "xls": "xlsx"}
        canon = alias.get(canon, canon)
        if canon in {f for f, _ in _FORMAT_RES}:
            return True
    if deliverable_type:
        return (deliverable_type or "").lower() in {
            "presentation", "dataset", "report", "document"}
    return False


# ---------------------------------------------------------------------------
# Routing decision
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RoutingDecision:
    """The single reconciled routing choice for one task."""

    task_type: TaskType
    strategy: str  # "direct_observation" | "watch_management" |
    # "http_research" | "artifact_render" | "browser_loop" |
    # "conversational" | "email_scan" | "schedule_management" |
    # "connector"
    artifact_allowed: bool
    artifact_formats: tuple[str, ...] = ()
    browser_needed: bool = False
    browser_isolated: bool = False  # headless Chromium, not the user tab
    reason: str = ""
    source_intent: str | None = None

    @property
    def contract(self) -> OutputContract:
        return OUTPUT_CONTRACTS[self.task_type]


_STRATEGY_BY_TYPE: dict[TaskType, str] = {
    TaskType.OBSERVATION: "direct_observation",
    TaskType.WATCH_MANAGEMENT: "watch_management",
    TaskType.RESEARCH: "http_research",
    TaskType.ARTIFACT: "artifact_render",
    TaskType.BROWSER_ACTION: "browser_loop",
    TaskType.CONVERSATIONAL: "conversational",
    TaskType.EMAIL_SCAN: "email_scan",
    TaskType.SCHEDULE_MANAGEMENT: "schedule_management",
    TaskType.CONNECTOR: "connector",
}


def classify_task_type(objective: Any = None, text: str | None = None, *,
                       execution_context: str = "interactive",
                       ) -> RoutingDecision:
    """Classify one task from its structured objective.

    ``objective`` is an Objective, an objective dict, or None (then
    ``text`` is used only to recover the primary intent string when a
    caller has nothing else — the routing table itself never matches
    keywords). ``execution_context`` is ``"interactive"`` (a turn in
    chat), ``"scheduled"`` (a scheduled job's payload executing) or
    ``"monitoring_tick"`` (a watch tick). The context matters for
    exactly one distinction: a ``monitor_*`` objective in a creation
    turn is WATCH_MANAGEMENT, while the same objective as a scheduled
    payload or a tick is OBSERVATION — the run re-checks the page,
    it must not create a new watch, job, or artifact.
    """
    primary: str | None = None
    deliverables: list[str] = []
    if objective is not None:
        if isinstance(objective, dict):
            primary = objective.get("primary_intent")
            deliverables = list(objective.get("deliverables") or [])
        else:
            primary = getattr(objective, "primary_intent", None)
            deliverables = list(getattr(objective, "deliverables", None) or [])
    if not primary and text:
        # No structured objective available: the caller must have
        # built one upstream. Treat the text as conversational rather
        # than guessing a workflow — guessing is the bug.
        return RoutingDecision(
            task_type=TaskType.CONVERSATIONAL,
            strategy="conversational",
            artifact_allowed=False,
            reason="no structured objective: refusing to guess a "
                   "workflow from raw text; answered conversationally",
            source_intent=None,
        )
    task_type = TASK_TYPE_BY_OBJECTIVE_INTENT.get(primary or "",
                                                  TaskType.CONVERSATIONAL)
    if execution_context == "interactive" and (primary or "") in {
            "monitor_product", "monitor_website", "monitor_new_listings"}:
        # A creation turn: the user is asking for a watch to exist.
        # The same intent as a scheduled payload / tick (below) is
        # an OBSERVATION — the run re-checks the page, it must not
        # create another watch.
        task_type = TaskType.WATCH_MANAGEMENT
    if execution_context in ("scheduled", "monitoring_tick") and \
            (primary or "") in MONITORING_INTENTS:
        task_type = TaskType.OBSERVATION
    if execution_context in ("scheduled", "monitoring_tick") and \
            (primary or "") in {"update_monitor", "pause_monitor",
                                "resume_monitor", "cancel_monitor",
                                "list_monitors"}:
        # A watch-control payload executing on a schedule is still a
        # management action, not an observation — but it must never
        # become research or an artifact either.
        task_type = TaskType.WATCH_MANAGEMENT
    formats = tuple(explicit_artifact_formats(
        text, {"deliverables": deliverables} if deliverables else None))
    artifact_allowed = task_type in (TaskType.RESEARCH, TaskType.ARTIFACT) \
        and bool(formats)
    if task_type == TaskType.ARTIFACT and not formats:
        # An artifact_request objective always names its deliverable
        # in the objective; if it does not, the request is malformed
        # and the safe answer is "no artifact", not a default format.
        artifact_allowed = False
    return RoutingDecision(
        task_type=task_type,
        strategy=_STRATEGY_BY_TYPE[task_type],
        artifact_allowed=artifact_allowed,
        artifact_formats=formats,
        browser_needed=task_type in (TaskType.BROWSER_ACTION,
                                     TaskType.RESEARCH),
        browser_isolated=task_type == TaskType.OBSERVATION,
        reason=f"objective primary_intent={primary!r} in context "
               f"{execution_context!r} -> {task_type.value} "
               f"({ _STRATEGY_BY_TYPE[task_type]})",
        source_intent=primary,
    )


# ---------------------------------------------------------------------------
# Structured observation (the OBSERVATION output contract)
# ---------------------------------------------------------------------------

BROWSER_DISCONNECTED = "browser_disconnected"


@dataclass
class MonitoringObservation:
    """One observation tick's structured result.

    This is the OBSERVATION output contract in data form: what was
    observed, whether it was verified, whether the condition fired,
    and whether anyone should be notified. ``status`` is one of
    ``observed`` (fresh read, no condition), ``verified`` (fresh read,
    condition evaluated), ``changed`` / ``unchanged`` (condition is a
    change test), ``unavailable`` (the read failed honestly) or
    ``browser_disconnected`` (a browser leg was required and no
    browser was available — no observation was fabricated).
    """

    task_type: str = TaskType.OBSERVATION.value
    status: str = "unavailable"
    ok: bool = False
    url: str | None = None
    title: str | None = None
    page_title: str | None = None
    price: float | None = None
    currency: str | None = None
    product_name: str | None = None
    site: str | None = None
    text_excerpt: str | None = None
    text_hash: str | None = None
    rendered: bool = False
    source: str | None = None
    condition_met: bool | None = None
    condition: str | None = None
    notify: bool = False
    reason: str | None = None
    observed_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_type": self.task_type,
            "status": self.status,
            "ok": self.ok,
            "url": self.url,
            "title": self.title,
            "page_title": self.page_title,
            "price": self.price,
            "currency": self.currency,
            "product_name": self.product_name,
            "site": self.site,
            "text_excerpt": self.text_excerpt,
            "text_hash": self.text_hash,
            "rendered": self.rendered,
            "source": self.source,
            "condition_met": self.condition_met,
            "condition": self.condition,
            "notify": self.notify,
            "reason": self.reason,
            "observed_at": self.observed_at,
        }


# ---------------------------------------------------------------------------
# StructuredResult normalizer (Phase 2 item 2.1, P2-16 / S7-4/12/13).
#
# REPORT.md §3 canonical shape: every execution path produces one
# StructuredResult before anything is rendered, persisted, or
# notified. Renderers read only ``presentation.*``; they never guess
# a missing field from prose. The six validation rules live here,
# in the normalizer, and nowhere else:
#   (1) empty observation -> unavailable / ok=False / notify=False.
#   (2) a CHANGE condition with no baseline is a baseline run:
#       observed, met=None, notify=False — never a change alert.
#       (State/digest/answer kinds are scoped out of (2) deliberately:
#       a below_price baseline receipt, a daily_price digest and a
#       title-check answer ARE the result the user asked for on the
#       first run; silencing them would break the 2.5 first-tick
#       firing and the Phase 1 title acceptance. What (2) forbids is
#       a *change* alert with nothing to compare against.)
#   (3) price only from the validated structured field; the first
#       ₹-amount in prose is never a price; previous_price comes
#       from the stored baseline only.
#   (4) title only from the parsed page_title; the task display name
#       is never substituted for it.
#   (5) artifact non-null only when row + file both exist at notify
#       time (a caller that passes no filepath attests the row
#       exists; a filepath that names a missing file voids it).
#   (6) notify=False results are still valid results — returned
#       normally for quiet persistence, never dropped.
# Gateway draft (gemma-4-31b-it, p2-21) was truncated at the token
# cap before render_presentation; the design below follows it and
# the rendering half is implemented by hand.
# ---------------------------------------------------------------------------

#: Change-detection kinds, for rule (2): without a baseline these
#: can only baseline, never alert.
_CHANGE_KINDS = frozenset({
    "text_change", "price_drop", "new_listings", "release",
    "availability", "compound",
})

#: State / digest / answer kinds, exempt from rule (2)'s silence:
#: their first run IS the result (baseline receipt / digest / answer).
_STATE_KINDS = frozenset({"below_price", "daily_price"})

_TRACKING_PARAMS = {
    "pid", "lid", "otracker", "iid", "ssid", "affid", "affextparam1",
    "affextparam2", "fbclid", "gclid", "gclsrc", "msclkid", "mcid",
    "yclid", "dclid", "vero_id", "vero_conv", "_ga", "ref", "tag",
    "ascsubtag", "smid", "cmpid", "cid",
}


def _clean_tracking_url(url: str) -> str:
    """Strip tracking params; the link stays usable, the tracker goes."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in _TRACKING_PARAMS
            and not k.lower().startswith("utm_")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(kept), parts.fragment))


def _host_label(url: str | None) -> str:
    """Display name for a host: 'flipkart.com' -> 'Flipkart'."""
    if not url:
        return ""
    try:
        host = urlsplit(_clean_tracking_url(url)).hostname or ""
    except ValueError:
        return ""
    bare = host[4:] if host.startswith("www.") else host
    return bare.split(".")[0].title() if "." in bare else bare.title()


def _host_display(url: str | None) -> str:
    """'https://www.python.org/...' -> 'Python.org' (title-kind head)."""
    if not url:
        return ""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    bare = host[4:] if host.startswith("www.") else host
    if "." in bare:
        first, rest = bare.split(".", 1)
        return f"{first.title()}.{rest}"
    return bare.title() if bare else ""


def _condition_kind(condition: Any) -> str:
    """Canonical kind string for a condition in any accepted shape."""
    if isinstance(condition, dict):
        kind = str(condition.get("condition_type") or condition.get("kind")
                   or condition.get("type") or "")
    elif isinstance(condition, str):
        kind = condition
    else:
        return ""
    return CONDITION_KIND_ALIASES.get(kind.lower(), kind.lower())


@dataclass
class StructuredResult:
    """One validated structured result (REPORT.md §3 canonical shape).

    Per-type fields are explicitly null when inapplicable — a
    renderer must never guess a missing field from prose.
    """

    result_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    task_type: str = TaskType.OBSERVATION.value
    kind: str = "generic"
    status: str = "unavailable"
    ok: bool = False
    target: dict[str, Any] = field(default_factory=dict)
    observed_at: float = field(default_factory=time.time)
    values: dict[str, Any] = field(default_factory=dict)
    baseline: dict[str, Any] | None = None
    condition: dict[str, Any] | None = None
    notify: bool = False
    reason: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    artifact: dict[str, Any] | None = None
    presentation: dict[str, Any] = field(default_factory=dict)
    baseline_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "result_id": self.result_id,
            "task_type": self.task_type,
            "kind": self.kind,
            "status": self.status,
            "ok": self.ok,
            "target": dict(self.target),
            "observed_at": self.observed_at,
            "values": dict(self.values),
            "baseline": dict(self.baseline) if self.baseline else None,
            "condition": dict(self.condition) if self.condition else None,
            "notify": self.notify,
            "reason": self.reason,
            "evidence": dict(self.evidence),
            "artifact": dict(self.artifact) if self.artifact else None,
            "presentation": dict(self.presentation),
            "baseline_run": self.baseline_run,
        }


def _coerce_observation(obs: Any) -> MonitoringObservation:
    """Accept a MonitoringObservation or its to_dict() shape."""
    if isinstance(obs, MonitoringObservation):
        return obs
    if isinstance(obs, dict):
        known = {f for f in MonitoringObservation.__dataclass_fields__}
        return MonitoringObservation(
            **{k: v for k, v in obs.items() if k in known})
    return MonitoringObservation()


def normalize_observation(obs: Any, *,
                          previous: dict[str, Any] | None = None,
                          condition: Any = None,
                          artifact: dict[str, Any] | None = None,
                          display_name: str | None = None,
                          title_label: str | None = None,
                          kind_hint: str | None = None,
                          url: str | None = None,
                          ) -> StructuredResult:
    """Validate one observation into a StructuredResult (rules 1–6).

    ``previous`` is the stored baseline observation dict (or None on
    a first run). ``condition`` defaults to the observation's own
    condition. ``artifact`` is a candidate artifact row dict; rule
    (5) voids it when its file is missing.
    """
    ob = _coerce_observation(obs)
    cond = condition if condition is not None else ob.condition
    kind_raw = _condition_kind(cond)
    # Kind derivation: price wins (a price was observed); then the
    # title kind (a title check with a parsed page title); then a
    # change kind; anything else is generic.
    if ob.price is not None:
        kind = "price"
    elif kind_hint == "title" and ob.page_title:
        # The caller knows this run is a title check (objective
        # names the title) and the parser produced a page title:
        # the kind is title even when the observation carries no
        # explicit condition (Phase 1 title records).
        kind = "title"
    elif kind_raw in ("", "text_change") and ob.page_title \
            and (kind_raw == "" or previous is None):
        # A title check: no condition at all, or the derived
        # text_change on its baseline run (the answer IS the title).
        # A later text_change run compares instead (website_change).
        kind = "title"
    elif kind_raw in _CHANGE_KINDS:
        kind = "website_change"
    elif kind_raw in _STATE_KINDS:
        kind = "price" if kind_raw == "below_price" else "generic"
    elif kind_raw:
        kind = "generic"
    else:
        kind = "generic"
    has_condition = bool(cond) and bool(kind_raw)
    baseline_run = bool(has_condition and previous is None)
    # Rule (3): previous price only from the stored baseline.
    prev_price = None
    if isinstance(previous, dict):
        try:
            prev_price = float(previous.get("price")) \
                if previous.get("price") is not None else None
        except (TypeError, ValueError):
            prev_price = None
    change_pct = None
    if ob.price is not None and prev_price:
        try:
            change_pct = (float(ob.price) - prev_price) / prev_price * 100
        except (TypeError, ValueError, ZeroDivisionError):
            change_pct = None
    # Rule (5): artifact non-null only when row + file both exist at
    # notify time. No filepath -> the caller attests the row exists
    # (legacy callers pass id+filename only); a filepath naming a
    # missing file voids the artifact.
    artifact_ok: dict[str, Any] | None = None
    if artifact:
        filepath = artifact.get("filepath")
        if filepath:
            artifact_ok = dict(artifact) if os.path.exists(filepath) else None
        elif artifact.get("artifact_id"):
            artifact_ok = dict(artifact)
    # Rule (1): empty observation -> unavailable, never completed.
    empty = (not (ob.text_excerpt or "").strip()
             and not (ob.page_title or "").strip()
             and ob.price is None)
    # Rule (4): title only from the parsed page_title.
    title = (ob.page_title or "").strip() or None
    result = StructuredResult(
        task_type=ob.task_type,
        kind=kind,
        status=ob.status,
        ok=bool(ob.ok),
        target={
            "name": display_name or ob.product_name or title,
            "url": ob.url or url,
            "source": ob.source,
            "site": ob.site,
        },
        observed_at=ob.observed_at,
        values={
            "title": title,
            "price": ob.price,
            "currency": ob.currency,
            "previous_price": prev_price,
            "change_pct": change_pct,
            "text_excerpt": ob.text_excerpt,
            "text_hash": ob.text_hash,
        },
        baseline=dict(previous) if isinstance(previous, dict) else None,
        condition=({"type": kind_raw, "params": cond, "met": None}
                   if has_condition else None),
        notify=False,
        reason=ob.reason,
        evidence={
            "retrieval_method": ob.source,
            "rendered": bool(ob.rendered),
            "attempts": None,
        },
        artifact=artifact_ok,
        baseline_run=baseline_run,
    )
    if empty or not ob.ok:
        result.status = "unavailable"
        result.ok = False
        result.reason = ob.reason or "no_data"
        result.notify = False
        if result.condition is not None:
            result.condition["met"] = None
        result.presentation = render_presentation(
            result, title_label=title_label)
        return result
    if not has_condition:
        # A one-off check with no condition: the observation IS the
        # answer — it notifies.
        result.status = "observed"
        result.notify = True
        result.presentation = render_presentation(
            result, title_label=title_label)
        return result
    # Evaluate the condition against the baseline (or its absence).
    # build_observation only evaluates when a previous exists, so a
    # first run reaches here unevaluated — evaluate here so state
    # kinds can fire their baseline receipt.
    met, status, notify = evaluate_observation_condition(ob, cond, previous)
    if baseline_run and kind == "website_change":
        # Rule (2): a change condition with no baseline baselines —
        # observed, met unknown, silent. Never a change alert. (A
        # title answer / price-state receipt has kind "title" /
        # "price" and is exempt — see the rule (2) note above.)
        result.status = "observed"
        result.notify = False
        if result.condition is not None:
            result.condition["met"] = None
    elif baseline_run and kind == "title":
        # The title answer IS the first run's result: it notifies
        # (observed, met unknown — nothing to compare yet).
        result.status = "observed"
        result.notify = True
        if result.condition is not None:
            result.condition["met"] = None
    else:
        result.status = status
        result.notify = bool(notify)
        if result.condition is not None:
            result.condition["met"] = met
    result.presentation = render_presentation(
        result, title_label=title_label)
    return result


def render_presentation(result: StructuredResult, *,
                        title_label: str | None = None) -> dict[str, Any]:
    """Human presentation for one StructuredResult (renderers only).

    Returns ``{"alert_title", "alert_body", "action"}``. The body is
    the full notification text — built from structured fields only.
    No prose is sliced, no price is regexed out of text, no URL is
    cut mid-token. ``action`` is a typed action dict or None.
    """
    values = result.values
    target = result.target
    url = target.get("url")
    clean_url = _clean_tracking_url(url) if url else None
    host = _host_label(url)
    heading = (target.get("name") or "Scheduled job")
    if isinstance(heading, str):
        heading = heading[:80]
    artifact = result.artifact
    artifact_links = ""
    action: dict[str, Any] | None = None
    if artifact:
        artifact_links = (
            f" 📎 {artifact.get('filename')} "
            f"(/api/artifacts/{artifact.get('artifact_id')}/download)")
        action = {"label": "Open artifact", "kind": "artifact",
                  "url": f"/api/artifacts/{artifact.get('artifact_id')}"
                         f"/download"}
    elif clean_url and result.kind in ("price", "title", "website_change"):
        action = {"label": f"Open {host}" if host else "Open link",
                  "kind": "url", "url": clean_url}
    if result.kind == "price" and values.get("price") is not None:
        cur = values["price"]
        prev = values.get("previous_price")
        pct = values.get("change_pct")
        if prev is not None:
            if cur != prev and pct is not None:
                sign = "−" if pct < 0 else "+"
                change = f" (was ₹{prev:,.0f}, {sign}{abs(pct):.0f}%)"
            elif cur != prev:
                change = f" (was ₹{prev:,.0f})"
            else:
                change = " (unchanged)"
        else:
            change = ""
        cur_text = f"₹{cur:,.0f}"
        link = f" Open {host} ↗ {clean_url}" if clean_url and host else ""
        body = f"🔔 {heading} — {host}: {cur_text}{change}.{link}{artifact_links}" \
            if host else f"🔔 {heading}: {cur_text}{change}.{artifact_links}"
        return {"alert_title": f"{heading} — {host}" if host else heading,
                "alert_body": body, "action": action}
    if result.kind == "title" and values.get("title"):
        label = title_label or "Title check"
        host_disp = _host_display(url)
        head = f"{host_disp} — {label}" if host_disp else label
        body = f"🔔 {head} / Website title: {values['title']}{artifact_links}"
        return {"alert_title": head, "alert_body": body, "action": action}
    if result.status == "unavailable":
        reason = result.reason or "no observation could be read"
        body = f"🔔 {heading} — check unavailable: {reason}.{artifact_links}"
        return {"alert_title": heading, "alert_body": body, "action": action}
    if result.status == "changed":
        detail = ""
        if values.get("price") is not None:
            detail = f" — now ₹{values['price']:g}"
        body = f"🔔 {heading} changed{detail}.{artifact_links}"
        return {"alert_title": heading, "alert_body": body, "action": action}
    if result.status == "unchanged":
        body = f"🔔 {heading} — no change.{artifact_links}"
        return {"alert_title": heading, "alert_body": body, "action": action}
    excerpt = (values.get("text_excerpt") or "").replace("\n", " ")
    body = f"🔔 {heading} — completed."
    if excerpt:
        body += f" {excerpt}"
    body += artifact_links
    return {"alert_title": heading, "alert_body": body, "action": action}


def browser_requirement_text() -> str:
    """The Chrome requirement, in words a user can act on.

    This string — not a log line — is what a monitoring tick or a
    scheduled observation job reports when a browser leg is required
    and unavailable. Frontend wiring of the status surface is
    follow-up for the 25-finding batch; the backend already returns
    this text as the observation/failure reason.
    """
    return (
        "Browser-based monitoring needs Chrome running with the "
        "PrivAgent extension connected. Chrome is not running or the "
        "extension is not connected — this check is recorded as "
        "browser_disconnected and no observation was fabricated. "
        "Start Chrome with the extension enabled and the check will "
        "run on its next tick."
    )


def _normalise_text_for_hash(text: str) -> str:
    """Whitespace-normalised text for ``text_hash`` (S7-3).

    Mirrors the shape of ``change_detector._state`` (whitespace
    collapsed, capped at 4000 chars) without its volatile-strip /
    redaction, which live in the detector — this module is
    stdlib-only and must not import it. Two reads of the same page
    content hash identically even when the raw HTML spacing differs.
    """
    return re.sub(r"\s+", " ", (text or "").strip())[:4000]


def build_observation(price_read: dict[str, Any] | None = None,
                      observation: dict[str, Any] | None = None,
                      *,
                      url: str | None = None,
                      title: str | None = None,
                      condition: str | None = None,
                      previous: dict[str, Any] | None = None,
                      ) -> MonitoringObservation:
    """Build a MonitoringObservation from a price read and/or a page
    observation (the shapes ``monitor_check.read_price_once`` and
    ``monitor_check.fetch_observation_with_browser_fallback`` return).

    A failed read (``ok=False``) becomes ``status="unavailable"``
    with the honest reason — never a guessed price or text. A
    browser failure whose reason names a missing Chromium / failed
    render becomes ``browser_disconnected`` when no browser was
    available at all (the caller passes that through via
    ``reason``); see :func:`background_browser_decision`.
    """
    obs = MonitoringObservation(url=url, title=title, condition=condition)
    if price_read is not None:
        obs.price = price_read.get("price")
        obs.currency = price_read.get("currency")
        obs.product_name = price_read.get("product_name")
        obs.site = price_read.get("site")
        obs.source = price_read.get("source")
        obs.rendered = bool(price_read.get("rendered"))
        obs.url = obs.url or price_read.get("url")
        if not price_read.get("ok"):
            obs.status = "unavailable"
            obs.ok = False
            obs.reason = price_read.get("reason") or "price read failed"
            return obs
        obs.ok = True
        obs.title = obs.title or obs.product_name
    if observation is not None:
        # Phase 2 item 2.2 (P2-17 / S7-3/F3): validate the raw
        # observation like a watch tick does — error-page text and
        # near-empty reads are not baselines and never become
        # ok=True below. Lazy import: this module is stdlib-only at
        # import time, and monitoring_spec imports only db.
        _valid, _valid_kind, _valid_reason = True, None, None
        try:
            from .monitoring_spec import validate_observation

            _valid, _valid_kind, _valid_reason = validate_observation(observation)
        except Exception:
            _valid, _valid_reason = True, None
        text = (observation.get("text") or "").strip()
        obs.text_excerpt = text[:500] if text else None
        # S7-3: SHA-256 of the normalised text, stored on the
        # observation so the next run can compare content by hash
        # instead of by the 500-char excerpt.
        if text:
            obs.text_hash = hashlib.sha256(
                _normalise_text_for_hash(text).encode()).hexdigest()
        # The HTML <title> the parser already extracted — carried as
        # its own field so notifications can name the page instead of
        # the mangled task wording.
        page_title = (observation.get("page_title") or "").strip()
        if page_title:
            obs.page_title = page_title
        price_info = observation.get("price_info") or {}
        if obs.price is None and price_info.get("price") is not None:
            obs.price = price_info.get("price")
            obs.currency = price_info.get("currency")
            obs.source = price_info.get("source")
        if obs.product_name is None:
            obs.product_name = observation.get("product_name")
        obs.rendered = bool(observation.get("rendered", obs.rendered))
        obs.url = obs.url or observation.get("url")
        # S1-F3/S7-3: an observation with no data is not a success.
        # ok=True needs non-empty text or another validated field (a
        # price from price_info, or the parsed page title); an
        # explicit ok=False is respected too. No-data becomes
        # unavailable with reason no_data — never "completed" on an
        # empty read. A price read that already validated this
        # observation is not invalidated by an empty text body.
        if observation.get("ok") is False:
            obs.ok = False
            obs.reason = observation.get("reason") or "no_data"
        elif text or obs.page_title or obs.price is not None:
            obs.ok = True
        elif not obs.ok:
            obs.ok = False
            obs.reason = observation.get("reason") or "no_data"
        if not _valid and observation.get("ok") is not False:
            # 2.2: an invalid observation (error page) is unavailable
            # even when it carried text — the text was an error page,
            # not the page. An explicitly failed observation keeps
            # its own reason (1.8 pin), and the empty-content case
            # keeps the canonical "no_data" reason (1.8 pin).
            obs.ok = False
            if "no usable content" in (_valid_reason or ""):
                obs.reason = "no_data"
            else:
                obs.reason = _valid_reason or "no_data"
    if obs.ok:
        obs.status = "observed"
    else:
        obs.status = "unavailable"
        obs.reason = obs.reason or "no observation could be read"
    if previous is not None and obs.ok:
        # A no-data run has nothing to compare: it stays unavailable
        # instead of being re-scored "unchanged" (and silenced) by
        # the change evaluator.
        obs.condition_met, obs.status, obs.notify = \
            evaluate_observation_condition(obs, condition, previous)
    return obs


# ---------------------------------------------------------------------------
# Canonical stored condition vocabulary (H6 follow-up / vocab
# unification). Source of truth is
# ``app.monitoring_spec.CANONICAL_CONDITION_TYPES`` — the detector's
# (stored) vocabulary. This module is stdlib-only and imports
# nothing from ``app``, so it cannot import that set; the table
# below DUPLICATES it, and
# ``tests/test_condition_vocab_canonical.py`` asserts the two agree
# (same set, same spec-kind -> stored-type map, same resolver
# outputs). If you add a stored type, add it in monitoring_spec.py
# first, then here, then in the agreement test.
#
# Rule: the stored/detector vocabulary is canonical. A condition
# arrives either as the stored shape
# ``{"condition_type": <canonical>, "condition_params": {...}}``
# (a mission row) or inline ``{"kind": <canonical or alias>, ...}``
# (an objective). Legacy / user-facing aliases below are accepted
# as INPUT only and normalised to the canonical kind before any
# evaluation; they are never stored. Anything else is unknown and
# evaluates to "cannot evaluate" — never a false met.
# ---------------------------------------------------------------------------

#: Canonical stored (detector) condition types — duplicate of
#: ``app.monitoring_spec.CANONICAL_CONDITION_TYPES``.
CANONICAL_CONDITION_TYPES = frozenset({
    "below_price", "price_drop", "daily_price", "availability",
    "text_change", "new_listings", "release",
})

#: Max legs in a compound condition — duplicate of
#: ``app.monitoring_spec.COMPOUND_MAX_LEGS``; the agreement tests
#: pin the two to the same value.
COMPOUND_MAX_LEGS = 5

#: Legacy / user-facing kind aliases -> canonical kind. The
#: evaluator normalises through this map first, then branches on
#: canonical kinds only. ``percent_discount`` is the old
#: user-facing name for the stored ``price_drop`` (whose param is
#: ``min_percent``); ``price_change`` is NOT an alias here — it is
#: a spec kind that resolves to ``price_drop`` with ``min_percent``
#: 0, upstream in monitoring_spec / monitoring_orchestration.
CONDITION_KIND_ALIASES: dict[str, str] = {
    "below": "below_price",
    "price_below": "below_price",
    "percent_discount": "price_drop",
    "percent_drop": "price_drop",
    "drop_percent": "price_drop",
    "any_change": "text_change",
    "change": "text_change",
    "website_change": "text_change",
    "in_stock": "availability",
    "stock": "availability",
    "new_release": "release",
    "github_release": "release",
}


def _combine_compound(operator: str,
                      mets: list[bool | None]) -> bool | None:
    """Three-valued AND/OR over per-leg verdicts (B9).

    AND is False when any leg is False, True only when every leg
    is True, else None (some leg unevaluatable, none False). OR
    is True when any leg is True, False only when every leg is
    False, else None. An unknown operator is never a met.
    """
    if operator == "and":
        if any(m is False for m in mets):
            return False
        if all(m is True for m in mets):
            return True
        return None
    if operator == "or":
        if any(m is True for m in mets):
            return True
        if all(m is False for m in mets):
            return False
        return None
    return None


#: Spec-condition kind -> canonical stored type, for compound legs
#: written in spec vocabulary without a stored shape. Duplicate of
#: ``app.monitoring_spec.SPEC_CONDITION_KIND_TO_STORED`` (this
#: module cannot import it); the agreement tests pin the two.
_SPEC_KIND_TO_STORED: dict[str, str] = {
    "percent_discount": "price_drop",
    "absolute_price": "below_price",
    "price_change": "price_drop",
    "daily_price": "daily_price",
    "availability": "availability",
    "stock": "availability",
    "website_change": "text_change",
    "content_change": "text_change",
    "results_change": "text_change",
    "new_listing": "new_listings",
    "release": "release",
    "new_release": "release",
}


def _compound_leg_to_stored(leg: dict) -> tuple[str, dict]:
    """Normalise one compound leg to its stored shape.

    A leg from :func:`monitoring_spec.resolve_spec_condition`
    already carries ``condition_type`` / ``condition_params``
    (the spec ``kind`` is kept only for traceability). A leg
    written inline in spec vocabulary (``{"kind":
    "absolute_price", "value": 30000}``) is translated the same
    way the resolver translates it (``value`` -> ``threshold`` /
    ``min_percent``). An unknown leg kind passes through as-is
    and evaluates to "cannot evaluate" in the caller.
    """
    if leg.get("condition_type"):
        leg_params = dict(leg.get("condition_params") or {})
        for key, value in leg.items():
            if key not in ("condition_type", "kind", "type", "condition_params"):
                leg_params.setdefault(key, value)
        return str(leg["condition_type"]), leg_params
    kind = CONDITION_KIND_ALIASES.get(str(leg.get("kind") or ""),
                                      str(leg.get("kind") or ""))
    stored = _SPEC_KIND_TO_STORED.get(kind)
    if stored is None:
        return kind, dict(leg)
    params: dict[str, Any] = {}
    value = leg.get("value")
    if stored == "below_price" and value is not None:
        params["threshold"] = value
    if stored == "price_drop" and value is not None:
        params["min_percent"] = value
    for key, value in leg.items():
        if key not in ("kind", "type", "condition_type", "condition_params",
                       "value", "operator"):
            params.setdefault(key, value)
    return stored, params


def evaluate_observation_condition(obs: MonitoringObservation,
                                   condition: Any,
                                   previous: dict[str, Any] | None,
                                   ) -> tuple[bool | None, str, bool]:
    """Evaluate a monitoring condition against the previous observation.

    Returns ``(condition_met, status, notify)``. ``condition`` is the
    objective's condition dict (``{"kind": ..., ...}``), the stored
    shape (``{"condition_type": ..., "condition_params": {...}}``),
    or a plain string. The kind is normalised through
    :data:`CONDITION_KIND_ALIASES` to one of the canonical stored
    kinds (:data:`CANONICAL_CONDITION_TYPES`) before evaluation.
    Rules, in order:

    * no condition → the observation is the result; status
      ``observed``, notify True (a one-off check always answers).
    * ``below_price`` → met when the observed price is under the
      ``threshold`` param; notify only when met (and, for a
      recurring tick, only when the previous run did not already
      meet it — the caller dedups by comparing ``previous``).
      This is a state, not a change: the first run can already
      alert, as in ``change_detector._triggered("below_price")``.
    * ``price_drop`` → met when the price fell by at least the
      ``min_percent`` param (legacy ``percent`` / ``value`` /
      ``drop_percent`` still read); a rise or a flat price never
      meets it, even with ``min_percent`` 0 — as in
      ``change_detector._triggered("price_drop")``, which requires
      ``new < old``. Needs both the previous and the observed price.
    * ``daily_price`` → a digest, not an alert: met (and notified)
      on every tick that observes a price; no price means the
      condition cannot be evaluated. As in
      ``change_detector._triggered("daily_price")``.
    * ``text_change`` → met when the price or the text excerpt
      differs from ``previous``; status ``changed`` / ``unchanged``;
      notify only on change. No previous observation means the
      first run baselines — ``unchanged``, never a false change.
    * ``availability`` → met when the page text says the item is in
      stock / available (and not "out of stock"); notify on change
      to in-stock. First-run / baseline gating lives with the
      caller, as in ``change_detector.evaluate_observation``,
      which only evaluates on a state change — so with no previous
      observation at all this returns met-without-notify (the run
      baselines; it does not alert on a product that was always
      in stock). (Stream 2 / B2: the old code notified on the
      first run; the detector never did.)
    * ``new_listings`` → met when the observed text carries content
      the previous snapshot did not have; no previous snapshot
      means the first run baselines — ``(None, "observed", False)``,
      never a false "everything is new" alert, as in
      ``change_detector._triggered("new_listings")``. Element-level
      set difference lives in the detector; this evaluator only
      has the text excerpt, so it treats any excerpt change as a
      candidate new listing.
    * ``release`` → met when the observed text differs from the
      previous excerpt (a version-token change test; the
      version-token set difference lives in the detector). With no
      previous excerpt the run baselines — ``(None, "observed",
      False)``, never a notify on an unevaluatable first run.
      (Stream 2 / B2: the old code returned notify=True here.)
    * ``compound`` (Stream 2 / B9) → ``{"kind": "compound",
      "operator": "and"|"or", "conditions": [atomic, ...]}`` in
      spec vocabulary, or the stored shape
      ``{"condition_type": "compound", "condition_params":
      {"operator": ..., "conditions": [{stored atomic}, ...]}}``.
      Each leg is evaluated independently by this same function
      and combined with three-valued boolean logic: AND is False
      when any leg is False, True only when every leg is True,
      else "cannot evaluate"; OR is True when any leg is True,
      False only when every leg is False, else "cannot
      evaluate". Notify only on the transition into met: the
      compound is re-evaluated against the previous observation
      as its own "current" run, and a second tick that still
      meets the compound stays silent. Legs may be atomic only —
      nesting, ``daily_price`` and unknown leg kinds make the
      whole compound unevaluatable, never a false met. One
      exception to the atomic rules: an availability leg inside a
      compound is read as a STATE (in stock now?), not a
      transition — otherwise a compound could only fire when
      stock flipped and the price dropped on the same tick; the
      compound itself provides the change gating, so the state
      reading cannot alert on a product that was always in stock
      and always cheap.
    * anything else / no price and no text to compare → the condition
      cannot be evaluated; ``condition_met`` is None, status
      ``observed``, notify False, with the reason recorded on the
      observation by the caller. An unknown kind is NEVER a met.
    """
    if not condition:
        return None, "observed", True
    kind = ""
    params: dict[str, Any] = {}
    if isinstance(condition, dict):
        # The stored shape is authoritative when present: a
        # compound leg carries BOTH "kind" (spec vocabulary,
        # e.g. "absolute_price") and "condition_type" (stored,
        # e.g. "below_price"), and the stored one decides.
        kind = str(condition.get("condition_type") or condition.get("kind")
                   or condition.get("type") or "")
        # Stored shape carries params under "condition_params";
        # inline shape carries them as top-level keys.
        params = dict(condition.get("condition_params") or {})
        for key, value in condition.items():
            if key not in ("kind", "type", "condition_type", "condition_params"):
                params.setdefault(key, value)
    elif isinstance(condition, str):
        kind = condition
    kind = CONDITION_KIND_ALIASES.get(kind.lower(), kind.lower())
    # Gate C2: a top-level absolute_price condition (the shape
    # build_objective produces for "watch the price ... below X")
    # was never translated, so it fell through to "cannot evaluate"
    # on every tick and a below-threshold watch never fired on the
    # scheduled-job direct path. Translate exactly as
    # monitoring_spec._spec_condition_absolute_price does: operator
    # absent or below/"<"/"<="/"under" -> below_price; any other
    # operator stays unknown (never a met).
    if kind == "absolute_price":
        op = str(params.get("operator") or "below").strip().lower()
        if op in ("below", "<", "<=", "under"):
            kind = "below_price"
    prev_price = (previous or {}).get("price")
    prev_text = (previous or {}).get("text_excerpt") or (previous or {}).get("text")
    if kind == "below_price":
        threshold = params.get("threshold") or params.get("value") or params.get("price")
        if obs.price is None or threshold is None:
            return None, "observed", False
        try:
            met = float(obs.price) < float(threshold)
        except (TypeError, ValueError):
            return None, "observed", False
        already = prev_price is not None and float(prev_price) < float(threshold)
        return met, ("verified" if met else "observed"), bool(met and not already)
    if kind == "price_drop":
        # Canonical param is min_percent (what resolve_spec_condition
        # stores); percent / value / drop_percent are legacy aliases.
        pct = params.get("min_percent")
        if pct is None:
            pct = params.get("percent") or params.get("value") or params.get("drop_percent")
        if obs.price is None or prev_price is None or pct is None:
            return None, "observed", False
        try:
            drop = (float(prev_price) - float(obs.price)) / float(prev_price) * 100
            met = float(obs.price) < float(prev_price) and drop >= float(pct)
        except (TypeError, ValueError, ZeroDivisionError):
            return None, "observed", False
        return met, ("verified" if met else "observed"), bool(met)
    if kind == "daily_price":
        if obs.price is None:
            return None, "observed", False
        return True, "observed", True
    if kind == "text_change":
        changed = False
        if obs.price is not None and prev_price is not None:
            changed = changed or float(obs.price) != float(prev_price)
        # S7-3: compare by text_hash when both runs recorded one
        # (hash covers the full normalised text, not just the
        # 500-char excerpt); fall back to the excerpt comparison.
        prev_hash = (previous or {}).get("text_hash")
        if obs.text_hash is not None and prev_hash is not None:
            changed = changed or obs.text_hash != prev_hash
        elif obs.text_excerpt is not None and prev_text is not None:
            changed = changed or obs.text_excerpt != prev_text
        if obs.price is None and prev_price is None and obs.text_excerpt is None:
            return None, "observed", False
        return changed, ("changed" if changed else "unchanged"), bool(changed)
    if kind == "availability":
        text = (obs.text_excerpt or "").lower()
        if not text:
            return None, "observed", False
        out = "out of stock" in text or "currently unavailable" in text
        met = ("in stock" in text or "available" in text) and not out
        prev_in = None
        if prev_text:
            pl = str(prev_text).lower()
            prev_in = ("in stock" in pl or "available" in pl) and "out of stock" not in pl
        # B2: no previous observation at all (or a previous run with
        # no text to compare) cannot establish a transition — the
        # run baselines. The detector never alerts on a first run
        # that finds the product already in stock.
        if previous is None or prev_text is None:
            return met, ("verified" if met else "observed"), False
        return met, ("verified" if met else "observed"), bool(met and prev_in is not True)
    if kind == "new_listings":
        # First run / no previous snapshot: baseline only, never
        # alert — the detector's empty-before rule.
        if previous is None or (prev_text is None and not (previous or {}).get("elements")):
            return None, "observed", False
        if obs.text_excerpt is None:
            return None, "observed", False
        prev_elements = (previous or {}).get("elements") or []
        if prev_elements and prev_text is None:
            # Previous snapshot has element names but no text: a
            # listing is new when its name is absent from the text.
            new_items = [line.strip() for line in obs.text_excerpt.splitlines()
                         if line.strip()
                         and line.strip().casefold() not in
                         {str(e).casefold() for e in prev_elements}]
            changed = bool(new_items)
        else:
            changed = obs.text_excerpt != prev_text
        return changed, ("changed" if changed else "unchanged"), bool(changed)
    if kind == "release":
        # A release check is a change test on the observed text: a
        # version string the previous run did not have is a new
        # release. The caller supplies the previous excerpt.
        if obs.text_excerpt is None or prev_text is None:
            # B2: no previous excerpt means the run baselines —
            # never a notify on an unevaluatable first run.
            return None, "observed", False
        changed = obs.text_excerpt != prev_text
        return changed, ("changed" if changed else "unchanged"), bool(changed)
    if kind == "compound":
        operator = str(params.get("operator") or "").strip().lower()
        legs = params.get("conditions")
        if (operator not in ("and", "or") or not isinstance(legs, list)
                or len(legs) < 2 or len(legs) > COMPOUND_MAX_LEGS
                or any(not isinstance(leg, dict) for leg in legs)):
            return None, "observed", False
        # Each leg is evaluated independently, by this same
        # function, against the same observation pair — so a leg
        # the user never stated (or a leg kind this evaluator does
        # not know) can never contribute a met. Legs are
        # normalised to their stored shape first: a leg's spec
        # "kind" must never shadow its stored "condition_type".
        # One exception to the atomic rules: an availability leg
        # inside a compound is a STATE (in stock now?), not a
        # transition. The atomic availability rule fires only on
        # the tick stock flips — but a compound must also fire
        # when stock flipped on an earlier tick and the price
        # drops later (or vice versa); the compound itself
        # provides the change gating (first run baselines, and
        # notify only on the transition into met, below), so a
        # state reading here cannot alert on a product that was
        # always in stock and always cheap.
        stored_legs = [_compound_leg_to_stored(leg) for leg in legs]
        if any(leg_type in ("compound", "daily_price")
               for leg_type, _ in stored_legs):
            return None, "observed", False
        leg_mets: list[bool | None] = []
        for leg_type, leg_params in stored_legs:
            leg_condition = {"condition_type": leg_type,
                             "condition_params": leg_params}
            if leg_type == "availability":
                leg_met, _, _ = evaluate_observation_condition(
                    obs, leg_condition, None)
            else:
                leg_met, _, _ = evaluate_observation_condition(
                    obs, leg_condition, previous)
            leg_mets.append(leg_met)
        met = _combine_compound(operator, leg_mets)
        if met is not True:
            return met, "observed", False
        # Met: notify only on the transition into met. Re-evaluate
        # the compound with the previous observation as the
        # "current" run; a compound that already held on the
        # previous run stays silent. (A change leg such as
        # price_drop can only hold on its change tick, and a state
        # leg such as below_price is determinable from the previous
        # snapshot alone, so the re-evaluation decides correctly.)
        prev_met: bool | None = None
        if previous:
            prev_obs = MonitoringObservation(
                price=(previous or {}).get("price"),
                text_excerpt=(previous or {}).get("text_excerpt")
                or (previous or {}).get("text"))
            prev_mets: list[bool | None] = []
            for leg_type, leg_params in stored_legs:
                leg_condition = {"condition_type": leg_type,
                                 "condition_params": leg_params}
                if leg_type == "availability":
                    leg_met, _, _ = evaluate_observation_condition(
                        prev_obs, leg_condition, None)
                else:
                    leg_met, _, _ = evaluate_observation_condition(
                        prev_obs, leg_condition, {})
                prev_mets.append(leg_met)
            prev_met = _combine_compound(operator, prev_mets)
        return True, "verified", bool(prev_met is not True)
    return None, "observed", False


# ---------------------------------------------------------------------------
# Background execution policy (§7)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BackgroundDecision:
    """Whether a background leg may run, and how."""

    allowed: bool
    mode: str  # "isolated" | "extension_new_tab" | "defer" | "refuse"
    reason: str


def background_browser_decision(*, task_type: TaskType,
                                active_user_task: bool,
                                extension_connected: bool,
                                chromium_available: bool,
                                ) -> BackgroundDecision:
    """Decide how a background browser leg may run.

    * OBSERVATION ticks never need the user's browser: they run
      ``isolated`` (HTTP, then headless Chromium) whether or not a
      user task is active and whether or not the extension is
      connected. If neither Chromium nor the HTTP path can read the
      page, the *observation* fails honestly — this function does not
      decide that; the read does.
    * BROWSER_ACTION / RESEARCH fallback legs need the extension and
      must open a NEW tab, never the user's active tab. While a user
      task is active they are deferred (``defer``) rather than
      yanking the tab; when no user task is active they may run in a
      new tab. When the extension is disconnected they are refused
      with the Chrome requirement (``browser_disconnected``).
    * Every other type needs no browser at all.
    """
    if task_type == TaskType.OBSERVATION:
        return BackgroundDecision(
            allowed=True, mode="isolated",
            reason="observation ticks use the isolated HTTP/headless "
                   "path and never touch the user's browser tab",
        )
    if task_type in (TaskType.BROWSER_ACTION, TaskType.RESEARCH):
        if not extension_connected:
            return BackgroundDecision(
                allowed=False, mode="refuse",
                reason=browser_requirement_text(),
            )
        if active_user_task:
            return BackgroundDecision(
                allowed=False, mode="defer",
                reason="a user browser task is active; a background "
                       "browser leg must not yank the active tab — "
                       "deferred until the user task finishes",
            )
        return BackgroundDecision(
            allowed=True, mode="extension_new_tab",
            reason="background browser leg runs in a new tab, never "
                   "the user's active tab",
        )
    return BackgroundDecision(
        allowed=True, mode="isolated",
        reason=f"{task_type.value} needs no browser leg",
    )
