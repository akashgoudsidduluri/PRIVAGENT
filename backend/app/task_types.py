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

import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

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
        text = (observation.get("text") or "").strip()
        obs.text_excerpt = text[:500] if text else None
        price_info = observation.get("price_info") or {}
        if obs.price is None and price_info.get("price") is not None:
            obs.price = price_info.get("price")
            obs.currency = price_info.get("currency")
            obs.source = price_info.get("source")
        if obs.product_name is None:
            obs.product_name = observation.get("product_name")
        obs.rendered = bool(observation.get("rendered", obs.rendered))
        obs.url = obs.url or observation.get("url")
        obs.ok = True
    if obs.ok:
        obs.status = "observed"
    else:
        obs.status = "unavailable"
        obs.reason = obs.reason or "no observation could be read"
    if previous is not None:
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
        if obs.text_excerpt is not None and prev_text is not None:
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
