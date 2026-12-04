"""Generalized monitoring specification, lifecycle and failure handling.

Stream A — generalized monitoring architecture (§1, §5, §6).

Why this module exists
----------------------
Monitoring used to be price-shaped all the way down: the objective
parser, the orchestration pipeline and the change detector each
hard-coded price conditions (``price_drop`` / ``below_price``), and a
watch was "operational" the moment its row existed — even when the
first observation had never succeeded. A watch for "tell me when
v2.0 of this repo is released" or "alert me when this internship
page lists a new role" had no first-class representation, and a
failed tick was indistinguishable from "nothing changed".

This module is the single home for three things that used to be
implicit:

1. **The structured spec (§1).** A :class:`MonitorSpec` says what is
   watched (``kind`` + ``target``), what is extracted from each
   observation, what condition fires an alert, how often to check,
   what the verified baseline is, what counts as verification, and
   where the notification goes. Prices are one kind among eight;
   no new price-only handler is added anywhere in this stream.
2. **The lifecycle (§5).** ``understand -> validate -> initial
   observation -> verified baseline -> schedule -> observe ->
   validate -> compare -> notify (only when appropriate, into the
   originating conversation) -> persist``, plus pause / resume /
   modify / cancel. A watch whose initial observation failed is
   ``pending_baseline`` (or ``blocked`` on an identity mismatch) —
   never "active with a baseline" — and the state is stored on the
   row, not just in a chat reply.
3. **The failure taxonomy (§6).** :func:`classify_failure` maps a
   failure to exactly one :class:`FailureKind`. An extraction
   failure is never stored as an observation and never overwrites
   a verified baseline; retryable failures are bounded by the
   existing 5-strike rule; authentication / permission failures
   stop the watch at once instead of burning five ticks.

Design decisions (defended in the Stream A report)
--------------------------------------------------
* **Spec stored as JSON on the mission row** (``spec_json`` column,
  added idempotently — the same PRAGMA/ALTER TABLE pattern Stream C
  uses, so ``db.py`` itself is untouched). Alternative: a new
  ``monitor_specs`` table. Rejected: the spec is 1:1 with a mission
  and every existing query reads ``monitoring_missions``; a second
  table would double every read/write and every migration.
* **Stored ``condition_type`` stays the detector's vocabulary**
  (the canonical seven in ``CANONICAL_CONDITION_TYPES``:
  ``price_drop``, ``below_price``, ``daily_price``,
  ``availability``, ``release``, ``new_listings``, ``text_change``;
  ``regex`` / ``element`` are legacy stored types no resolver
  produces). The spec's ``kind`` (price / stock / release /
  …) is the *user-facing* objective; the stored condition is the
  *evaluation* rule. This keeps :mod:`app.change_detector` — and
  its 200+ existing assertions — the single evaluator instead of
  forking a second one. ``task_types.evaluate_observation_condition``
  evaluates the same canonical seven (plus documented legacy
  aliases); the agreement test pins the two vocabularies together.
* **``deadline`` is not a watch condition.** "Remind me before the
  5 Dec deadline" needs a scheduled reminder, not a page poll.
  :func:`resolve_spec_condition` raises a validation error that
  names the scheduled-reminder route instead of inventing a price
  condition for it (the old orchestration behaviour, kept).
* **``email_event`` is not a ``monitoring_missions`` watch.** It
  routes to the existing email-mission machinery; the spec records
  the route so a caller can tell the two apart.
* **Baseline status is a stored column, not a derived guess.**
  Deriving "has baseline" from ``last_state_hash`` alone conflates
  "never observed" with "observed an empty page". The column
  distinguishes ``pending`` / ``verified`` / ``blocked``.
* **No retrieval code lives here.** Fetching (HTTP, browser
  render, extension observation) stays in :mod:`app.monitor_check`,
  :mod:`app.browser_read` and :mod:`app.monitoring_scheduler`;
  this module classifies their failures and records lifecycle
  state. That is the boundary the parallel streams share: this
  stream owns spec / lifecycle / failure classification only.

Boundaries / non-goals
----------------------
* C1 (dummy DB), C2 (silent mock fallback), C3 (WebSocket auth),
  H3 (OAuth :8000), H4 (connector health), H6 (email auto-trash)
  are NOT fixed here — the forthcoming 25-finding work owns them.
  This module touches none of their code paths. The one contact
  point is :func:`classify_failure`'s ``provider_unavailable``
  kind, which a C2 fix can raise into instead of silently
  returning mock output; until then it classifies provider-shaped
  errors only when they are actually raised.
* Retrieval, routing (``objective.py`` / ``intent_router.py``)
  and auth are not edited by this stream.

Canonical condition schema (Stream 2 / B2)
-------------------------------------------
The authoritative representation is the STORED condition:
``(condition_type, condition_params)`` on the mission row, where
``condition_type`` is one of the seven atomic kinds in
``CANONICAL_CONDITION_TYPES`` or the ``compound`` wrapper (see
below), and ``condition_params`` carries exactly the params the
detector reads (``threshold`` / ``min_percent`` / ...). The
user-facing spec condition (``MonitorSpec.condition``: ``kind`` /
``value`` / ``operator``) is INPUT ONLY: exactly one translation
layer — :func:`resolve_spec_condition` — maps it onto the stored
shape, and :func:`monitoring_orchestration.resolve_condition`
delegates to it, so the two can never drift apart. ``task_types``
is stdlib-only and cannot import this module; it duplicates the
seven-kind set and the alias maps, and the agreement tests pin
the duplicates (see ``tests/test_b2_b9_conditions.py``). The two
evaluators — :func:`change_detector._triggered` (the mission tick
path) and :func:`task_types.evaluate_observation_condition` (the
scheduled-job observation path) — evaluate the same canonical
kinds with the same semantics (first-run baselining, state vs
change legs, dedup); a kind neither understands evaluates to
"cannot evaluate", never a false met.

Legacy rows: older stored shapes (``percent_discount`` /
``price_below`` / ``in_stock`` / ``website_change`` stored types,
``percent`` / ``value`` / ``price`` params) are normalised by
:func:`normalize_stored_condition` — at evaluation time in the
detector, and permanently by :func:`migrate_legacy_conditions`.
``regex`` / ``element`` are legacy stored types no resolver
produces: the detector still evaluates them (they exist in old
rows), the ``task_types`` evaluator reports them as
cannot-evaluate, and no new watch may be created with them.
``email_intelligence`` is not a condition at all — it marks an
email-mission mirror row and is never normalised or evaluated
as one.

Compound conditions (Stream 2 / B9)
------------------------------------
A compound is a ``compound`` wrapper over 2–5 canonical ATOMIC
legs: ``{"kind": "compound", "operator": "and"|"or",
"conditions": [...]}`` in spec vocabulary, stored as
``condition_type="compound"`` with
``condition_params={"operator": ..., "conditions":
[{"condition_type": ..., "condition_params": {...}}, ...]}``.
Each leg is evaluated independently by the same atomic
evaluator; the compound combines them with three-valued boolean
logic (an unevaluatable leg propagates as "cannot evaluate"
unless the other legs already decide the result). Nesting,
``daily_price`` legs (a digest is a report, not a boolean) and
deadline / email legs are rejected. A compound is a CHANGE
condition: the first run baselines and never fires (its legs
include change / transition legs), and it fires once per genuine
change — the detector records the last compound verdict in
``last_condition_met`` so a price that dips below, rises above,
and dips below again to the same state still re-fires, which a
state-digest dedup would swallow.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from . import db

# ---------------------------------------------------------------------------
# Objective kinds (§1) — what the user wants watched.
# ---------------------------------------------------------------------------

OBJECTIVE_KINDS = (
    "price",            # a product price (drop / below / any change / daily)
    "stock",            # availability: out-of-stock -> in-stock
    "website_change",   # public page content changed
    "results",          # a results / status page changed (e.g. university results)
    "listings",         # new items on a listing/search page (internships, jobs)
    "release",          # a new release/version of a project (e.g. GitHub releases)
    "deadline",         # an application deadline approaching (NOT a watch)
    "email_event",      # an authorised email event (NOT a web watch)
)

# Extraction fields each kind needs from an observation. The
# observation itself is the generic shape monitor_check returns
# (text, elements, price, price_info, product_name); the spec says
# which of those fields the condition actually reads, so a later
# retrieval change (API -> HTTP -> DOM -> a11y -> OCR) knows what it
# must still produce. No kind depends on a hardcoded selector.
EXTRACTION_FIELDS: dict[str, list[str]] = {
    "price": ["price", "product_name"],
    "stock": ["text", "elements"],
    "website_change": ["text"],
    "results": ["text", "elements"],
    "listings": ["elements", "text"],
    "release": ["text", "elements"],
    "deadline": ["text"],
    "email_event": ["text"],
}

# ---------------------------------------------------------------------------
# Failure taxonomy (§6). Exactly one kind per failure; the scheduler
# and the detector agree on these strings.
# ---------------------------------------------------------------------------

#: The watch is healthy; nothing changed. Not a failure — listed
#: here so callers can map every tick outcome through one function.
NO_CHANGE = "no_change"
CONDITION_SATISFIED = "condition_satisfied"
EXTRACTION_FAILURE = "extraction_failure"
WEBSITE_UNAVAILABLE = "website_unavailable"
BROWSER_DISCONNECTED = "browser_disconnected"
AUTHENTICATION_REQUIRED = "authentication_required"
PROVIDER_UNAVAILABLE = "provider_unavailable"
PERMISSION_REQUIRED = "permission_required"
TEMPORARY_NETWORK_FAILURE = "temporary_network_failure"
INVALID_TARGET = "invalid_target"

FAILURE_KINDS = (
    NO_CHANGE, CONDITION_SATISFIED, EXTRACTION_FAILURE,
    WEBSITE_UNAVAILABLE, BROWSER_DISCONNECTED,
    AUTHENTICATION_REQUIRED, PROVIDER_UNAVAILABLE,
    PERMISSION_REQUIRED, TEMPORARY_NETWORK_FAILURE, INVALID_TARGET,
)

#: Failures that may recover on a later tick — bounded by the
#: existing 5-consecutive-failure rule, never infinite.
RETRYABLE_KINDS = frozenset({
    EXTRACTION_FAILURE, WEBSITE_UNAVAILABLE, BROWSER_DISCONNECTED,
    PROVIDER_UNAVAILABLE, TEMPORARY_NETWORK_FAILURE,
})

#: Failures that are a stable fact about the target or the
#: credentials — retrying the same check cannot fix them, so the
#: watch stops at once (with a recorded event) instead of burning
#: five ticks.
PERMANENT_KINDS = frozenset({
    AUTHENTICATION_REQUIRED, PERMISSION_REQUIRED, INVALID_TARGET,
})


def classify_failure(reason: Any) -> str:
    """Map an exception / reason string to one :data:`FAILURE_KINDS`.

    Classification is by the failure's *cause*, never by where it
    was raised: an HTTP 401 is authentication whether it came from
    the HTTP fetch or the browser render, and a DNS failure is a
    temporary network failure in both. Order matters — the most
    specific patterns first (auth before generic HTTP, "no
    Chromium" before generic browser).
    """
    text = str(reason or "").lower()
    if not text:
        return EXTRACTION_FAILURE
    if any(p in text for p in (
            "http 401", "401 unauthorized", "unauthorized",
            "token refresh", "no active mail account",
            "authentication required", "login required",
            "sign in required", "sign-in required")):
        return AUTHENTICATION_REQUIRED
    if any(p in text for p in (
            "http 403", "403 forbidden", "forbidden",
            "permission required", "access denied",
            "allow-list", "allowlist", "not allowed")):
        return PERMISSION_REQUIRED
    if any(p in text for p in (
            "does not resolve", "name not resolved", "err_name_not_resolved",
            "name or service not known", "nodename nor servname",
            "getaddrinfo", "dns", "temporary failure in name resolution",
            "connection refused", "connection reset", "timed out",
            "timeout", "timedout", "network unreachable",
            "temporary network", "err_connection_")):
        return TEMPORARY_NETWORK_FAILURE
    if any(p in text for p in (
            "http 404", "404 not found", "http 410", "410 gone",
            "site can", "could not load the page",
            "website unavailable", "page not found")):
        return WEBSITE_UNAVAILABLE
    if any(p in text for p in (
            "http 503", "http 500", "http 502", "http 504",
            "service unavailable", "bad gateway", "gateway timeout")):
        # A 5xx from the site is the site being unavailable right
        # now; the bounded retry rule decides whether it persists.
        return WEBSITE_UNAVAILABLE
    if any(p in text for p in (
            "refused", "refuse", "invalid url", "disallowed scheme",
            "private", "loopback", "ssrf", "non-html",
            "unparseable json", "no product from")):
        return INVALID_TARGET
    # Browser / provider causes rank AFTER the HTTP cause above:
    # a combined failure message ("HTTP read failed (503);
    # browser read failed (no Chromium)") names the site failure
    # first, and the fallback's unavailability second. The primary
    # cause is the site, not the fallback.
    if any(p in text for p in (
            "extension_disconnected", "extension disconnected",
            "no extension connected", "browser disconnected",
            "extension socket")):
        return BROWSER_DISCONNECTED
    if any(p in text for p in (
            "no chromium", "no browser", "browser read unavailable",
            "browser render failed to start",
            "provider unavailable", "provider_unavailable",
            "mock provider", "no provider")):
        return PROVIDER_UNAVAILABLE
    if any(p in text for p in (
            "extraction", "no usable content", "empty page",
            "no price field", "could not parse")):
        return EXTRACTION_FAILURE
    return EXTRACTION_FAILURE


def validate_observation(observation: dict[str, Any] | None) -> tuple[bool, str, str]:
    """Is this observation usable as a baseline / comparison input?

    Returns ``(ok, kind, reason)``. An observation with no text, no
    elements and no structured price carries no information about
    the page — treating it as a genuine observation would overwrite
    a verified baseline with an empty state and could fake a
    "change" (or hide one) on the next tick. Such an observation is
    an :data:`EXTRACTION_FAILURE`, and the caller must record the
    failure, never persist the state.

    Phase 2 item 2.2 (P2-17 / S7-3/F3, S4-08/09): the price also
    counts from ``price_info`` (raw fetch observations carry it
    there, not top-level), a parsed ``page_title`` counts as usable
    content (a title check on a minimal page), and error-page text
    is rejected as a baseline — a leading HTTP status / error title
    at any length, or an error phrase in a short (<500-char) text.
    A long real article that merely mentions an error phrase is
    not rejected. No minimum-length rule: 1-char text is a
    legitimate change signal (see the note in the body).
    Gateway draft (gemma-4-31b-it, p2-22) applied with two fixes:
    the leading-status check uses a word-boundary regex, not
    startswith (a page starting "4040 items" is not an error page),
    and the draft's <3-char rule was dropped after Gate A showed
    it breaks the detector's pinned 1-char change tests.
    """
    if not isinstance(observation, dict):
        return False, EXTRACTION_FAILURE, "observation is missing (no data returned)"
    text = str(observation.get("text") or "").strip()
    elements = observation.get("elements") or []
    title = str(observation.get("page_title") or "").strip()
    price = observation.get("price")
    if price is None:
        price_info = observation.get("price_info")
        if isinstance(price_info, dict):
            price = price_info.get("price")
    if not text and not elements and price is None and not title:
        return False, EXTRACTION_FAILURE, (
            "observation carried no usable content "
            "(empty text, no elements, no structured price)")
    # NOTE (2.2 Gate A): no minimum-length rule here. A 1-char text
    # ("A" -> "B") is a legitimate change signal — the detector's
    # own tests pin it — so short-but-real text stays valid at this
    # layer. The "x"-as-baseline concern is handled where baselines
    # are taken: a price condition with no price never verifies
    # (orchestration baseline gate + _record_monitor_success gate),
    # and error-page text is rejected below.
    content_to_check = text if text else title
    if content_to_check:
        head = content_to_check[:120]
        if re.search(r"^\s*(404|403|500|502|503|504)\b", head, re.IGNORECASE) \
                or re.search(
                    r"^\s*(page\s+not\s+found|not\s+found|forbidden|"
                    r"access\s+denied|service\s+unavailable|bad\s+gateway|"
                    r"gateway\s+timeout|internal\s+server\s+error)\b",
                    head, re.IGNORECASE):
            return False, EXTRACTION_FAILURE, (
                "observation is an error page (detected by prefix)")
        if len(content_to_check) < 500:
            low = content_to_check.lower()
            if any(phrase in low for phrase in (
                    "404 not found", "page not found",
                    "this page isn't available", "site can't be reached",
                    "this site can't be reached", "access denied",
                    "forbidden")):
                return False, EXTRACTION_FAILURE, (
                    "observation is an error page (detected by phrase)")
    return True, NO_CHANGE, ""


# ---------------------------------------------------------------------------
# Structured spec (§1)
# ---------------------------------------------------------------------------

class SpecValidationError(ValueError):
    """The spec is invalid, or the objective is not a watch at all.

    ``route`` names where the request belongs instead when known
    (``"scheduled_reminder"`` for deadlines, ``"email_mission"``
    for email events) — the caller can redirect honestly instead
    of failing with a bare error.
    """

    def __init__(self, message: str, *, route: str | None = None) -> None:
        super().__init__(message)
        self.route = route


@dataclass
class MonitorSpec:
    """The structured specification of one monitoring objective.

    ``kind`` is the user-facing objective; ``condition`` is the
    alert rule in the objective vocabulary (``kind``/``value``/
    ``operator``); ``stored_condition`` is the detector vocabulary
    (``condition_type``/``condition_params``) it maps to.
    ``baseline`` records the verified baseline (or its absence);
    ``verification`` records what the baseline had to satisfy;
    ``notification`` records where alerts go — always the
    originating conversation (``chat_id``), never a global sink.
    """

    kind: str
    title: str
    target_url: str | None = None
    extraction: dict[str, Any] = field(default_factory=dict)
    condition: dict[str, Any] = field(default_factory=dict)
    stored_condition_type: str = "text_change"
    stored_condition_params: dict[str, Any] = field(default_factory=dict)
    interval_seconds: int = 300
    baseline: dict[str, Any] = field(default_factory=lambda: {"status": "pending"})
    verification: dict[str, Any] = field(default_factory=dict)
    notification: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MonitorSpec":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        cleaned = {k: v for k, v in (data or {}).items() if k in known}
        # B2: a spec read back from storage is normalised the same
        # way a fresh one is — a legacy stored type / param on an
        # old row never reaches an evaluator unnormalised.
        if cleaned.get("stored_condition_type") is not None or \
                cleaned.get("stored_condition_params") is not None:
            ntype, nparams = normalize_stored_condition(
                cleaned.get("stored_condition_type") or "text_change",
                cleaned.get("stored_condition_params") or {})
            cleaned["stored_condition_type"] = ntype
            cleaned["stored_condition_params"] = nparams
        if isinstance(cleaned.get("condition"), dict):
            norm = normalize_spec_condition(cleaned["condition"])
            if norm is not None:
                cleaned["condition"] = norm
        return cls(**cleaned)


# ---------------------------------------------------------------------------
# Canonical stored condition vocabulary (H6 follow-up / vocab
# unification). The stored ``condition_type`` on a mission row is the
# DETECTOR's vocabulary — the seven kinds in
# :data:`CANONICAL_CONDITION_TYPES` — and it is canonical:
# ``resolve_spec_condition`` below (and
# ``monitoring_orchestration.resolve_condition``) map every
# user-facing spec kind to one of these, and
# ``task_types.evaluate_observation_condition`` evaluates exactly
# these (plus the legacy aliases in
# ``task_types.CONDITION_KIND_ALIASES``). The spec condition ``kind``
# is user-facing input; the stored type is what gets evaluated.
# ``regex`` / ``element`` are older stored types no resolver
# produces; the evaluator returns "cannot evaluate" for them, never
# a false met. ``task_types`` is stdlib-only and cannot import this
# module, so it duplicates the kind set — see its comment — and
# ``tests/test_condition_vocab_canonical.py`` asserts the two agree.
# ---------------------------------------------------------------------------

#: The canonical stored (detector) condition types. Every value of
#: :func:`resolve_spec_condition` is one of these.
CANONICAL_CONDITION_TYPES = frozenset({
    "below_price", "price_drop", "daily_price", "availability",
    "text_change", "new_listings", "release",
})

#: User-facing spec condition kind -> canonical stored type.
#: :func:`resolve_spec_condition` implements exactly this map
#: (with the per-kind param builders below it); the agreement test
#: asserts they never drift apart.
SPEC_CONDITION_KIND_TO_STORED: dict[str, str] = {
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

# ---------------------------------------------------------------------------
# Canonical condition schema (Stream 2 / B2): legacy aliases and
# normalisation. The maps below are the INPUT side of the one
# translation layer; :func:`resolve_spec_condition` is the layer
# itself. ``task_types`` duplicates the stored-type alias map and
# the param aliases (it cannot import this module); the agreement
# tests in ``tests/test_b2_b9_conditions.py`` pin the duplicates.
# ---------------------------------------------------------------------------

#: Max legs in one compound condition (B9). A compound is a
#: user-stated AND/OR of atomic conditions, not a general
#: expression tree — nesting is rejected, and 5 legs is the
#: bound a human can still read back.
COMPOUND_MAX_LEGS = 5

#: Spec-condition-kind aliases -> the canonical spec kind they
#: mean. Input-only: resolvers normalise through this map first,
#: then the canonical map above. Never stored.
SPEC_CONDITION_KIND_ALIASES: dict[str, str] = {
    "below": "absolute_price",
    "price_below": "absolute_price",
    "percent_drop": "percent_discount",
    "drop_percent": "percent_discount",
    "in_stock": "availability",
    "any_change": "website_change",
    "change": "website_change",
    "github_release": "release",
}

#: Stored-condition-type aliases -> the canonical stored type.
#: These are shapes older rows / older callers stored; the
#: detector and the evaluators normalise them before any
#: evaluation, and :func:`migrate_legacy_conditions` rewrites
#: them permanently. ``price_change`` is deliberately ABSENT: it
#: is a spec kind, not a stored type — no resolver produces it as
#: a stored type, so a row carrying it is unknown, not legacy.
#: ``regex`` / ``element`` / ``email_intelligence`` are likewise
#: ABSENT: regex/element are legacy types that pass through
#: unchanged (see :func:`normalize_stored_condition`), and
#: email_intelligence is a mirror marker, not a condition.
STORED_CONDITION_TYPE_ALIASES: dict[str, str] = {
    "below": "below_price",
    "price_below": "below_price",
    "percent_discount": "price_drop",
    "percent_drop": "price_drop",
    "drop_percent": "price_drop",
    "in_stock": "availability",
    "stock": "availability",
    "website_change": "text_change",
    "any_change": "text_change",
    "change": "text_change",
    "new_release": "release",
    "github_release": "release",
}

#: Param-name aliases per canonical stored type: old param names
#: rewritten to the canonical param on normalisation. The
#: canonical name wins when both are present.
STORED_PARAM_ALIASES: dict[str, dict[str, str]] = {
    "below_price": {"value": "threshold", "price": "threshold"},
    "price_drop": {"percent": "min_percent", "value": "min_percent",
                   "drop_percent": "min_percent"},
}

#: Stored types that are legacy but still evaluatable by the
#: detector (they exist in old rows; no resolver produces them).
LEGACY_EVALUATABLE_TYPES = frozenset({"regex", "element"})


def normalize_stored_condition(condition_type: Any,
                               condition_params: Any = None,
                               ) -> tuple[str, dict]:
    """Normalise a stored (condition_type, condition_params) pair.

    Legacy stored types and param names are rewritten to the
    canonical vocabulary; canonical pairs pass through unchanged
    (idempotent — normalising twice is a no-op). A ``compound``
    wrapper is normalised leg by leg, recursively. ``regex`` /
    ``element`` (legacy) and ``email_intelligence`` (mirror
    marker) pass through unchanged; unknown types pass through
    unchanged too — normalisation never invents a condition, it
    only rewrites known aliases. Use
    :func:`stored_condition_evaluatable` to tell whether the
    result can actually be evaluated.
    """
    ctype = str(condition_type or "text_change").strip().lower()
    params = dict(condition_params or {}) if isinstance(condition_params, dict) else {}
    if ctype == "compound":
        legs = params.get("conditions") or []
        norm_legs: list[dict[str, Any]] = []
        for leg in legs if isinstance(legs, list) else []:
            if not isinstance(leg, dict):
                continue
            leg_type = str(leg.get("condition_type") or leg.get("kind")
                           or leg.get("type") or "")
            leg_params = dict(leg.get("condition_params") or {})
            for key, value in leg.items():
                if key not in ("condition_type", "kind", "type", "condition_params"):
                    leg_params.setdefault(key, value)
            ntype, nparams = normalize_stored_condition(leg_type, leg_params)
            norm_leg: dict[str, Any] = {"condition_type": ntype,
                                         "condition_params": nparams}
            if leg.get("kind"):
                norm_leg["kind"] = leg["kind"]
            norm_legs.append(norm_leg)
        out = dict(params)
        out["conditions"] = norm_legs
        return "compound", out
    ctype = STORED_CONDITION_TYPE_ALIASES.get(ctype, ctype)
    for old, new in STORED_PARAM_ALIASES.get(ctype, {}).items():
        if old in params:
            if new not in params:
                params[new] = params.pop(old)
            else:
                params.pop(old)
    if ctype == "price_drop" and "min_percent" not in params:
        # A stored price_change row (or a bare price_drop) means
        # "any drop fires" — the same 0 the resolver stores.
        params["min_percent"] = 0
    return ctype, params


def normalize_spec_condition(condition: dict | None) -> dict | None:
    """Normalise a spec-vocabulary condition dict (aliases only).

    Rewrites spec-kind aliases to their canonical spec kind and
    recurses into compound legs. The returned dict keeps every
    other key (``value`` / ``operator`` / ``conditions``) as-is.
    Returns None for a falsy input.
    """
    if not condition:
        return None
    if not isinstance(condition, dict):
        return condition
    out = dict(condition)
    kind = str(condition.get("kind") or "").strip()
    if kind == "compound":
        legs = condition.get("conditions") or []
        out["conditions"] = [normalize_spec_condition(leg) if isinstance(leg, dict) else leg
                             for leg in legs] if isinstance(legs, list) else legs
        return out
    out["kind"] = SPEC_CONDITION_KIND_ALIASES.get(kind, kind)
    return out


def stored_condition_evaluatable(condition_type: str,
                                 condition_params: dict | None) -> tuple[bool, str]:
    """Can this (normalised) stored condition actually be evaluated?

    Returns ``(True, "")`` or ``(False, reason)``. Unknown types
    and missing required params are not evaluatable — the caller
    (migration, or a watch-creation guard) must report them, never
    silently store a condition that can never fire.
    """
    ctype = str(condition_type or "").strip().lower()
    params = condition_params or {}
    if ctype == "compound":
        operator = str(params.get("operator") or "").strip().lower()
        legs = params.get("conditions") or []
        if operator not in ("and", "or"):
            return False, "compound condition needs operator 'and' or 'or'"
        if not isinstance(legs, list) or len(legs) < 2:
            return False, "compound condition needs at least 2 legs"
        if len(legs) > COMPOUND_MAX_LEGS:
            return False, f"compound condition has more than {COMPOUND_MAX_LEGS} legs"
        for leg in legs:
            if not isinstance(leg, dict):
                return False, "compound leg is not a condition object"
            leg_type = str(leg.get("condition_type") or "")
            if leg_type == "compound":
                return False, "compound conditions cannot nest"
            if leg_type == "daily_price":
                return False, "daily_price cannot be a leg of a compound condition"
            ok, reason = stored_condition_evaluatable(
                leg_type, dict(leg.get("condition_params") or {}))
            if not ok:
                return False, f"compound leg {leg_type!r}: {reason}"
        return True, ""
    if ctype in CANONICAL_CONDITION_TYPES or ctype in LEGACY_EVALUATABLE_TYPES:
        if ctype == "below_price" and params.get("threshold") is None:
            return False, "below_price needs a threshold"
        return True, ""
    if ctype == "email_intelligence":
        return False, "email_intelligence is a mirror marker, not a condition"
    return False, f"unknown stored condition type {ctype!r}"


def migrate_legacy_conditions(*, db_path: str | None = None) -> dict[str, Any]:
    """Rewrite legacy stored conditions on mission rows, in place.

    For every ``monitoring_missions`` row: normalise
    ``(condition_type, condition_params)`` with
    :func:`normalize_stored_condition` and, when a ``spec_json``
    exists, its ``condition`` (spec-kind aliases) and stored
    fields too. Rows already canonical are counted, not touched.
    Email-mission mirrors (``condition_type="email_intelligence"``)
    are skipped — they are not conditions. Rows whose normalised
    form is still not evaluatable (unknown type, missing required
    param) are left untouched and reported under ``"skipped"`` so
    a human can fix or delete them; the migration never invents
    a threshold or a condition. Idempotent: running it twice
    migrates 0 rows the second time.

    Returns ``{"migrated": n, "already_canonical": n,
    "skipped": [{"mission_id", "reason"}], "rows": [{"mission_id",
    "from": (type, params), "to": (type, params)}]}``.
    """
    ensure_monitoring_spec_schema(db_path)
    db.init_db(db_path)
    report: dict[str, Any] = {"migrated": 0, "already_canonical": 0,
                              "skipped": [], "rows": []}
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id, condition_type, condition_params, spec_json "
            "FROM monitoring_missions").fetchall()
        for row in rows:
            mission_id = row["id"]
            ctype = row["condition_type"]
            if ctype == "email_intelligence":
                report["skipped"].append(
                    {"mission_id": mission_id,
                     "reason": "email_intelligence mirror marker, not a condition"})
                continue
            try:
                params = json.loads(row["condition_params"] or "{}")
            except Exception:
                params = {}
            if not isinstance(params, dict):
                params = {}
            ntype, nparams = normalize_stored_condition(ctype, params)
            # Evaluatable first: an unknown type or a missing
            # required param is skipped and reported even when
            # normalisation changed nothing — it is not canonical,
            # it is broken.
            ok, reason = stored_condition_evaluatable(ntype, nparams)
            if not ok:
                report["skipped"].append(
                    {"mission_id": mission_id,
                     "reason": f"normalised to {ntype!r} but not evaluatable: {reason}"})
                continue
            spec_changed = False
            new_spec_json: str | None = None
            raw_spec = row["spec_json"]
            if raw_spec:
                try:
                    spec_data = json.loads(raw_spec)
                except Exception:
                    spec_data = None
                if isinstance(spec_data, dict):
                    norm_cond = normalize_spec_condition(spec_data.get("condition"))
                    if norm_cond is not None and norm_cond != spec_data.get("condition"):
                        spec_data["condition"] = norm_cond
                        spec_changed = True
                    if (spec_data.get("stored_condition_type") != ntype
                            or spec_data.get("stored_condition_params") != nparams):
                        spec_data["stored_condition_type"] = ntype
                        spec_data["stored_condition_params"] = nparams
                        spec_changed = True
                    if spec_changed:
                        new_spec_json = json.dumps(spec_data)
            changed = (ntype != ctype or nparams != params or spec_changed)
            if not changed:
                report["already_canonical"] += 1
                continue
            conn.execute(
                "UPDATE monitoring_missions SET condition_type=?, "
                "condition_params=? WHERE id=?",
                (ntype, json.dumps(nparams), mission_id))
            if new_spec_json is not None:
                conn.execute(
                    "UPDATE monitoring_missions SET spec_json=? WHERE id=?",
                    (new_spec_json, mission_id))
            report["migrated"] += 1
            report["rows"].append(
                {"mission_id": mission_id,
                 "from": (ctype, params), "to": (ntype, nparams)})
        conn.commit()
    return report


# Spec condition kind -> stored (condition_type, params builder).
# "deadline" and "email_event" are deliberately absent: they are not
# web watches and resolve_spec_condition refuses them with a route.
_SPEC_CONDITIONS: dict[str, Any] = {}


def _spec_condition_percent_discount(value: Any) -> tuple[str, dict]:
    if value is None:
        raise SpecValidationError("percent_discount condition needs a percent value")
    return "price_drop", {"min_percent": float(value)}


def _spec_condition_absolute_price(value: Any, operator: str) -> tuple[str, dict]:
    if value is None:
        raise SpecValidationError("absolute_price condition needs a price value")
    if operator and operator not in ("below", "<", "<=", "under"):
        raise SpecValidationError(
            f"absolute_price with operator {operator!r} cannot be stored: "
            "this schema only watches for the price falling below a threshold")
    return "below_price", {"threshold": float(value)}


def _resolve_compound_condition(condition: dict) -> tuple[str, dict]:
    """Resolve a compound spec condition to its stored form (B9).

    ``{"kind": "compound", "operator": "and"|"or", "conditions":
    [atomic, ...]}`` -> ``("compound", {"operator": ...,
    "conditions": [{"kind": <canonical spec kind>,
    "condition_type": <canonical stored type>,
    "condition_params": {...}}, ...]})``. Each leg goes through
    :func:`resolve_spec_condition` itself, so leg aliases and
    leg validation are the same as for a top-level condition.
    Rejects nesting, ``daily_price`` legs (a digest is a report,
    not a boolean), deadline / email legs, and <2 / >5 legs.
    """
    operator = str(condition.get("operator") or "").strip().lower()
    if operator not in ("and", "or"):
        raise SpecValidationError(
            "compound condition needs operator 'and' or 'or'")
    legs = condition.get("conditions") or []
    if not isinstance(legs, list) or len(legs) < 2:
        raise SpecValidationError(
            "compound condition needs at least 2 conditions")
    if len(legs) > COMPOUND_MAX_LEGS:
        raise SpecValidationError(
            f"compound condition has more than {COMPOUND_MAX_LEGS} legs")
    resolved_legs: list[dict[str, Any]] = []
    for leg in legs:
        if not isinstance(leg, dict):
            raise SpecValidationError(
                "compound leg must be a condition object")
        leg_kind = str(leg.get("kind") or "").strip()
        if leg_kind == "compound":
            raise SpecValidationError(
                "compound conditions cannot nest")
        if leg_kind in ("daily_price",):
            raise SpecValidationError(
                "daily_price cannot be a leg of a compound condition: "
                "a digest is a report, not a boolean")
        if leg_kind in ("deadline", "email_event"):
            raise SpecValidationError(
                f"{leg_kind} cannot be a leg of a compound condition")
        leg_type, leg_params = resolve_spec_condition(leg)
        resolved_legs.append({
            "kind": SPEC_CONDITION_KIND_ALIASES.get(leg_kind, leg_kind),
            "condition_type": leg_type,
            "condition_params": leg_params,
        })
    return "compound", {"operator": operator, "conditions": resolved_legs}


def resolve_spec_condition(condition: dict | None) -> tuple[str, dict] | None:
    """Map a spec condition to (condition_type, condition_params).

    Returns None when no condition was given (the caller must ask,
    not guess). Raises :class:`SpecValidationError` on an unknown
    kind, on a deadline (route: scheduled reminder) and on an
    email event (route: email mission). The ONE translation layer
    for spec -> stored conditions: :func:`app.monitoring_orchestration.resolve_condition`
    delegates here, and :func:`app.task_types.evaluate_observation_condition`
    evaluates exactly the stored shapes this returns (plus the
    documented legacy aliases). Spec-kind aliases are normalised
    first (``price_below`` -> ``absolute_price`` ...); a compound
    condition resolves to the ``compound`` wrapper (see
    :func:`_resolve_compound_condition`).
    """
    if not condition:
        return None
    kind = str(condition.get("kind") or "").strip()
    kind = SPEC_CONDITION_KIND_ALIASES.get(kind, kind)
    value = condition.get("value")
    operator = str(condition.get("operator") or "").strip().lower()
    if kind == "compound":
        return _resolve_compound_condition(condition)
    if kind == "percent_discount":
        return _spec_condition_percent_discount(value)
    if kind == "absolute_price":
        return _spec_condition_absolute_price(value, operator)
    if kind == "price_change":
        return "price_drop", {"min_percent": 0}
    if kind == "daily_price":
        return "daily_price", {}
    if kind in ("availability", "stock"):
        return "availability", {}
    if kind in ("website_change", "content_change", "results_change"):
        return "text_change", {}
    if kind == "new_listing":
        return "new_listings", {}
    if kind in ("release", "new_release"):
        return "release", {}
    if kind == "deadline":
        raise SpecValidationError(
            "deadline is not a watch condition: it needs a scheduled "
            "reminder, not a page watch",
            route="scheduled_reminder")
    if kind == "email_event":
        raise SpecValidationError(
            "email events are watched by an email mission, not a web watch",
            route="email_mission")
    raise SpecValidationError(
        f"unknown condition kind {kind!r} (known: percent_discount, "
        "absolute_price, price_change, daily_price, availability, "
        "website_change, new_listing, release, compound, deadline, email_event)")


def _objective_kind_for_condition_kind(cond_kind: str) -> str:
    """The objective kind (``OBJECTIVE_KINDS``) one spec condition
    kind belongs to — used for the extraction fields a condition
    needs. ``absolute_price`` / ``percent_discount`` /
    ``price_change`` / ``daily_price`` are price objectives;
    ``availability`` / ``stock`` are stock; the rest map 1:1."""
    kind = SPEC_CONDITION_KIND_ALIASES.get(cond_kind, cond_kind)
    if kind in ("absolute_price", "percent_discount", "price_change", "daily_price"):
        return "price"
    if kind in ("availability", "stock"):
        return "stock"
    if kind in ("website_change", "content_change"):
        return "website_change"
    if kind == "results_change":
        return "results"
    if kind == "new_listing":
        return "listings"
    if kind in ("release", "new_release"):
        return "release"
    if kind == "deadline":
        return "deadline"
    if kind == "email_event":
        return "email_event"
    return "website_change"


def extraction_fields_for_condition(condition: dict | None) -> list[str]:
    """The extraction fields a condition needs from an observation.

    For a compound (B9) this is the UNION of its legs' fields —
    a stock+price compound needs ``text``/``elements`` (stock)
    AND ``price``/``product_name`` (price); taking only the first
    leg's fields would starve the other leg of its input. Order
    is stable (first-seen) so specs compare equal.
    """
    if not condition:
        return ["text"]
    kind = str(condition.get("kind") or "").strip()
    kind = SPEC_CONDITION_KIND_ALIASES.get(kind, kind)
    if kind == "compound":
        fields: list[str] = []
        for leg in condition.get("conditions") or []:
            if not isinstance(leg, dict):
                continue
            leg_kind = _objective_kind_for_condition_kind(
                str(leg.get("kind") or ""))
            for name in EXTRACTION_FIELDS.get(leg_kind, ["text"]):
                if name not in fields:
                    fields.append(name)
        return fields or ["text"]
    obj_kind = _objective_kind_for_condition_kind(kind)
    return list(EXTRACTION_FIELDS.get(obj_kind, ["text"]))


def _kind_for_objective(objective: Any) -> str:
    """The spec kind for a structured objective (dict or Objective).

    The condition kind decides when it names a non-price objective
    (availability / release / new_listing); otherwise the intent
    decides (monitor_website -> website_change, monitor_new_listings
    -> listings, monitor_inbox -> email_event, monitor_product ->
    price). A deadline condition is a deadline whatever the intent.
    A compound condition (B9) takes the FIRST leg's kind — the
    leg the user stated first — while
    :func:`extraction_fields_for_condition` still covers every
    leg's fields, so no leg is starved of its input.
    """
    if isinstance(objective, dict):
        intent = str(objective.get("primary_intent") or "")
        condition = objective.get("condition") or {}
        entities = objective.get("entities") or {}
    else:
        intent = str(getattr(objective, "primary_intent", "") or "")
        condition = getattr(objective, "condition", None) or {}
        entities = getattr(objective, "entities", None) or {}
    cond_kind = str((condition or {}).get("kind") or "").strip()
    cond_kind = SPEC_CONDITION_KIND_ALIASES.get(cond_kind, cond_kind)
    if cond_kind == "compound":
        for leg in (condition or {}).get("conditions") or []:
            if isinstance(leg, dict) and leg.get("kind"):
                return _objective_kind_for_condition_kind(str(leg["kind"]))
        return "website_change"
    if cond_kind == "deadline":
        return "deadline"
    if cond_kind == "email_event":
        return "email_event"
    if cond_kind in ("availability", "stock"):
        return "stock"
    if cond_kind in ("release", "new_release"):
        return "release"
    if cond_kind == "new_listing":
        return "listings"
    if cond_kind in ("website_change", "content_change", "results_change"):
        return "website_change" if intent != "monitor_product" else "results"
    if intent == "monitor_website":
        return "website_change"
    if intent == "monitor_new_listings":
        return "listings"
    if intent == "monitor_inbox":
        return "email_event"
    if intent == "monitor_product":
        return "price"
    return "website_change"


def validate_spec(spec: MonitorSpec) -> list[str]:
    """Errors in a spec; empty means valid. Never raises."""
    errors: list[str] = []
    if spec.kind not in OBJECTIVE_KINDS:
        errors.append(f"unknown objective kind {spec.kind!r}")
    if spec.kind == "email_event":
        # Email objectives have an account, not a URL.
        if not (spec.notification or {}).get("account_email") and not spec.target_url:
            errors.append("email_event spec needs an account_email or a target")
    elif spec.kind == "deadline":
        errors.append("deadline is not a watch: use a scheduled reminder")
    elif not spec.target_url:
        errors.append("spec needs a target_url to watch")
    elif not re.match(r"^https?://", spec.target_url or ""):
        errors.append(f"target_url must be http(s): {spec.target_url!r}")
    if not spec.title:
        errors.append("spec needs a title")
    if spec.interval_seconds is None or int(spec.interval_seconds or 0) < 60:
        errors.append("interval_seconds must be at least 60")
    elif int(spec.interval_seconds) > 604800:
        errors.append("interval_seconds must be at most 7 days (604800)")
    if spec.kind in EXTRACTION_FIELDS and not spec.extraction:
        errors.append(f"spec needs extraction requirements for kind {spec.kind!r}")
    try:
        resolve_spec_condition(spec.condition or None)
    except SpecValidationError as exc:
        # A deadline/email_event condition is a routing fact, not a
        # spec error when the kind already says so — validate_spec
        # reports the kind mismatch instead of double-reporting.
        if not (spec.kind in ("deadline", "email_event") and exc.route):
            errors.append(str(exc))
    return errors


def spec_from_objective(objective: Any, *, chat_id: str | None = None) -> MonitorSpec:
    """Build the validated spec for a structured objective.

    Raises :class:`SpecValidationError` when the objective cannot
    become a watch (no target, no condition, a deadline, an
    unknown kind). The caller decides the user-facing wording; the
    exception's ``route`` tells it where the request belongs.
    """
    if isinstance(objective, dict):
        raw = objective.get("raw") or ""
        entities = objective.get("entities") or {}
        condition = objective.get("condition") or None
        target_url = objective.get("target_url")
        interval = objective.get("interval_seconds")
    else:
        raw = getattr(objective, "raw", "") or ""
        entities = getattr(objective, "entities", None) or {}
        condition = getattr(objective, "condition", None)
        target_url = getattr(objective, "target_url", None)
        interval = getattr(objective, "interval_seconds", None)
    kind = _kind_for_objective(objective)
    product = str(entities.get("product") or entities.get("query") or "").strip()
    title = product or (target_url or raw or "Watch").strip()
    if kind == "deadline":
        raise SpecValidationError(
            "deadline is not a watch condition: it needs a scheduled "
            "reminder, not a page watch",
            route="scheduled_reminder")
    if kind == "email_event":
        raise SpecValidationError(
            "email events are watched by an email mission, not a web watch",
            route="email_mission")
    if not target_url:
        raise SpecValidationError(
            "cannot build a watch spec: no target URL in the objective")
    resolved = resolve_spec_condition(condition)
    if resolved is None:
        raise SpecValidationError(
            "cannot build a watch spec: no alert condition in the objective")
    condition_type, condition_params = resolved
    interval_seconds = max(60, int(interval or 300))
    spec = MonitorSpec(
        kind=kind,
        title=title,
        target_url=str(target_url),
        extraction={"fields": extraction_fields_for_condition(condition)},
        condition=dict(condition or {}),
        stored_condition_type=condition_type,
        stored_condition_params=dict(condition_params),
        interval_seconds=interval_seconds,
        baseline={"status": "pending"},
        verification={"identity_match": True} if kind == "price" else {},
        notification={"chat_id": chat_id or "default", "channel": "chat"},
    )
    errors = validate_spec(spec)
    if errors:
        raise SpecValidationError("; ".join(errors))
    return spec


# ---------------------------------------------------------------------------
# Stored lifecycle state (§5). Columns are added idempotently to
# monitoring_missions (same pattern as Stream C's
# ensure_stream_c_schema); db.py is untouched. Reads stay defensive
# so a DB without the columns keeps working.
# ---------------------------------------------------------------------------

_SPEC_COLUMNS = [
    ("spec_json", "TEXT"),
    ("baseline_status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("last_failure_kind", "TEXT"),
    ("last_failure_reason", "TEXT"),
    ("last_failure_at", "REAL"),
    # B9: the last compound verdict (1 met / 0 not met, NULL never
    # evaluated). The detector uses it — not the state digest — to
    # dedup compound alerts, so a price that dips below, rises
    # above and dips below again to the same state re-fires.
    ("last_condition_met", "INTEGER"),
]
_SPEC_SCHEMA_DONE: set[str | None] = set()

BASELINE_PENDING = "pending"
BASELINE_VERIFIED = "verified"
BASELINE_BLOCKED = "blocked"


def ensure_monitoring_spec_schema(db_path: str | None = None) -> None:
    """Add the spec/lifecycle columns to monitoring_missions.

    Idempotent and safe to call on every entry point. Existing rows
    get ``baseline_status='pending'`` only when they have no
    recorded state hash; a row that already has a
    ``last_state_hash`` is a verified baseline from before this
    migration, so it is backfilled as ``verified`` — never the
    reverse (a verified baseline must not be demoted to pending by
    a migration).
    """
    resolved = db._get_db_path(db_path)
    if resolved in _SPEC_SCHEMA_DONE:
        return
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        try:
            existing = {r[1] for r in conn.execute(
                "PRAGMA table_info(monitoring_missions)").fetchall()}
        except Exception:
            return
        for name, decl in _SPEC_COLUMNS:
            if name not in existing:
                conn.execute(
                    f"ALTER TABLE monitoring_missions ADD COLUMN {name} {decl}")
        # Backfill: a stored state hash IS a baseline.
        try:
            conn.execute(
                "UPDATE monitoring_missions SET baseline_status='verified' "
                "WHERE baseline_status='pending' AND last_state_hash IS NOT NULL "
                "AND last_state_hash != ''")
        except Exception:
            pass
    _SPEC_SCHEMA_DONE.add(resolved)


def _row_columns(conn: Any, table: str = "monitoring_missions") -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()


def persist_spec(mission_id: str, spec: MonitorSpec, *, db_path: str | None = None) -> None:
    """Store the spec JSON on a mission row (no other field touched)."""
    ensure_monitoring_spec_schema(db_path)
    with db.get_connection(db_path) as conn:
        if "spec_json" not in _row_columns(conn):
            return
        conn.execute("UPDATE monitoring_missions SET spec_json=? WHERE id=?",
                     (json.dumps(spec.to_dict()), mission_id))


def read_spec(mission_id: str, *, db_path: str | None = None) -> MonitorSpec | None:
    """The stored spec for a mission, or None when none was stored."""
    ensure_monitoring_spec_schema(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT spec_json FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone()
    if row is None:
        return None
    try:
        raw = row["spec_json"]
    except (KeyError, IndexError, TypeError):
        return None
    if not raw:
        return None
    try:
        return MonitorSpec.from_dict(json.loads(raw))
    except (ValueError, TypeError):
        return None


def set_baseline_status(mission_id: str, status: str, *, reason: str | None = None,
                        db_path: str | None = None) -> None:
    """Record the baseline state of a mission.

    ``pending`` — the initial observation has not succeeded yet;
    the watch is NOT fully operational and must say so.
    ``verified`` — a real observation was stored as the baseline.
    ``blocked`` — the baseline cannot be taken (e.g. the page's
    product identity does not match the watched product).
    """
    if status not in (BASELINE_PENDING, BASELINE_VERIFIED, BASELINE_BLOCKED):
        raise ValueError(f"unknown baseline status {status!r}")
    ensure_monitoring_spec_schema(db_path)
    with db.get_connection(db_path) as conn:
        if "baseline_status" not in _row_columns(conn):
            return
        conn.execute("UPDATE monitoring_missions SET baseline_status=? WHERE id=?",
                     (status, mission_id))


def get_baseline_status(mission_id: str, *, db_path: str | None = None) -> str:
    """The stored baseline status, defaulting honestly to pending."""
    ensure_monitoring_spec_schema(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT baseline_status, last_state_hash FROM monitoring_missions WHERE id=?",
            (mission_id,)).fetchone()
    if row is None:
        return BASELINE_PENDING
    try:
        status = row["baseline_status"]
    except (KeyError, IndexError, TypeError):
        status = None
    if status:
        return str(status)
    # Pre-migration row without the column value: a stored state
    # hash is a verified baseline, otherwise pending.
    try:
        return BASELINE_VERIFIED if row["last_state_hash"] else BASELINE_PENDING
    except (KeyError, IndexError, TypeError):
        return BASELINE_PENDING


def record_failure(mission_id: str, kind: str, reason: str, *,
                   db_path: str | None = None) -> None:
    """Store the latest failure kind/reason on the mission row.

    Recording a failure never touches ``last_state_hash`` /
    ``last_state_json`` — a failed tick must not overwrite a
    verified baseline with unavailable data.
    """
    ensure_monitoring_spec_schema(db_path)
    with db.get_connection(db_path) as conn:
        cols = _row_columns(conn)
        if not {"last_failure_kind", "last_failure_reason", "last_failure_at"} <= cols:
            return
        conn.execute(
            """UPDATE monitoring_missions
               SET last_failure_kind=?, last_failure_reason=?, last_failure_at=?
               WHERE id=?""",
            (kind, str(reason)[:500], time.time(), mission_id))


def lifecycle_state(row: dict[str, Any] | None) -> str:
    """The user-facing lifecycle state of a mission row.

    ``pending_baseline`` — active but no verified baseline yet
    (initial observation failed or never ran): the watch is
    scheduled and retrying, not operational.
    ``blocked`` — the baseline cannot be taken (identity mismatch).
    Otherwise the stored ``status`` (active / paused / failed /
    cancelled).
    """
    if not row:
        return "unknown"
    status = str(row.get("status") or "active")
    baseline = str(row.get("baseline_status") or "")
    if not baseline:
        baseline = (BASELINE_VERIFIED if row.get("last_state_hash")
                    else BASELINE_PENDING)
    if status == "active" and baseline == BASELINE_BLOCKED:
        return "blocked"
    if status == "active" and baseline == BASELINE_PENDING:
        return "pending_baseline"
    return status


def get_monitor_status(mission_id: str, *, db_path: str | None = None) -> dict[str, Any] | None:
    """Full lifecycle snapshot for one mission (verified by re-read)."""
    ensure_monitoring_spec_schema(db_path)
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["lifecycle_state"] = lifecycle_state(d)
    d["spec"] = read_spec(mission_id, db_path=db_path)
    return d


# ---------------------------------------------------------------------------
# Lifecycle actions (§5): pause / resume / modify / cancel.
# ---------------------------------------------------------------------------

def apply_lifecycle_action(mission_id: str, action: str, *,
                           interval_seconds: int | None = None,
                           condition: dict | None = None,
                           target_url: str | None = None,
                           db_path: str | None = None) -> dict[str, Any]:
    """Pause, resume, modify or cancel one watch, verified by re-read.

    * ``pause`` / ``resume`` / ``cancel`` change only ``status``
      (cancel sets ``cancelled``; the row is kept so the user can
      see what was cancelled — deletion is a separate, explicit
      operation in the companion, not a lifecycle state).
    * ``modify`` changes interval / condition / target in place.
      Changing the *target* invalidates the baseline: the stored
      state hash and state JSON are cleared and the baseline
      returns to ``pending`` — the next tick must re-establish it
      from the new page, never compare the new page against the
      old page's baseline. Changing the *condition* keeps the
      baseline (the page is the same page); changing only the
      interval keeps both the condition and the baseline. A
      modify also keeps the stored ``spec_json`` in sync (B2):
      before this fix the row's condition changed while the spec
      still described the old one. Display metadata on the old
      stored params (``target`` / ``stock_alert``) is preserved
      across a condition change — it is not part of the condition.
    * Email-mission mirrors route through
      ``db.update_email_mission`` (the M4 fix): a status change on
      a mirror must move the real email mission too, or the two
      tables diverge again.
    * A paused / cancelled / failed watch cannot be modified into
      activity by accident: modifying one resumes it only when the
      caller asked for ``resume``; otherwise its status is kept.

    Returns ``{"ok", "mission_id", "lifecycle_state", "reason"}``.
    Every mutation is verified by re-reading the row.
    """
    if action not in ("pause", "resume", "modify", "cancel"):
        return {"ok": False, "mission_id": mission_id,
                "lifecycle_state": "unknown",
                "reason": f"unknown lifecycle action {action!r}"}
    ensure_monitoring_spec_schema(db_path)
    db.init_db(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone()
    if row is None:
        return {"ok": False, "mission_id": mission_id,
                "lifecycle_state": "unknown",
                "reason": f"no watch {mission_id} exists"}
    row = dict(row)

    # Email mirror? Route status changes through the real mission.
    is_email_mirror = False
    try:
        is_email_mirror = db.get_email_mission(mission_id, db_path=db_path) is not None
    except Exception:
        is_email_mirror = False

    new_status: str | None = None
    if action == "pause":
        new_status = "paused"
    elif action == "resume":
        new_status = "active"
    elif action == "cancel":
        new_status = "cancelled"
    elif action == "modify":
        new_status = row.get("status")

    if action == "modify":
        if interval_seconds is not None and int(interval_seconds) < 60:
            return {"ok": False, "mission_id": mission_id,
                    "lifecycle_state": lifecycle_state(row),
                    "reason": "interval_seconds must be at least 60"}
        if condition is not None:
            try:
                resolve_spec_condition(condition)
            except SpecValidationError as exc:
                return {"ok": False, "mission_id": mission_id,
                        "lifecycle_state": lifecycle_state(row),
                        "reason": str(exc)}

    if is_email_mirror and new_status is not None and action in ("pause", "resume", "cancel"):
        # The email mission's own status vocabulary uses
        # "stopped" for cancel; pause/resume map 1:1.
        email_status = {"cancelled": "stopped"}.get(new_status, new_status)
        db.update_email_mission(mission_id, {"status": email_status}, db_path=db_path)
    else:
        with db.get_connection(db_path) as conn:
            if action == "modify":
                sets: list[str] = []
                params: list[Any] = []
                if interval_seconds is not None:
                    sets.append("interval_seconds=?")
                    params.append(int(interval_seconds))
                    sets.append("next_run_at=?")
                    params.append(time.time())
                if condition is not None:
                    ctype, cparams = resolve_spec_condition(condition)
                    # Preserve display metadata from the old stored
                    # params (target / stock_alert are not part of
                    # the condition, but the UI reads them).
                    try:
                        old_params = json.loads(row.get("condition_params") or "{}")
                    except Exception:
                        old_params = {}
                    if isinstance(old_params, dict):
                        for keep in ("target", "stock_alert"):
                            if keep in old_params and keep not in cparams:
                                cparams[keep] = old_params[keep]
                    sets.append("condition_type=?")
                    params.append(ctype)
                    sets.append("condition_params=?")
                    params.append(json.dumps(cparams))
                if target_url is not None:
                    sets.append("target_url=?")
                    params.append(str(target_url))
                if sets:
                    conn.execute(
                        f"UPDATE monitoring_missions SET {', '.join(sets)} WHERE id=?",
                        (*params, mission_id))
                if target_url is not None:
                    # New target, old baseline is meaningless.
                    conn.execute(
                        """UPDATE monitoring_missions
                           SET last_state_hash=NULL, last_state_json=NULL,
                               baseline_status='pending' WHERE id=?""",
                        (mission_id,))
            elif new_status is not None:
                conn.execute("UPDATE monitoring_missions SET status=? WHERE id=?",
                             (new_status, mission_id))
            conn.commit()

    if action == "modify":
        # B2: keep the stored spec_json in sync with the row —
        # interval / condition / target changes apply to both, or
        # the spec describes a watch that no longer exists.
        try:
            spec = read_spec(mission_id, db_path=db_path)
            if spec is not None:
                if interval_seconds is not None:
                    spec.interval_seconds = int(interval_seconds)
                if target_url is not None:
                    spec.target_url = str(target_url)
                if condition is not None:
                    spec.condition = dict(condition)
                    ctype, cparams = resolve_spec_condition(condition)
                    spec.stored_condition_type = ctype
                    spec.stored_condition_params = cparams
                    spec.extraction = {
                        "fields": extraction_fields_for_condition(condition)}
                persist_spec(mission_id, spec, db_path=db_path)
        except Exception:
            pass

    reread = get_monitor_status(mission_id, db_path=db_path)
    if reread is None:
        return {"ok": False, "mission_id": mission_id,
                "lifecycle_state": "unknown",
                "reason": "watch row vanished on re-read"}
    if action in ("pause", "resume", "cancel"):
        expected = {"pause": "paused", "resume": "active",
                    "cancel": "cancelled"}[action]
        # An email mirror reports "stopped" for a cancel.
        actual = reread.get("status")
        if actual not in (expected, "stopped" if action == "cancel" else expected):
            return {"ok": False, "mission_id": mission_id,
                    "lifecycle_state": reread["lifecycle_state"],
                    "reason": f"status is {actual!r} on re-read, expected {expected!r}"}
    if action == "modify":
        if interval_seconds is not None and reread.get("interval_seconds") != int(interval_seconds):
            return {"ok": False, "mission_id": mission_id,
                    "lifecycle_state": reread["lifecycle_state"],
                    "reason": "interval did not persist on re-read"}
        if condition is not None:
            # The stored spec must agree with the row (B2): a
            # modify that updated the row but left a stale spec
            # behind is a failed modify.
            rspec = reread.get("spec")
            if rspec is not None:
                ctype, _ = resolve_spec_condition(condition)
                if rspec.stored_condition_type != ctype:
                    return {"ok": False, "mission_id": mission_id,
                            "lifecycle_state": reread["lifecycle_state"],
                            "reason": "spec_json still describes the old condition on re-read"}
                if rspec.condition != (normalize_spec_condition(condition) or {}):
                    return {"ok": False, "mission_id": mission_id,
                            "lifecycle_state": reread["lifecycle_state"],
                            "reason": "spec_json condition did not persist on re-read"}
        if target_url is not None:
            if reread.get("target_url") != str(target_url):
                return {"ok": False, "mission_id": mission_id,
                        "lifecycle_state": reread["lifecycle_state"],
                        "reason": "target did not persist on re-read"}
            if reread.get("baseline_status") != BASELINE_PENDING:
                return {"ok": False, "mission_id": mission_id,
                        "lifecycle_state": reread["lifecycle_state"],
                        "reason": "baseline was not reset to pending after a target change"}
    return {"ok": True, "mission_id": mission_id,
            "lifecycle_state": reread["lifecycle_state"],
            "reason": f"{action} applied and verified on re-read"}


def mark_baseline_verified(mission_id: str, *, db_path: str | None = None) -> None:
    """Mark a mission's baseline verified after a real observation
    was stored (called by the orchestration baseline step and by
    the first successful tick)."""
    set_baseline_status(mission_id, BASELINE_VERIFIED, db_path=db_path)


def mark_baseline_pending(mission_id: str, *, reason: str | None = None,
                          db_path: str | None = None) -> None:
    """Mark a mission's baseline pending after a failed initial
    observation. The reason is stored as the last failure so the
    user (and the UI) can say *why* it is pending."""
    set_baseline_status(mission_id, BASELINE_PENDING, reason=reason, db_path=db_path)
    if reason:
        record_failure(mission_id, classify_failure(reason), reason, db_path=db_path)
