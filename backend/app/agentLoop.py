"""Bounded agent control loop: observe → plan → validate → act → verify.

Injectable dependencies (hub, planner, obs_factory) so tests drive the loop
without Chrome. Production wiring (main.py) passes the real hub and planner.
"""
from __future__ import annotations

import asyncio
import atexit
from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import json
import logging
import re
import threading
import time
import uuid
from typing import Any, Callable, Optional
import urllib.parse
from urllib.parse import urlsplit
from pathlib import Path

from . import config
from .allowlist import check_url, effective_allowlist
from .batch import batch_prefix, is_non_submitting_type
from .checker import check_plan, scan_page_text
from .plan_preview import plan_preview
from .contracts import PrivacyViolation
from .hub import Hub, hub as real_hub, TaskRecord
from .latency import LoopTimings, phase_ms
# Task 13: loop state (cancel / pause / takeover registries) lives in
# loop_state.py; agentLoop re-exports every name so existing imports
# (``agentLoop.request_cancel``, ``agentLoop._pause_events``, ...) keep
# working — the registries are the same objects, not copies.
from .loop_checkpoints import (
    _compact_history,
    _maybe_compact_history,
    _persist_agent_message,
    _persist_derived_memory,
    _prune_tabs_not_in_observation,
    _register_tab_in_memory,
    _remove_tab_from_memory,
    _save_checkpoint_defensive,
    _set_active_tab_in_memory,
    save_cancel_checkpoint,
)
from .loop_gates import (
    HANDOFF_MESSAGE,
    _ConfirmGate,
    _TakeoverGate,
    _gate_message,
    _request_confirmation,
)
from .loop_helpers import (
    CANONICAL_FORMAT_MAP,
    MAX_HISTORY_TEXT_CHARS,
    MAX_TRANSIENT_PLAN_RETRIES,
    _AUTH_HOSTS,
    _AUTH_PATH_TOKENS,
    _FORCE_REOBSERVE_ACTIONS,
    _IDEMPOTENT_RETRY_TYPES,
    _MESSAGING_DOMAINS,
    _actions_match,
    _failure_action_matches,
    _auto_complete_after_send,
    _send_visible_in_page,
    _call_planner,
    _enforce_date_integrity,
    _execute_with_retries,
    _fresh_observation,
    _history_view,
    _host_matches,
    _host_of,
    _origin_of,
    _is_auth_url,
    _is_composer_target,
    _is_messaging_host,
    _is_redundant_completed_action,
    _is_whatsapp_qr,
    _fail_host,
    _normalize_loop_error,
    _plan_tree_and_refs,
    _same_failure,
    _state_digest,
    _summary,
    _target_name,
    _to_obs,
    canonical_format_map,
    extract_mission_facts,
    fresh_tree_for_observation,
    is_transient_planner_error,
    ref_freshness,
    transient_plan_backoff_s,
    warm_loop_caches,
)
from .loop_research import (
    _finalize_research_artifacts,
    _finalize_research_summary,
    build_comparison_package,
)
from .loop_state import (
    _await_takeover,
    _cancelled,
    _notify_extension_takeover,
    _pause_events,
    _takeover_wait_events,
    is_cancelled,
    request_cancel,
    request_pause,
    request_resume,
)
from .obs_cache import ObservationCache, observation_fingerprint, observation_tab_id, observation_url
from .outcome import (
    is_dialog_error,
    is_stale_target_error,
    resolve_fresh_ref,
    verify_step_outcome,
)
from .planner import plan_from_observation
from .privacy import classify_and_redact, redact_text_urls, redact_url
from .providers.errors import ProviderUnavailable
from .takeover import (
    AUTH_PATH_TOKENS,
    detect_takeover_trigger,
    is_blocked_action,
    is_payment_surface,
    takeover_reason_for_wait,
)
from .vault import (
    contains_placeholder,
    parse_placeholder,
    placeholder_value,
    scrub_value_from_text,
    substitute_placeholders_in_action,
)

logger = logging.getLogger("navigator.loop")

MAX_STEPS = config.MAX_STEPS
# Task 9: long-horizon tasks get a bigger budget (100 steps) and a
# deterministic compaction summary every 25 steps so the prompt stays
# bounded while the history stays useful.
MAX_LONG_STEPS = config.MAX_LONG_STEPS
MAX_RETRIES = config.MAX_RETRIES
TASK_TIMEOUT_S = config.TASK_TIMEOUT_S
PLANNER_TIMEOUT_S = float(getattr(config, "PLANNER_TIMEOUT_S", 60.0))
MAX_CONCURRENT_PLANNERS = int(getattr(config, "MAX_CONCURRENT_PLANNERS", 4))
_planner_executor: Optional[ThreadPoolExecutor] = None
_planner_executor_lock = threading.Lock()


def get_planner_executor() -> ThreadPoolExecutor:
    """Singleton ThreadPoolExecutor bounding concurrent planner executions to MAX_CONCURRENT_PLANNERS."""
    global _planner_executor
    if _planner_executor is None:
        with _planner_executor_lock:
            if _planner_executor is None:
                _planner_executor = ThreadPoolExecutor(
                    max_workers=MAX_CONCURRENT_PLANNERS,
                    thread_name_prefix="privagent-planner",
                )
    return _planner_executor


def shutdown_planner_executor(wait: bool = False, cancel_futures: bool = True) -> None:
    """Cleanly shut down the planner executor and discard queued tasks."""
    global _planner_executor
    with _planner_executor_lock:
        if _planner_executor is not None:
            try:
                _planner_executor.shutdown(wait=wait, cancel_futures=cancel_futures)
            except TypeError:
                _planner_executor.shutdown(wait=wait)
            _planner_executor = None


atexit.register(shutdown_planner_executor)


MAX_NOTES_CHARS = 4000
# A malformed plan must not kill the mission. Give the model a bounded number
# of replans with the exact validation error before failing honestly.
MAX_INVALID_PLANS = 3


async def run_with_injection(
    ext_hub: Any,
    *,
    planner: Callable[..., dict[str, Any]],
    obs_factory: Callable[[], dict[str, Any]],
    task_id: str = "test-task",
    instruction: str = "loop",
    on_progress: Optional[Callable[..., None]] = None,
    confirm_gate: Optional[Any] = None,
    confirm_timeout_s: float = 120.0,
    takeover_gate: Optional[Any] = None,
    takeover_timeout_s: float = 600.0,
    on_metrics: Optional[Callable[[dict[str, Any]], None]] = None,
    initial_memory: Optional[dict[str, Any]] = None,
    session_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    allowed_domains: Optional[list[str]] = None,
    max_steps: Optional[int] = None,
    long_horizon: bool = False,
) -> dict[str, Any]:
    """Test entrypoint mirroring run_task's flow with injectable parts."""
    # Task 11: per-step timings ride along with the run and are
    # attached to the result (durations + counts + action types only).
    timings = LoopTimings()
    try:
        mem = initial_memory if initial_memory is not None else {}
        res = await _run_loop(
            ext_hub,
            planner=planner,
            obs_factory=obs_factory,
            task_id=task_id,
            instruction=instruction,
            on_progress=on_progress,
            confirm_gate=confirm_gate,
            confirm_timeout_s=confirm_timeout_s,
            takeover_gate=takeover_gate,
            takeover_timeout_s=takeover_timeout_s,
            on_metrics=on_metrics,
            initial_memory=mem,
            session_id=session_id,
            conversation_id=conversation_id,
            allowed_domains=allowed_domains,
            max_steps=max_steps,
            long_horizon=long_horizon,
            timings=timings,
        )
        if isinstance(res, dict) and "working_memory" not in res:
            res["working_memory"] = mem
        if isinstance(res, dict):
            res.setdefault("timings", timings.summary())
        return res
    finally:
        # Never leak cancellation markers: task ids are unique, but a stale
        # marker would make a replayed id silently cancel itself.
        _cancelled.discard(task_id)
        _pause_events.pop(task_id, None)
        _takeover_wait_events.pop(task_id, None)


# ---------------------------------------------------------------------------
# Stream 4: form-result reading.
#
# Live failure (YatraDemo, 2026-11-27): the agent filled the search form,
# submitted it, and then re-filled the same form for 50 steps without ever
# reading or reporting the results. Three stacked causes, all fixed here
# or in the extension (see extension/lib/content.ts — <li>/<article>
# results were missing from the observation's page text):
#
# 1. `raw_text` below never saw the extension's `pageText` key, so every
#    loop-side detector that reads page text (send verification, research
#    harvesting, takeover triggers) ran on an empty string.
# 2. Nothing in the loop recognised "the form was submitted and the
#    results are now on the page", so a re-fill looked like fresh work.
# 3. The planner could not see result content at all (cause 1 in the
#    extension), so it concluded the search had produced nothing.
#
# The helpers below are deliberately generic: currency amounts and
# result wording, never a site name, a sandbox host, or a user prompt.
# ---------------------------------------------------------------------------

_CURRENCY_RE = re.compile(r"(?:₹|Rs\.?|INR|\$|£|€)\s?[\d,]+(?:\.\d{1,2})?")
_EMPTY_RESULTS_RE = re.compile(
    r"no (?:options|products|results?|items?) (?:found|match)|"
    r"no .*? found for this|"
    r"0 products?|"
    r"nothing (?:found|matches)",
    re.IGNORECASE,
)
_RESULT_WORD_RE = re.compile(r"\b(results?|options?|products?|listings?|fares?|prices?)\b", re.IGNORECASE)
_SUBMIT_NAME_RE = re.compile(r"\b(search|submit|find|apply|go)\b", re.IGNORECASE)
# Instructions that ask for an ANSWER about the results (as opposed to a
# follow-on action such as booking or buying). Only for those does the
# loop complete deterministically from the visible results; action tasks
# only get the "read the results" penalty and keep their own next step.
_ANSWER_REQUEST_RE = re.compile(
    r"\b(cheapest|lowest\s+price|best\s+price|how\s+much|what(?:'s| is) the price|"
    r"tell me .* price|cheapest option|which .* (?:cheapest|best|lowest)|"
    r"list .* (?:options|products|results)|compare .* prices?)\b",
    re.IGNORECASE,
)


def _results_state_in_text(text: str) -> str | None:
    """What the fresh page text says about search results.

    Returns "results" when priced result content is visible, "empty"
    when the page says the search returned nothing, else None. A
    single price with a result word counts (one-option routes exist);
    a lone price with no result wording does not — a fare shown on a
    booking summary is not a results list.
    """
    if not text:
        return None
    amounts = _CURRENCY_RE.findall(text)
    if _EMPTY_RESULTS_RE.search(text) and not amounts:
        return "empty"
    if len(amounts) >= 2:
        return "results"
    if amounts and _RESULT_WORD_RE.search(text):
        return "results"
    return None


def _search_submitted_in_history(history: list[dict[str, Any]]) -> bool:
    """True when a search form was already submitted in this task: a
    successful `type` with submit, or a successful click on a
    search/submit-named control."""
    for entry in history or []:
        if not entry.get("result_ok"):
            continue
        action = entry.get("action") or {}
        params = action.get("params") or {}
        if action.get("type") == "type" and params.get("submit"):
            return True
        if action.get("type") == "click":
            target = action.get("target") or {}
            name = str(target.get("name") or target.get("targetId") or "")
            if _SUBMIT_NAME_RE.search(name):
                return True
    return False


def _is_form_refill_action(action: dict[str, Any]) -> bool:
    """True when the planned action re-fills a search form instead of
    acting on results: typing, picking a date, choosing a select
    option, or clicking a search/submit control. Clicking a result
    (select/buy/book/details) is NOT a refill and is never blocked."""
    if not isinstance(action, dict):
        return False
    if action.get("type") in {"type", "set_date", "select"}:
        return True
    if action.get("type") == "click":
        target = action.get("target") or {}
        name = str(target.get("name") or target.get("targetId") or "")
        return bool(_SUBMIT_NAME_RE.search(name))
    return False


def _refill_field_key(action: dict[str, Any]) -> str:
    """Stable identity for a form field: normalized target name/id."""
    target = action.get("target") or {}
    raw = str(target.get("name") or target.get("targetId") or "")
    return re.sub(r"[^a-z0-9]+", "", raw.lower())


def _refill_value(action: dict[str, Any]) -> str | None:
    """The value a fill action carries, if any (type/set_date/select)."""
    params = action.get("params") or {}
    for key in ("text", "value", "date", "option"):
        value = params.get(key)
        if value is not None and str(value) != "":
            return str(value)
    return None


def _count_submits(history: list[dict[str, Any]]) -> int:
    """How many search submits succeeded so far in this task."""
    count = 0
    for entry in history or []:
        if not entry.get("result_ok"):
            continue
        action = entry.get("action") or {}
        params = action.get("params") or {}
        if action.get("type") == "type" and params.get("submit"):
            count += 1
        elif action.get("type") == "click":
            target = action.get("target") or {}
            name = str(target.get("name") or target.get("targetId") or "")
            if _SUBMIT_NAME_RE.search(name):
                count += 1
    return count


def _refill_clears(action: dict[str, Any]) -> bool:
    """True when a fill action REPLACES the field (clear) rather than
    appending to it. Only ``type`` actions carry a ``clear`` flag (the
    extension defaults it to True); ``set_date``/``select`` always set
    the whole value."""
    if action.get("type") != "type":
        return True
    params = action.get("params") or {}
    return bool(params.get("clear", True))


def _submitted_field_values(history: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Each field's submitted COMBINED values, in submission order.

    A replace (clear) sets the field's value; an append (clear=false)
    extends the value the field held. The raw typed fragments alone do
    not identify what was submitted: "Hyderabad" + append " to
    Bengaluru" submitted "Hyderabad to Bengaluru", and a later replace
    re-typing that combined value is a repeat even though the raw
    fragment " to Bengaluru" differs from it.
    """
    submitted: dict[str, list[str]] = {}
    current: dict[str, str] = {}
    for entry in history or []:
        if not entry.get("result_ok"):
            continue
        past = entry.get("action") or {}
        if past.get("type") not in {"type", "set_date", "select"}:
            continue
        past_value = _refill_value(past)
        if past_value is None:
            continue
        key = _refill_field_key(past)
        if _refill_clears(past):
            current[key] = past_value
        else:
            current[key] = (current.get(key) or "") + past_value
        submitted.setdefault(key, []).append(current[key])
    return submitted


def _value_echoed_in_results_header(value: str, page_text: str | None) -> bool:
    """True when a refill value is already the submitted search, as echoed
    at the top of the results page.

    A search submitted by clicking Search (pre-filled form, or values
    typed before this history window) leaves NO type/set_date/select
    entry in history, so the history-only comparison above would call
    re-typing the same value a "refinement" and let the re-fill loop
    run until the step budget dies (regression vs bddb272, where the
    guard intercepted it). Search pages echo the submitted criteria in
    a header near the top ("Harbour City → Lake Town · 2027-01-15"),
    so a value already present there is a repeat, not a refinement.

    Stream C (round 6): the echo must match a FULL header segment, not
    a substring. The old substring check vetoed genuine refinements:
    refining From down to "Harbour" was blocked because "Harbour"
    appears inside the echoed "Harbour City", and an append fragment
    such as " (BLR)" was blocked because it appears inside the echoed
    "Bengaluru (BLR)" even though the combined value was new. The
    header line is the first line carrying a route separator
    ("→" or "·") within the first 500 chars, else the first non-empty
    line; its segments (split on → · | , ;) are the echoed values.
    Values shorter than 4 chars are ignored (they match too loosely
    to prove anything), and anything past the header line — result
    listings — never counts.
    """
    if not page_text or not value:
        return False
    needle = re.sub(r"\s+", " ", str(value).strip().lower())
    if len(needle) < 4:
        return False
    header = str(page_text)[:500]
    lines = [ln.strip() for ln in header.splitlines() if ln.strip()]
    if not lines:
        return False
    # The header is the first non-empty line — unless one of the first
    # three lines carries a route separator ("→" / "·"), which is the
    # echoed criteria line ("Harbour City → Lake Town · 2027-01-15").
    # Only the first three lines are consulted: a "→" deeper in the page
    # is a result listing's times, not the submitted search.
    header_line = lines[0]
    for ln in lines[:3]:
        if "→" in ln or "·" in ln:
            header_line = ln
            break
    segments = [
        re.sub(r"\s+", " ", seg.strip().lower())
        for seg in re.split(r"[→·|,;]", header_line)
    ]
    return needle in [seg for seg in segments if seg]


def _refill_differs_from_submitted(
    action: dict[str, Any],
    history: list[dict[str, Any]],
    working_memory: dict[str, Any],
    page_text: str | None = None,
) -> bool:
    """True when a planned refill is a GENUINE REFINEMENT, not a loop.

    A type/set_date/select carrying a value never submitted for that
    field (e.g. changing the date 2026-12-05 -> 2026-12-06) is a
    refinement: it must execute. Once such a refill is let through,
    the Search click that submits it is part of the same refinement
    and must also execute — tracked with the ``form_refinement_active``
    flag, cleared only when a new submit actually lands in history
    (so a failed click does not lose the refinement). A refill that
    repeats an already-submitted value for the same field returns
    False and is still intercepted by the form-results guard.

    Stream C (round 6): the comparison is on the EXPECTED FINAL value,
    not the raw fragment. A replace's final value is the typed value;
    an append's final value is the field's last submitted value plus
    the fragment (``_submitted_field_values`` reconstructs each field's
    submitted combined values). So re-typing a combined value built by
    an earlier append is a repeat, re-appending a fragment the field
    already ends with is a repeat (it only duplicates text), and an
    append whose combined value is new is a refinement — even when the
    fragment alone appears in the results header. The header echo check
    likewise runs on the expected final value.
    """
    if working_memory.get("form_refinement_active"):
        if _count_submits(history) > int(working_memory.get("form_refinement_submits") or 0):
            working_memory.pop("form_refinement_active", None)
            working_memory.pop("form_refinement_submits", None)
            return False
        return True
    if action.get("type") not in {"type", "set_date", "select"}:
        return False
    value = _refill_value(action)
    if value is None:
        return False
    submitted = _submitted_field_values(history)
    key = _refill_field_key(action)
    prior = submitted.get(key, [])
    if _refill_clears(action):
        expected = value
    else:
        base = prior[-1] if prior else ""
        if base.endswith(value):
            # The field already ends with this fragment: appending it
            # again only duplicates text (a re-append loop), even
            # though the duplicated combined value is technically new.
            return False
        expected = base + value
    if expected in prior:
        return False
    if _value_echoed_in_results_header(expected, page_text):
        # Same value, submitted via a click (no typed history) and echoed
        # in the results header: a repeat, not a refinement.
        return False
    working_memory["form_refinement_active"] = True
    working_memory["form_refinement_submits"] = _count_submits(history)
    return True


def _extract_result_summary(text: str) -> str | None:
    """Deterministic summary of the priced results visible in page text.

    Results arrive as blank-line-separated blocks (one block per option:
    service/product name, times or specs, fare). The cheapest block wins;
    the summary quotes it in full and counts the other priced blocks.
    Blocks carrying an email address or a long digit run (phone/order
    ids) are skipped — result blocks are names, times, and fares, never
    PII. Returns None when no priced block can be extracted."""
    if not text:
        return None
    priced: list[tuple[float, str]] = []
    for _block in re.split(r"\n\s*\n", str(text)):
        _lines = [re.sub(r"\s+", " ", ln).strip() for ln in _block.splitlines()]
        _lines = [ln for ln in _lines if ln]
        if not _lines:
            continue
        _joined = " · ".join(_lines)
        if len(_joined) > 300 or "@" in _joined:
            continue
        if re.search(r"\d{6,}", _joined):
            continue
        _found = _CURRENCY_RE.findall(_joined)
        if not _found:
            continue
        try:
            _amount = float(re.sub(r"[^\d.]", "", _found[0]) or "nan")
        except ValueError:
            continue
        priced.append((_amount, _joined))
    if not priced:
        return None
    priced.sort(key=lambda p: p[0])
    cheapest_amount, cheapest_block = priced[0]
    summary = f"Cheapest option: {cheapest_block}."
    if len(priced) > 1:
        summary += f" {len(priced) - 1} other priced option(s) shown."
    summary += " (Read from the search results shown in the browser.)"
    return summary


def _record_results_page_as_research_source(
    working_memory: dict, task_id: str, instruction: str, url: str, title: str, text: str
) -> bool:
    """Record the results page just read in the browser as a research source.

    Live failure (YatraDemo, 2026-11-27): the loop completed a form-answer
    task with the correct cheapest-option summary read from the results
    page, but the completion verifier classifies "search for ... tell me
    the cheapest" as RESEARCH and requires a substantive source in
    ``research_knowledge_package`` — which the loop never built for this
    task class (``is_research`` is never set for a form task), so the
    correct answer was discarded as "Research incomplete". The page the
    agent actually read IS the substantive source. Harvest it with the
    collector's own function and reliability scoring, so the verifier can
    see the evidence behind the answer. Returns True when a source was
    registered. Never raises; a harvest failure leaves the answer intact.
    A page the collector itself classifies as a search-results page is
    never registered as a substantive source."""
    try:
        from .research.collector import harvest_page_evidence
        from .research.models import ResearchKnowledgePackage, ResearchTopic

        _pkg_data = working_memory.get("research_knowledge_package")
        if isinstance(_pkg_data, dict) and _pkg_data:
            _pkg = ResearchKnowledgePackage.from_dict(_pkg_data)
        else:
            _pkg = ResearchKnowledgePackage(
                package_id=f"pkg_{task_id}",
                topic=ResearchTopic(
                    title=working_memory.get("research_topic") or instruction,
                    objective=instruction,
                ),
            )
        _result = harvest_page_evidence(url, title, text, _pkg)
        if _result and getattr(_result, "status", None) in ("success", "duplicate"):
            # Directly-visited official pages (e.g. GitHub repo/release views)
            # may put key metrics on short multi-line badges (<30 chars/line)
            # that extract_evidence_snippets skips; anchor one sanitized excerpt
            # on the verified source so Stage 3 traceability reflects the DOM read.
            if (
                _result.status == "success"
                and getattr(_result, "source_id", None)
                and not _pkg.evidence
                and text
                and len(text.strip()) >= 30
            ):
                from .research.collector import sanitize_snippet, classify_claim_type
                from .research.models import EvidenceItem, ResearchClaim, EvidenceClassification
                clean_excerpt = sanitize_snippet(text[:500])[:240]
                if len(clean_excerpt) >= 30:
                    ev_id = f"ev_{len(_pkg.evidence) + 1:03d}"
                    _pkg.add_evidence(EvidenceItem(
                        evidence_id=ev_id,
                        source_id=_result.source_id,
                        quote=clean_excerpt,
                        context=sanitize_snippet(title or url)[:150],
                        confidence=0.8,
                    ))
                    clm_id = f"clm_{len(_pkg.claims) + 1:03d}"
                    c_type = classify_claim_type(clean_excerpt)
                    _pkg.add_claim(ResearchClaim(
                        claim_id=clm_id,
                        statement=clean_excerpt,
                        claim_type=c_type,
                        classification=EvidenceClassification.SINGLE_SOURCE,
                        primary_source_id=_result.source_id,
                        evidence_item_ids=[ev_id],
                    ))
            working_memory["research_knowledge_package"] = _pkg.to_dict()
            return True
        # harvest_page_evidence returns "search_results"/"inaccessible"/
        # "error" for pages it refuses to count — respect the refusal.
        return False
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Stream 4: the task's own authorized host as a research source.
#
# Live failure (YatraDemo, 2026-11-27): the compound instruction split
# into "Navigate to http://127.0.0.1:8124/" (part 1) and "search for
# flights ..." (part 2). Part 2 carries no URL of its own, so discovery
# ran Scenario B, offered only public travel hubs, and the task allow-list
# ([127.0.0.1, localhost]) filtered every one of them out — "Research
# blocked: no source on the domain allow-list". The sandbox host the
# operator authorized for the mission was never offered as a source.
# The same shape bites a single instruction naming a loopback URL: the
# resolver rejects it as SSRF-unsafe, so Scenario A returns an empty
# primary URL and no blocked reason.
#
# Rule: an explicit http(s) URL named in the task's own instruction —
# or, for a compound part, in its parent task's instruction — IS an
# authorized research/navigation source when its host passes the task's
# own domain allow-list. The allow-list stays the authorization
# boundary: a host outside it is never admitted by this override, and
# with no allow-list configured at all the override admits nothing
# (an unconfigured list is not an authorization). No
# resolver/allow-list/planner code is touched (other streams' files).
# ---------------------------------------------------------------------------

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>)]+")


def _canonical_override_host(host: str) -> str:
    """Host spelling as Chrome / the resolver will treat it.

    Stream D (consistency): the allow-list match in
    :func:`_task_authorized_host_url` is a plain string comparison, so
    the same authorized host in a non-canonical spelling — decimal
    ``2130706433``, hex ``0x7f000001``, octal ``0177.0.0.1``, short
    ``127.1``, percent-encoded ``%31%32%37.0.0.1``, trailing dot —
    did NOT match its own allow-list entry, while Chrome resolves
    every one of those spellings to the same host. Normalizing here
    (percent-decode once, strip a trailing dot, ``inet_aton``
    canonicalization — the same normalization
    :func:`app.monitor_check._canonical_ipv4` applies in the backend
    fetch gate) makes the override judge the host the browser will
    actually navigate to. It never widens the authorization: a host
    only matches when its canonical form is on the list.
    """
    from urllib.parse import unquote

    host = (host or "").lower().strip().rstrip(".")
    if "%" in host:
        try:
            host = unquote(host).lower().strip().rstrip(".")
        except Exception:
            pass
    try:
        from .monitor_check import _canonical_ipv4

        canonical = _canonical_ipv4(host)
        if canonical is not None:
            return canonical
    except Exception:
        pass
    return host


def _canonicalize_override_url(url: str, allowed_domains: list[str]) -> tuple[str | None, list[str] | None]:
    """Rewrite *url* + *allowed_domains* to canonical host spellings.

    Returns ``(None, None)`` when the URL needs no canonicalization
    (already canonical), is not an http(s) URL, or carries userinfo —
    in all of those cases the caller's plain ``url_allowed`` verdict
    already stands and there is nothing to re-check.
    """
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return None, None
    if parts.scheme not in ("http", "https"):
        return None, None
    if parts.username or parts.password:
        return None, None
    if any(ch in url for ch in "\r\n\t\\"):
        return None, None
    raw_host = (parts.hostname or "").lower()
    if not raw_host:
        return None, None
    canon_host = _canonical_override_host(raw_host)
    if canon_host == raw_host.rstrip("."):
        return None, None
    netloc = canon_host
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    try:
        port = parts.port
    except ValueError:
        return None, None
    if port:
        netloc = f"{netloc}:{port}"
    canon_url = urlunsplit((parts.scheme, netloc, parts.path or "", parts.query or "", parts.fragment or ""))
    canon_domains = []
    for entry in allowed_domains:
        entry = (entry or "").strip().lower()
        if entry.startswith("*."):
            canon_domains.append("*." + _canonical_override_host(entry[2:]))
        else:
            canon_domains.append(_canonical_override_host(entry))
    return canon_url, canon_domains


def _task_authorized_host_url(
    instruction: str,
    allowed_domains: list[str] | None,
    *,
    parent_instruction: str | None = None,
) -> str | None:
    """First explicit URL in the instruction (else the parent task's)
    whose host the task's domain allow-list permits, else None.

    Fail-closed on an unconfigured allow-list: ``url_allowed`` allows
    every host when the list is empty, which would let this override
    admit any URL the task names — including a cloud-metadata or
    private address the resolver deliberately rejects as SSRF-unsafe.
    An unconfigured list means "not configured", not "authorize
    everything": the override only ever admits a host the operator
    explicitly allow-listed for the task.
    """
    from .allowlist import url_allowed

    if not allowed_domains:
        return None
    candidates: list[str] = []
    for _text in (instruction or "", parent_instruction or ""):
        candidates.extend(_URL_IN_TEXT_RE.findall(_text))
    for _raw in candidates:
        _url = _raw.rstrip(".,)")
        try:
            if url_allowed(_url, allowed_domains):
                return _url
        except Exception:
            continue
        # Stream D: second pass on the canonical spelling. A task that
        # allow-lists 127.0.0.1 and names http://2130706433/ (or the
        # hex / octal / short / percent-encoded spelling) names the
        # same host Chrome will navigate to — the plain string match
        # above rejects it only because of spelling. The canonical
        # URL is returned (never the raw spelling) so the navigation
        # target logged and used downstream is unambiguous.
        try:
            _canon_url, _canon_domains = _canonicalize_override_url(_url, allowed_domains)
        except Exception:
            continue
        if _canon_url is None or _canon_domains is None:
            continue
        try:
            if url_allowed(_canon_url, _canon_domains):
                return _canon_url
        except Exception:
            continue
    return None


def _apply_authorized_host_override(
    discovery_res: dict[str, Any],
    host_url: str,
) -> dict[str, Any]:
    """Re-seed a blocked/empty discovery with the task's own authorized
    host as the primary source. Returns the (mutated) discovery dict."""
    from urllib.parse import urlsplit as _split

    _host = (_split(host_url).hostname or "").lower()
    discovery_res["scenario"] = "A"
    discovery_res["specified_website"] = _host
    discovery_res["primary_navigation_url"] = host_url
    discovery_res["selected_sources"] = [
        {
            "domain": _host,
            "url": host_url,
            "title": _host,
            "is_verified_official": False,
            "selection_rationale": (
                "Explicit URL in the task instruction, on the task's domain "
                "allow-list — the task's own authorized host."
            ),
        }
    ]
    discovery_res["discovery_blocked_reason"] = None
    return discovery_res


# ---------------------------------------------------------------------------
# Stream B: click-through allow-list + post-click URL check.
# ---------------------------------------------------------------------------

def _click_target_href(
    action: dict[str, Any],
    interactive: Any,
    current_url: str,
) -> str | None:
    """The resolved http(s) href of the element a click step aims at.

    The planner's click target carries no URL of its own — the href
    lives on the observation's interactive element — so the gate
    resolves it from the planning observation: an exact targetId
    match, else a unique normalized-name match. A non-link target
    (button, menu, toggle) or an ambiguous/unresolvable one returns
    None, and the click is then judged on its outcome instead of
    its destination. Relative hrefs resolve against the current
    page URL; non-http(s) hrefs (javascript:, mailto:, #anchors)
    are not navigations and return None.
    """
    target = action.get("target") or {}
    params = action.get("params") or {}
    direct = (
        (params.get("url") if isinstance(params, dict) else None)
        or (target.get("url") if isinstance(target, dict) else None)
        or (target.get("href") if isinstance(target, dict) else None)
    )
    if isinstance(direct, str) and direct.startswith(("http://", "https://")):
        return _unwrap_redirect(direct, current_url)
    target_id = target.get("targetId") if isinstance(target, dict) else None
    wanted_name = _target_name(target) if isinstance(target, dict) else ""
    name_matches: list[str] = []
    for el in interactive or []:
        if isinstance(el, dict):
            el_id = el.get("targetId") or el.get("target_id") or ""
            el_name = str(el.get("name") or el.get("text") or "").strip().lower()
            href = el.get("href") or ""
        else:
            el_id = getattr(el, "target_id", "") or ""
            el_name = str(getattr(el, "name", "") or getattr(el, "text", "") or "").strip().lower()
            href = getattr(el, "href", "") or ""
        if not href:
            continue
        if target_id and el_id and str(el_id) == str(target_id):
            resolved = urllib.parse.urljoin(current_url or "", href)
            if resolved.startswith(("http://", "https://")):
                return _unwrap_redirect(resolved, current_url)
            return None
        if wanted_name and el_name == wanted_name:
            resolved = urllib.parse.urljoin(current_url or "", href)
            if resolved.startswith(("http://", "https://")):
                name_matches.append(_unwrap_redirect(resolved, current_url))
    if len(name_matches) == 1:
        return name_matches[0]
    return None


def _unwrap_redirect(url: str, base_url: str) -> str:
    """The destination a search-redirect link actually lands on.

    Google result links are ``/url?q=<dest>`` (or ``?url=<dest>``):
    the href's host is google.com, but the browser lands on
    ``<dest>``. The allow-list gate must judge the destination
    host, not the redirector's — otherwise a redirect to a blocked
    host sails past it. A plain href is returned unchanged.
    """
    try:
        parts = urllib.parse.urlsplit(urllib.parse.urljoin(base_url or "", url))
        query = urllib.parse.parse_qs(parts.query)
        for key in ("q", "url"):
            values = query.get(key) or []
            if values and values[0].startswith(("http://", "https://")):
                return values[0]
    except ValueError:
        pass
    return url


def _click_navigation_failed(
    action: dict[str, Any],
    result: dict[str, Any],
    before_url: str,
) -> str | None:
    """Honest failure message when a click that should have navigated
    did not — else None.

    A click is expected to navigate when its ``verify`` text says so
    ("navigated to …", "open the page") or its target href points at
    a different page than the one the browser is on. The check
    compares the post-action observation URL against the pre-click
    URL (fragment-insensitive) and, when a target host is known,
    against that host: still on the old page, or landed somewhere
    other than the target, is a failure — the LeetCode run clicked
    the same Google result twice and both "succeeded" while the URL
    never left google.com. Clicks with no navigation expectation
    (menus, toggles, same-page anchors, in-page actions) return
    None and are judged by the normal outcome verifier instead.
    """
    target = action.get("target") or {}
    # Raw display name (not the lowercased matcher form): the failure
    # message is user-facing.
    name = (
        str(target.get("name") or target.get("targetId") or "click")
        if isinstance(target, dict)
        else "click"
    )
    verify = str(action.get("verify") or "")
    href = None
    params = action.get("params") or {}
    if isinstance(params, dict) and isinstance(params.get("url"), str):
        href = params.get("url")
    elif isinstance(target, dict) and isinstance(target.get("href"), str):
        href = target.get("href")
    if href and href.startswith(("http://", "https://")):
        # Judge the destination a redirect lands on, not the
        # redirector (see _unwrap_redirect).
        href = _unwrap_redirect(href, before_url)
    expects_nav = bool(
        re.search(r"navigat|load\s*page|open\s*(?:a\s+)?(?:tab|page)|go\s+to", verify, re.IGNORECASE)
    )
    expected_host: str | None = None
    if href and href.startswith(("http://", "https://")):
        try:
            expected_host = (urlsplit(href).hostname or "").lower()
            before_host = (urlsplit(before_url or "").hostname or "").lower()
            if expected_host != before_host:
                expects_nav = True
        except ValueError:
            expected_host = None
    if not expects_nav:
        return None
    obs = result.get("observation") or {}
    if isinstance(obs, dict):
        after_url = str(obs.get("url") or "")
    else:
        after_url = str(getattr(obs, "url", "") or "")
    evidence = str(result.get("evidence") or "")
    if "opened new tab" in evidence.lower():
        return None
    def _no_frag(u: str) -> str:
        try:
            parts = urlsplit(u)
            return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        except ValueError:
            return u
    if _no_frag(after_url) == _no_frag(before_url) or not after_url:
        dest = f" — expected {expected_host}" if expected_host else ""
        return (
            f"click accepted on {name}, but the page did not change "
            f"(still on {before_url or 'the same page'}){dest} — "
            "the click did not reach its target"
        )
    if expected_host:
        try:
            after_host = (urlsplit(after_url).hostname or "").lower()
        except ValueError:
            after_host = ""
        if after_host and after_host != expected_host:
            return (
                f"click accepted on {name}, but the browser landed on "
                f"{after_host} instead of {expected_host} "
                f"(now on {after_url}) — the click did not reach its target"
            )
    return None


async def _run_loop(
    ext_hub: Any,
    *,
    planner: Callable[..., dict[str, Any]],

    obs_factory: Callable[[], dict[str, Any]],
    task_id: str,
    instruction: str,
    on_progress: Optional[Callable[..., None]],
    confirm_gate: Optional[Any],
    confirm_timeout_s: float,
    takeover_gate: Optional[Any] = None,
    takeover_timeout_s: float = 600.0,
    on_metrics: Optional[Callable[[dict[str, Any]], None]] = None,
    initial_memory: Optional[dict[str, Any]] = None,
    session_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    allowed_domains: Optional[list[str]] = None,
    max_steps: Optional[int] = None,
    long_horizon: bool = False,
    timings: Optional[LoopTimings] = None,
) -> dict[str, Any]:
    # Task 4 (latency): pay the loop's one-time per-process costs now —
    # Fernet key derivation + the redaction modules' first imports —
    # before the first step, so step 1 does not look ~200 ms slower
    # than every later step. Best-effort and ~0 ms once warm; a failure
    # just means the first step pays the cost as before.
    warm_loop_caches()
    history: list[dict[str, Any]] = []
    if initial_memory and initial_memory.get("prior_checkpoint_history"):
        history = list(initial_memory["prior_checkpoint_history"])
    penalties: list[str] = []
    working_memory: dict[str, Any] = initial_memory if initial_memory is not None else {}
    # Task 9: step budget. A long-horizon task gets MAX_LONG_STEPS
    # (100) with compaction; everything else gets MAX_STEPS (50).
    # An explicit max_steps (tests / scheduler) wins over both.
    effective_max_steps = max_steps if max_steps is not None else (MAX_LONG_STEPS if long_horizon else MAX_STEPS)
    working_memory["long_horizon"] = bool(long_horizon)
    working_memory["max_steps"] = effective_max_steps
    # REVIEW (Task 9 audit): the instruction must be in the checkpoint
    # or a resumed task loses it. main._require restores a task from
    # SQLite as "interrupted" and reads the instruction from the
    # checkpoint's working memory — but the loop never stored it there
    # (only save_cancel_checkpoint did), so a task interrupted by a
    # backend restart resumed with instruction "Task" and planned
    # nonsense. setdefault: a restored checkpoint's instruction wins
    # when one is already present.
    working_memory.setdefault("instruction", instruction)
    # Attachment awareness: a file the user attached to this mission is
    # stored in memory (file_uploads) and is only ever handed to the
    # extension for an `upload_file` action — but the planner was never
    # told it exists, so it could never plan to use it. Record the file
    # NAME + kind (metadata only, never the bytes) in working memory so
    # build_prompt can tell the planner. The bytes stay out of the
    # prompt, logs and SQLite by design (file_uploads docstring).
    if "attachment" not in working_memory:
        try:
            _task = real_hub.tasks.get(task_id)
            _token = getattr(_task, "file_token", None) or ""
            if _token:
                from .file_uploads import get as _get_attachment

                _att = _get_attachment(_token)
                if _att:
                    _fname = _att[0]
                    _kind = _fname.rsplit(".", 1)[-1].lower() if "." in _fname else ""
                    working_memory["attachment"] = {"fileName": _fname, "kind": _kind}
        except Exception:
            pass
    # Task 3: the effective allow-list travels in working memory so the
    # planner providers can state it in the prompt (build_prompt) and the
    # loop can enforce it in code. None = not configured (allow all,
    # warned at task creation).
    effective_domains = allowed_domains if allowed_domains is not None else None
    if effective_domains is not None:
        working_memory["allowed_domains"] = list(effective_domains)

    # Give plan validation the session's pinned primary tab so close_tab on it
    # can be rejected deterministically.
    if session_id and "primary_tab_id" not in working_memory:
        try:
            from .session_manager import session_manager
            sess0 = session_manager.get_session(session_id)
            if sess0 and sess0.primary_tab_id is not None:
                working_memory["primary_tab_id"] = sess0.primary_tab_id
        except Exception:
            pass
    # Task 9: seed the tab registry with the primary tab so the
    # planner's OPEN TABS list is never empty and switch_tab has
    # something to validate against.
    if working_memory.get("primary_tab_id") is not None and not working_memory.get("tabs"):
        _register_tab_in_memory(
            working_memory, int(working_memory["primary_tab_id"]), url="", title="primary", active=True
        )
    try:
        from .extractors.research import init_multi_site_tracker
        ms_tracker = init_multi_site_tracker(instruction, working_memory.get("multi_site_research"))
        if ms_tracker:
            working_memory["multi_site_research"] = ms_tracker
    except Exception:
        pass
    if working_memory.get("is_research") and "research_knowledge_package" not in working_memory:
        try:
            from .research.models import ResearchKnowledgePackage, ResearchTopic
            working_memory["research_knowledge_package"] = ResearchKnowledgePackage(
                package_id=f"pkg_{task_id}",
                topic=ResearchTopic(
                    title=working_memory.get("research_topic") or instruction,
                    objective=instruction,
                    target_format=working_memory.get("requested_format"),
                ),
            ).to_dict()
        except Exception:
            pass
    _track_research_evidence = bool(working_memory.get("is_research"))
    if not _track_research_evidence:
        try:
            from .completion_verifier import classify_instruction_type
            _track_research_evidence = classify_instruction_type(instruction) == "RESEARCH"
        except Exception:
            _track_research_evidence = False
    steps_done = len(history)
    invalid_plans = 0
    start = time.monotonic()
    # A successful action already returns the post-action observation from the
    # extension. Replanning on that snapshot removes one full observe round
    # trip per step. It is revalidated and re-redacted before every prompt.
    cached_obs: Any = None
    last_digest: Optional[str] = None
    zero_change_repeats = 0
    # Consecutive iterations that ended by re-planning after a redundant
    # completed action (no step executed, so the step budget never
    # trips). A planner stuck repeating a completed action would
    # otherwise loop forever — the `continue` below skips the
    # zero-change detector entirely. Same threshold (5) as the
    # consecutive-failure counter.
    redundant_repeats = 0
    # Task 11: latency instrumentation, observation cache, batching.
    # ``timings`` is created by run_with_injection (and attached to the
    # result); a direct _run_loop caller gets a fresh one.
    if timings is None:
        timings = LoopTimings()
    obs_cache = ObservationCache()
    # Last observed tab+URL, for cache lookups. Updated whenever an
    # observation is stored; reset when the active surface changes
    # out from under the cache (tab switch/close).
    last_obs_url: str = ""
    last_obs_tab_id: Optional[int] = None
    # Pinned batch (Task 11): the remaining steps of an already
    # validated plan, with the observation + AX tree they were built
    # from. Consumed (set to None) at the top of the next iteration,
    # so any mid-iteration ``continue`` re-plans instead of resuming
    # a stale batch.
    pending_batch: Optional[dict[str, Any]] = None
    # The AX tree + valid refs + URL of the observation the current
    # plan was built from. Built once per plan, not once per step.
    plan_tree: Any = None
    plan_refs: Optional[set[str]] = None
    plan_url: str = ""
    # REVIEW (Task 11 audit): the DOM fingerprint of the observation
    # the current plan was built from. The batch gate compares the
    # post-action observation against it — a type step can mutate the
    # DOM (autocomplete, validation, dynamic content) without changing
    # the URL, and a batch pinned to the stale tree would execute on
    # elements the planner never saw. None until a plan is built.
    plan_fingerprint: Optional[str] = None
    # Task 7: stale element refs. A ref that no longer resolves against
    # the current observation gets ONE re-observe + replan; a second
    # stale ref in a row fails honestly instead of looping forever.
    grounding_stale_retries = 0
    url_history: list[str] = []
    # Persistent A-B-A-B navigation cycles: the soft oscillation
    # warning alone does not stop a planner that keeps bouncing, so the
    # cycle count is tracked and the loop is stopped after 3 detections
    # of the SAME pair. The pair is tracked: three separate single
    # round-trips between different page pairs are legitimate
    # cross-checks, not a loop, and must not accumulate to a stop.
    oscillation_cycles = 0
    oscillation_pair: Optional[frozenset] = None
    last_site_name: Optional[str] = None

    def progress(msg: str, screenshot: Optional[str] = None, observation: Any = None,
                 status: Optional[str] = None, result_ok: Optional[bool] = None) -> None:
        if not on_progress:
            return
        try:
            on_progress(steps_done, msg, screenshot=screenshot, observation=observation,
                        status=status, result_ok=result_ok)
        except TypeError:
            try:
                on_progress(steps_done, msg, screenshot=screenshot, observation=observation)
            except TypeError:
                try:
                    on_progress(steps_done, msg, screenshot=screenshot)
                except TypeError:
                    try:
                        on_progress(steps_done, msg)
                    except TypeError:
                        on_progress()

    def metrics(phase: str, started: float) -> None:
        """Report one phase's wall time. Never lets telemetry break the loop."""
        ms = phase_ms(started)
        try:
            # Task 11: "act" is the execution phase; the timings
            # record keeps the "execute" name for readability.
            timings.record({"act": "execute"}.get(phase, phase), ms)
        except Exception:
            pass
        if not on_metrics:
            return
        try:
            on_metrics({"phase": phase, "ms": ms})
        except Exception:
            pass

    # -- Task 4: takeover state -------------------------------------------
    # The first observation after a completed takeover carries no
    # screenshot: the operator may have left a password, card, or OTP
    # visible on screen, and a screenshot would send it to the planner.
    post_takeover_no_screenshot = False
    suppress_step_screenshot = False

    async def _enter_takeover(trigger: Any) -> str:
        """Enter takeover for *trigger*.

        Returns ``"completed"`` (operator finished, resume the loop),
        ``"already_done"`` (this surface was already taken over once —
        proceed without taking over again), ``"exhausted"`` (the task
        already used its takeover budget on new surfaces), ``"no_gate"``
        (no takeover gate exists — fail closed), ``"rejected"`` or
        ``"timeout"``. On entry the cached observation is discarded
        and the extension is told to stop observing/screenshotting.
        """
        nonlocal cached_obs, last_digest, post_takeover_no_screenshot
        completed_keys: list[str] = working_memory.setdefault("takeover_completed", [])
        count = int(working_memory.get("takeover_count", 0))
        if trigger.key in completed_keys:
            return "already_done"
        if count >= config.MAX_TAKEOVERS_PER_TASK:
            return "exhausted"
        if takeover_gate is None:
            return "no_gate"
        cached_obs = None
        last_digest = None
        # Task 11: the operator is about to act in the browser — the
        # cached observation is for a page that is about to change.
        obs_cache.invalidate()
        # Stream D: scope the extension takeover to this task's browser
        # session when known (record.session_id is set before the loop
        # runs); the extension falls back to the global flag without it.
        _takeover_session_id = None
        try:
            _takeover_rec = ext_hub.tasks.get(task_id) if hasattr(ext_hub, "tasks") else None
            _takeover_session_id = getattr(_takeover_rec, "session_id", None)
        except Exception:
            _takeover_session_id = None
        await _notify_extension_takeover(ext_hub, task_id, True, session_id=_takeover_session_id)
        # Task 10: audit — takeover start (kind + reason only; the
        # reason names the surface, never its contents).
        try:
            from .audit import append_event as _audit_event

            _audit_event("takeover_started", f"takeover started: {trigger.kind}",
                         actor="system", task_id=task_id)
        except Exception:
            pass
        progress(f"Takeover: {trigger.reason}")
        takeover_started = time.perf_counter()
        try:
            outcome = await _await_takeover(takeover_gate, task_id, trigger, takeover_timeout_s)
        finally:
            # The extension's takeover flag is GLOBAL: if the wait
            # raises instead of returning (cancelled loop, teardown),
            # the TAKEOVER_END below would never run and every later
            # task would fail its first observation with TAKEOVER_ACTIVE
            # forever. Always clear the flag, whatever the wait did.
            # (Stream D: the flag is per-session when the extension
            # knows the session id, global otherwise — same call.)
            metrics("takeover_wait", takeover_started)
            await _notify_extension_takeover(ext_hub, task_id, False, session_id=_takeover_session_id)
        # Task 10: audit — takeover end with the outcome.
        try:
            from .audit import append_event as _audit_event2

            _audit_event2("takeover_ended", f"takeover ended: {outcome} ({trigger.kind})",
                          actor="system", task_id=task_id)
        except Exception:
            pass
        if outcome == "completed":
            working_memory["takeover_count"] = count + 1
            completed_keys.append(trigger.key)
            post_takeover_no_screenshot = True
        return outcome

    def _takeover_failure_summary(outcome: str, trigger: Any) -> str:
        """Honest failure message for a takeover that did not complete.

        Returns only the message — the call sites build the dict literal
        themselves, because the verifier-honesty test requires every
        ``_run_loop`` return to be a dict literal carrying ``history``.
        """
        if outcome == "exhausted":
            return (
                f"Task incomplete: the task already used its takeover budget "
                f"({config.MAX_TAKEOVERS_PER_TASK} takeovers) and a new "
                f"{trigger.kind} surface appeared — stopping instead of "
                f"looping on manual steps."
            )
        if outcome == "no_gate":
            return (
                f"Task incomplete: a {trigger.kind} step requires takeover, "
                f"but no takeover gate is available — failing closed instead "
                f"of typing credentials or a one-time code."
            )
        if outcome == "timeout":
            return (
                f"Task incomplete: takeover timed out after "
                f"{int(takeover_timeout_s)}s — the operator did not finish "
                f"the {trigger.kind} step, so the task stopped. Nothing was "
                f"typed or submitted during takeover."
            )
        # rejected (including a cancel during takeover)
        return (
            f"Task stopped: the operator cancelled the {trigger.kind} "
            f"takeover before any credential or payment step."
        )

    while steps_done < effective_max_steps:
        pause_event = _pause_events.get(task_id)
        if pause_event is not None and not pause_event.is_set():
            pause_started = time.monotonic()
            await pause_event.wait()
            start += time.monotonic() - pause_started
            # Task 11: the operator may have acted in the browser
            # while paused — the cached observation is untrusted now.
            obs_cache.invalidate()
        if is_cancelled(task_id):
            return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
        if time.monotonic() - start > TASK_TIMEOUT_S:
            return {"final": "budget_exceeded", "steps": steps_done, "summary": "timeout", "history": history}

        # Task 11: batch continuation reuses the pinned plan (no new
        # observation, no new planner call); anything else re-plans
        # from a fresh observation.
        timings.begin_step()
        batch_ctx = pending_batch
        pending_batch = None
        batch_continuation = False
        # Task 12: reset per iteration — see the confirmation block
        # below, which sets it only for the step just approved.
        step_only_approval = False
        if batch_ctx is not None and batch_ctx.get("steps"):
            steps = batch_ctx["steps"]
            payload = batch_ctx["payload"]
            raw_obs = batch_ctx["raw_obs"]
            plan_tree = batch_ctx["tree"]
            plan_refs = batch_ctx["refs"]
            plan_url = batch_ctx["url"]
            # REVIEW (Task 11 audit): the fingerprint of the plan
            # observation rides along with the pinned batch, so the
            # gate at the end of the iteration can tell whether the
            # page still looks like the one the plan was built from.
            plan_fingerprint = batch_ctx.get("fingerprint")
            batch_continuation = True
            timings.note_cache("n/a")
        elif cached_obs is not None:
            raw_obs = cached_obs
            cached_obs = None
            timings.note_cache("n/a")
        else:
            cached = obs_cache.lookup(last_obs_url, last_obs_tab_id)
            if cached is not None:
                # No action executed since this observation was stored,
                # so the page cannot have changed because of the agent
                # — reuse it without a round trip. It is still
                # re-redacted below, exactly like the loop's existing
                # post-action observation reuse.
                raw_obs = cached
                timings.note_cache("hit")
            else:
                observe_started = time.perf_counter()
                _maybe = obs_factory()
                raw_obs = await _maybe if asyncio.iscoroutine(_maybe) else _maybe
                metrics("observe", observe_started)
                timings.note_observation_call()
                timings.note_cache("miss")
                # If the cache held an entry for this tab+URL with a
                # different fingerprint, the page changed while the
                # cache was invalid — the miss was necessary.
                if obs_cache.has_entry_for(observation_url(raw_obs), observation_tab_id(raw_obs)) and not obs_cache.check_fresh(raw_obs):
                    timings.note_stale_detected()
                obs_cache.store(raw_obs)
                last_obs_url = observation_url(raw_obs)
                last_obs_tab_id = observation_tab_id(raw_obs)
        # Tab registry sync: the tab the loop is OBSERVING is ground
        # truth for "a tab this task owns". The registry previously
        # only learned about tabs from `new_tab` actions that returned
        # an observation tabId — a tab opened any other way (a click
        # on a link that opens a new tab, a PDF opened in a new tab)
        # never registered, so the next select_tab to it was rejected
        # as "unknown tab" even though the planner had learned the id
        # from the observation itself (live Flipkart run 2026-11-18:
        # product page opened in a new tab, then "unknown tab" on the
        # switch). Register the observed tab here, every iteration,
        # idempotently; the gate below still rejects tabs the task has
        # never observed, so the operator's personal tabs stay out of
        # reach. Membership only — the active marker is NOT touched
        # here: it is owned by the post-action sync (a new_tab /
        # switch moves it), and stealing it on every observation
        # would mark the last-observed tab active even when the task
        # just switched elsewhere. The session's child registry is
        # synced the same way so the persisted session record matches.
        _observed_tab_id = observation_tab_id(raw_obs)
        if _observed_tab_id is not None:
            try:
                _register_tab_in_memory(
                    working_memory, int(_observed_tab_id),
                    url=observation_url(raw_obs) or "",
                )
            except (TypeError, ValueError):
                pass
            if session_id:
                try:
                    from .session_manager import session_manager
                    _sess = session_manager.get_session(session_id)
                    if _sess and int(_observed_tab_id) != _sess.primary_tab_id:
                        session_manager.register_child_tab(session_id, int(_observed_tab_id))
                except Exception:
                    pass
            # Prune closed tabs: the observation carries the task's
            # open tabs (``tabs``). A tab the operator closed is gone
            # from that list but would otherwise stay in the registry
            # as a zombie the select_tab gate lets through. Only a
            # fresh snapshot prunes (non-empty, containing the
            # observed tab); a missing list prunes nothing. The
            # primary tab is never pruned here.
            try:
                _obs_tabs = raw_obs.get("tabs") if isinstance(raw_obs, dict) else getattr(raw_obs, "tabs", None)
            except Exception:
                _obs_tabs = None
            if isinstance(_obs_tabs, list) and _obs_tabs:
                _open_ids: list[int] = []
                for _t in _obs_tabs:
                    if isinstance(_t, dict):
                        _tid = _t.get("tabId", _t.get("tab_id"))
                        if isinstance(_tid, int):
                            _open_ids.append(_tid)
                if int(_observed_tab_id) in _open_ids:
                    _pruned = _prune_tabs_not_in_observation(
                        working_memory, _open_ids,
                        observed_tab_id=int(_observed_tab_id),
                        primary_tab_id=working_memory.get("primary_tab_id"),
                    )
                    if _pruned and session_id:
                        try:
                            from .session_manager import session_manager
                            for _pid in _pruned:
                                session_manager.unregister_child_tab(session_id, int(_pid))
                        except Exception:
                            pass
        try:
            if batch_continuation:
                # The pinned payload is already redacted; re-running
                # redaction would be pure overhead.
                pass
            else:
                redact_started = time.perf_counter()
                payload, _decision = classify_and_redact(_to_obs(raw_obs), instruction=instruction)
                metrics("redact", redact_started)
            if post_takeover_no_screenshot:
                # Task 4: the first observation after takeover must not
                # carry a screenshot — the operator may have left a
                # password, card, or OTP visible on screen. The
                # redacted payload is the planner's view; the raw
                # screenshot is dropped from the UI frame as well, and
                # the step's own screenshot is suppressed below.
                payload.screenshot = None
                post_takeover_no_screenshot = False
                suppress_step_screenshot = True
                if isinstance(raw_obs, dict):
                    raw_obs["screenshot"] = None
                else:
                    try:
                        raw_obs.screenshot = None
                    except Exception:
                        pass
            else:
                # Task 10: zero retention — no screenshot ever reaches
                # the planner, so a rendered page (which may show a
                # password, card, or OTP the DOM redactor never saw)
                # is never sent to a provider or persisted.
                try:
                    from .zero_retention import is_enabled as _zr_enabled

                    if _zr_enabled():
                        from .zero_retention import strip_screenshot as _zr_strip

                        _zr_strip(payload, raw_obs)
                        suppress_step_screenshot = True
                except Exception:
                    pass
            progress("", observation=raw_obs)
        except PrivacyViolation:
            return {"final": "failed", "steps": steps_done, "summary": "privacy violation — payload not sent", "history": history}

        raw_url = str(
            getattr(raw_obs, "url", None)
            or (raw_obs.get("url") if isinstance(raw_obs, dict) else "")
            or ""
        )
        raw_title = str(
            getattr(raw_obs, "title", None)
            or (raw_obs.get("title") if isinstance(raw_obs, dict) else "")
            or ""
        )
        raw_text = str(
            getattr(raw_obs, "page_text", None)
            or (raw_obs.get("page_text") if isinstance(raw_obs, dict) else "")
            or getattr(raw_obs, "pageText", None)
            or (raw_obs.get("pageText") if isinstance(raw_obs, dict) else "")
            or getattr(raw_obs, "readable_text", None)
            or (raw_obs.get("readable_text") if isinstance(raw_obs, dict) else "")
            or ""
        )
        # Product image the page declares via og:image. The extension
        # sends it as camelCase "ogImage" in the raw dict (or as the
        # og_image attribute on a validated BrowserObservation); the
        # extractor re-validates it before it reaches any fact.
        raw_image = str(
            getattr(raw_obs, "og_image", None)
            or (raw_obs.get("ogImage") if isinstance(raw_obs, dict) else "")
            or ""
        )
        # -- Task 14: standards state for this observation ----------------
        # WebMCP tools ride the redacted payload (validated at
        # redaction time); the UCP profile is fetched here — same
        # origin only, egress-gated, cached per host for the task —
        # and both land in working_memory so validation and the prompt
        # can see them. The planner never sees a profile the loop did
        # not fetch and validate itself. This sits AFTER raw_url is
        # computed: the stash needs the current page's origin, and on
        # the first iteration raw_url does not exist yet above.
        if not batch_continuation:
            # WebMCP tools: always stashed (a UCP fetch failure below
            # must never drop them — the two are independent).
            try:
                working_memory["webmcp_tools"] = list(getattr(payload, "webmcp_tools", None) or [])
                working_memory["webmcp_origin"] = _origin_of(raw_url)
            except Exception:
                working_memory["webmcp_tools"] = []
                working_memory["webmcp_origin"] = ""
            # UCP profile: fetched per origin, cached for the task. A
            # missing profile URL means the merchant has no UCP
            # checkout. A FAILED fetch is different: the merchant
            # declared a profile URL but it could not be read (DNS,
            # egress, HTTP, invalid JSON) — record the reason instead
            # of silently treating it as "no UCP checkout".
            try:
                _page_origin = _origin_of(raw_url)
                _ucp_url = getattr(payload, "ucp_profile_url", None)
                if _ucp_url and _origin_of(_ucp_url) == _page_origin:
                    _ucp_cache = working_memory.setdefault("ucp_profiles", {})
                    if _page_origin not in _ucp_cache:
                        from .ucp import fetch_ucp_profile

                        _fetched = await asyncio.to_thread(
                            fetch_ucp_profile, _page_origin
                        )
                        # Cache the plain-dict form, not the UCPProfile
                        # object: working_memory is checkpointed as JSON,
                        # and a dataclass would break serialization.
                        _ucp_cache[_page_origin] = (
                            _fetched.to_dict() if _fetched is not None else None
                        )
                    _prof = _ucp_cache.get(_page_origin)
                    payload.ucp_profile = _prof
                    working_memory["ucp_profile"] = _prof
                    working_memory["ucp_profile_error"] = None
                    payload.ucp_profile_error = None
                else:
                    working_memory["ucp_profile"] = None
                    working_memory["ucp_profile_error"] = None
                    payload.ucp_profile_error = None
            except Exception as exc:
                working_memory["ucp_profile"] = None
                working_memory["ucp_profile_error"] = str(exc)[:200] or "UCP profile fetch failed"
                payload.ucp_profile_error = working_memory["ucp_profile_error"]
        # -- Task 4: takeover detection -----------------------------------
        # A login / payment / OTP / CAPTCHA surface must never be planned
        # on: the observation that detected it is the last one the agent
        # sees until the operator finishes the step themselves. The
        # planner is not called on this round at all.
        _trigger = detect_takeover_trigger(raw_url, payload.interactive, raw_text)
        # Takeover needs a gate. Production (run_task) always wires one;
        # a caller without one (e.g. a harness driving only the
        # confirmation gate) keeps the pre-Task 4 behaviour: the planner
        # plans on, and the confirmation gate halts consequential
        # actions. Failing closed here would break that legitimate flow.
        # Task 11: a pinned batch step plans from the same observation
        # this check already ran on — re-running it cannot fire.
        if not batch_continuation and _trigger is not None and takeover_gate is not None:
            _outcome = await _enter_takeover(_trigger)
            if _outcome == "completed":
                continue
            if _outcome == "already_done":
                pass  # already taken over once for this surface: proceed
            elif is_cancelled(task_id):
                return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
            else:
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, "", history, working_memory)
                return {"final": "failed", "steps": steps_done, "summary": _takeover_failure_summary(_outcome, _trigger), "history": history}
        # Task 11: a pinned batch step reads the same observation the
        # research extraction already ran on — nothing new to harvest.
        if not batch_continuation and raw_url and raw_text:
            try:
                from .extractors.research import (
                    build_price_record,
                    extract_page_research,
                    update_multi_site_tracker,
                )
                # Merge phase (v4, Stream A issue 4): pass the observation's
                # structured price metadata through (today the browser
                # observation carries none until the extension captures
                # JSON-LD/microdata, so the text-disambiguated record is
                # the structured source) and persist the record even when
                # no research fact is produced.
                _structured_price = (
                    raw_obs.get("price_info")
                    if isinstance(raw_obs, dict)
                    else None
                )
                fact = extract_page_research(
                    raw_url, raw_title, raw_text,
                    image_url=raw_image or None,
                    structured_price=_structured_price,
                )
                _price_record = build_price_record(
                    raw_url, raw_title, raw_text,
                    structured_price=_structured_price,
                    source="browser", task_id=task_id,
                )
                working_memory.setdefault("browser_price_records", {})[raw_url] = _price_record
                if fact:
                    if "collected_research" not in working_memory:
                        working_memory["collected_research"] = {}
                    working_memory["collected_research"][fact["domain"]] = fact
                if "multi_site_research" in working_memory:
                    working_memory["multi_site_research"] = update_multi_site_tracker(
                        working_memory["multi_site_research"],
                        raw_url,
                        raw_title,
                        raw_text,
                        working_memory.get("collected_research", {}),
                    )
                if working_memory.get("is_research"):
                    from .research.collector import harvest_page_evidence, is_search_results_page, extract_substantive_links_from_search
                    from .research.models import ResearchKnowledgePackage

                    pkg_data = working_memory.get("research_knowledge_package")
                    if pkg_data:
                        pkg = ResearchKnowledgePackage.from_dict(pkg_data) if isinstance(pkg_data, dict) else pkg_data
                        harvest_page_evidence(raw_url, raw_title, raw_text, pkg)
                        working_memory["research_knowledge_package"] = pkg.to_dict()
                        if is_search_results_page(raw_url, raw_title, raw_text):
                            interactive = getattr(raw_obs, "interactive", []) if raw_obs else []
                            links = extract_substantive_links_from_search(raw_url, interactive, raw_text)
                            if links:
                                if "pending_research_links" not in working_memory:
                                    working_memory["pending_research_links"] = []
                                for lk in links:
                                    url = lk.get("url") if isinstance(lk, dict) else lk
                                    if url and url not in working_memory["pending_research_links"]:
                                        working_memory["pending_research_links"].append(url)
                elif _track_research_evidence:
                    # Also harvest directly-visited non-search pages for tasks that
                    # completion_verifier classifies as RESEARCH even when dispatched via
                    # simple_search/browser_task rather than _run_research_task.
                    _record_results_page_as_research_source(
                        working_memory, task_id, instruction, raw_url, raw_title, raw_text
                    )
            except Exception:
                pass
        current_digest = _state_digest(raw_obs)

        h_view = _history_view(history, penalties, working_memory)
        payload_dict = payload.model_dump() if hasattr(payload, "model_dump") else payload
        # Planner providers are synchronous HTTP clients. Run them in a bounded
        # ThreadPoolExecutor so cancel/confirm endpoints stay responsive during a
        # slow model call, and active worker threads cannot exceed MAX_CONCURRENT_PLANNERS.
        raw_plan = None
        plan_started = time.perf_counter()
        if is_cancelled(task_id):
            return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
        planner_executor = get_planner_executor()
        loop = asyncio.get_running_loop()

        plan_deadline = time.monotonic() + PLANNER_TIMEOUT_S
        MAX_PLAN_RETRIES = 2
        # The attempt loop covers the transient budget too: non-transient
        # errors still stop after MAX_PLAN_RETRIES (the fail check
        # below), transient ones get MAX_TRANSIENT_PLAN_RETRIES.
        for plan_attempt in range(max(MAX_PLAN_RETRIES, MAX_TRANSIENT_PLAN_RETRIES)):
            if batch_continuation:
                # Task 11: no planner call — execute the next step of
                # the already-validated plan. The stub keeps the shared
                # post-plan code (notes, completion paths) working.
                raw_plan = {"goal": instruction, "steps": steps}
                break
            time_left = plan_deadline - time.monotonic()
            if time_left <= 0 and plan_attempt > 0:
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                return {
                    "final": "failed",
                    "steps": steps_done,
                    "summary": f"Planner timed out: shared planning deadline ({int(PLANNER_TIMEOUT_S)}s) expired (step {steps_done} state preserved).", "history": history,
                }
            try:
                timings.note_planner_call()
                raw_plan = await asyncio.wait_for(
                    loop.run_in_executor(
                        planner_executor,
                        _call_planner,
                        planner,
                        instruction,
                        payload_dict,
                        h_view,
                        working_memory,
                        plan_deadline,
                    ),
                    timeout=max(0.001, time_left),
                )
                break
            except asyncio.TimeoutError:
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                return {
                    "final": "failed",
                    "steps": steps_done,
                    "summary": f"Planner timed out: model provider did not respond within {int(PLANNER_TIMEOUT_S)}s deadline (step {steps_done} state preserved).", "history": history,
                }
            except ValueError as exc:
                invalid_plans += 1
                reason = redact_text_urls(str(exc))[:300]
                penalties.append(
                    f"invalid plan ({reason}); re-emit a valid plan. Every click/type "
                    "needs target.targetId or target.name from the page context."
                )
                if invalid_plans >= MAX_INVALID_PLANS:
                    _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                    return {
                        "final": "failed",
                        "steps": steps_done,
                        "summary": f"Task incomplete: the planner could not produce a valid action ({reason}).", "history": history,
                    }
                progress(f"Replanning after invalid plan: {reason}")
                break
            except ProviderUnavailable as exc:
                err_text = str(exc)
                retry_s = 0.0
                try:
                    from .providers.limits import parse_retry_seconds
                    retry_s = parse_retry_seconds(err_text)
                except Exception:
                    pass

                # Transient network/DNS blips (the gateway unreachable)
                # earn more attempts with a growing backoff (2s, 5s,
                # 10s): the old 2-attempt / 1.5s loop killed a live
                # price hunt on a DNS blip that lasted a few seconds.
                # Auth, quota and plan-shape failures keep the old
                # fast-fail behaviour.
                is_transient = is_transient_planner_error(err_text)
                limit = MAX_TRANSIENT_PLAN_RETRIES if is_transient else MAX_PLAN_RETRIES

                # If cooldown is long (> 3.0s) or explicitly in quota exhaustion, do not repeatedly call providers still in cooldown
                is_long_cooldown = retry_s > 3.0 or "quota exhausted" in err_text or "1m" in err_text
                if is_long_cooldown or plan_attempt + 1 >= limit:
                    _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                    # Error attribution: name the failing hop. A
                    # planner-call failure says nothing about the
                    # requested sites — no browser navigation was
                    # attempted in this step, so the sites were never
                    # tested and must not be blamed for it.
                    suffix = (
                        " The planner call itself failed (the model gateway could not be reached); "
                        "this says nothing about the requested sites, which were not tested."
                        if is_transient else ""
                    )
                    return {
                        "final": "failed",
                        "steps": steps_done,
                        "summary": f"Planner unavailable: {redact_text_urls(err_text)[:400]} (step {steps_done} state preserved).{suffix}", "history": history,
                    }

                if is_transient:
                    wait_time = max(retry_s + 0.5, transient_plan_backoff_s(plan_attempt))
                else:
                    wait_time = max(retry_s + 0.5, 1.5)
                # Never sleep past the shared planning deadline: the
                # next iteration reports the timeout instead.
                time_left = plan_deadline - time.monotonic()
                wait_time = min(wait_time, max(0.0, time_left))
                progress(f"Provider unavailable; retrying ({plan_attempt + 1}/{limit})...")
                await asyncio.sleep(wait_time)
                continue
            finally:
                metrics("plan", plan_started)
        if is_cancelled(task_id):
            return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
        if raw_plan is None:
            if invalid_plans > 0:
                continue
            return {"final": "failed", "steps": steps_done, "summary": "planner returned a non-object plan", "history": history}
        invalid_plans = 0
        if not isinstance(raw_plan, dict):
            return {"final": "failed", "steps": steps_done, "summary": "planner returned a non-object plan", "history": history}

        new_notes = raw_plan.get("notes")
        if new_notes:
            existing = working_memory.get("notes")
            if existing and existing != str(new_notes) and str(new_notes) not in existing:
                working_memory["notes"] = f"{existing}\n- {new_notes}"[:MAX_NOTES_CHARS]
            else:
                working_memory["notes"] = str(new_notes)[:MAX_NOTES_CHARS]

        steps = raw_plan.get("steps", [])
        if not steps:
            final_ans = raw_plan.get("answer") or raw_plan.get("summary")
            summary_msg = final_ans if final_ans else _summary(raw_obs, history)
            ms_tracker = working_memory.get("multi_site_research")
            if ms_tracker:
                try:
                    from .extractors.research import is_multi_site_task_complete, get_pending_sites, format_comparison_table, extract_target_product_query
                    if not is_multi_site_task_complete(ms_tracker):
                        pending = get_pending_sites(ms_tracker)
                        if pending:
                            penalties.append(
                                f"Multi-site task incomplete: {len(pending)} websites remaining to compare: {', '.join(s['name'] for s in pending)}. Do not conclude yet."
                            )
                            next_s = pending[0]
                            cur_host = (urlsplit(raw_url).hostname or "").lower()
                            is_on_next_s = cur_host and any(d in cur_host for d in next_s.get("domains", []))
                            if is_on_next_s:
                                interactive = getattr(raw_obs, "interactive", []) if raw_obs else []
                                search_el = None
                                for el in (interactive or []):
                                    name = str(getattr(el, "name", "") or (el.get("name") if isinstance(el, dict) else "")).lower()
                                    role = str(getattr(el, "role", "") or (el.get("role") if isinstance(el, dict) else "")).lower()
                                    if role in ("searchbox", "combobox") or "search" in name:
                                        search_el = el
                                        break
                                query = extract_target_product_query(instruction)
                                if search_el and query:
                                    t_id = getattr(search_el, "target_id", None) or (search_el.get("targetId") if isinstance(search_el, dict) else "search")
                                    t_name = getattr(search_el, "name", None) or (search_el.get("name") if isinstance(search_el, dict) else "Search")
                                    action = {
                                        "type": "type",
                                        "risk": "write",
                                        "target": {"targetId": t_id, "name": t_name},
                                        "params": {"text": query, "submit": True},
                                        "verify": f"searched for {query}",
                                        "timeoutMs": 15000,
                                    }
                                    first = {"why": f"On {next_s['name']}: searching for '{query}'", "action": action}
                                    steps = [first]
                                else:
                                    next_s["status"] = "unavailable"
                                    next_s["reason"] = f"No search input or listing found on {next_s['name']}"
                                    remaining = get_pending_sites(ms_tracker)
                                    if remaining:
                                        rem = remaining[0]
                                        action = {
                                            "type": "navigate",
                                            "risk": "write",
                                            "params": {"url": rem["default_url"]},
                                            "verify": f"navigated to {rem['name']}",
                                            "timeoutMs": 15000,
                                        }
                                        first = {"why": f"Moving to next comparison site: navigating to {rem['name']}", "action": action}
                                        steps = [first]
                            else:
                                first = {
                                    "why": f"Continuing multi-site comparison: navigating to {next_s['name']}",
                                    "action": {
                                        "type": "navigate",
                                        "risk": "write",
                                        "params": {"url": next_s["default_url"]},
                                        "verify": f"navigated to {next_s['name']}",
                                        "timeoutMs": 15000,
                                    },
                                }
                                steps = [first]
                                action = first["action"]
                        else:
                            return {
                                "final": "failed",
                                "steps": steps_done,
                                "summary": summary_msg or "Task incomplete: requested comparison websites were not all visited.",
                                "history": history, "url": raw_url, "last_obs": raw_obs,
                            }
                    else:
                        comp_table = format_comparison_table(ms_tracker, instruction)
                        if comp_table and "Price & Availability Comparison" not in summary_msg:
                            summary_msg = f"{summary_msg}\n\n{comp_table}" if summary_msg else comp_table
                        # Fix 5: after a comparison with verified
                        # listings finishes, proactively offer the
                        # alert (live case: the Fit3 verdict never
                        # asked "do you want me to alert you?", so
                        # the user never reached the daily digest).
                        # No offer when nothing was verified — the
                        # verifier already fails that turn honestly.
                        from .continuous_monitoring_companion import ALERT_OFFER_MARKER, ALERT_OFFER_TEXT
                        from .extractors.research import get_completed_sites
                        if get_completed_sites(ms_tracker) and ALERT_OFFER_MARKER not in summary_msg:
                            summary_msg = f"{summary_msg}\n\n{ALERT_OFFER_TEXT}" if summary_msg else ALERT_OFFER_TEXT
                except Exception:
                    pass
            if not steps:
                if raw_plan.get("blocked"):
                    return {"final": "failed", "steps": steps_done,
                            "summary": summary_msg or "Task incomplete: the result could not be verified.",
                            "history": history, "url": raw_url, "last_obs": raw_obs, "working_memory": working_memory}

                if working_memory.get("is_research"):
                    from .research.collector import is_search_results_page
                    inst_lower = (instruction or "").lower()
                    requires_multi = any(k in inst_lower for k in ["multiple", "compare", "credible sources", "independent sources", "different sources", "cross-reference"])

                    pkg_data = working_memory.get("research_knowledge_package") or {}
                    sources = pkg_data.get("sources") or {}
                    substantive_domains = set()
                    for s in sources.values():
                        s_url = s.get("url", "")
                        dom = s.get("domain", "")
                        if dom and not is_search_results_page(s_url):
                            parts = dom.lower().split(".")
                            root_dom = ".".join(parts[-2:]) if len(parts) >= 2 else dom.lower()
                            substantive_domains.add(root_dom)

                    pending_links = list(working_memory.get("pending_research_links") or [])
                    is_on_search = is_search_results_page(raw_url, raw_title, raw_text)

                    from .research.adaptive_planner import (
                        ResearchPlan,
                        detect_evidence_gaps,
                        generate_targeted_gap_queries,
                    )
                    plan_data = working_memory.get("research_plan")
                    plan = ResearchPlan.model_validate(plan_data) if plan_data else None
                    min_required_sources = plan.min_sources if plan else (2 if requires_multi else 1)

                    # 1. If currently on a search page and we have pending extracted article links:
                    if is_on_search and pending_links:
                        next_url = pending_links.pop(0)
                        working_memory["pending_research_links"] = pending_links
                        first = {
                            "why": f"Navigating from search results to substantive article: {next_url}",
                            "action": {
                                "type": "navigate",
                                "risk": "write",
                                "params": {"url": next_url},
                                "verify": "navigated to substantive research article",
                                "timeoutMs": 15000,
                            },
                        }
                        steps = [first]

                    # 2. Dynamic source requirement (adapts to simple=1, standard=2, complex=3+):
                    elif len(substantive_domains) < min_required_sources:
                        if pending_links:
                            next_url = pending_links.pop(0)
                            working_memory["pending_research_links"] = pending_links
                            first = {
                                "why": f"Navigating to additional independent source ({len(substantive_domains)}/{min_required_sources}): {next_url}",
                                "action": {
                                    "type": "navigate",
                                    "risk": "write",
                                    "params": {"url": next_url},
                                    "verify": "navigated to independent research source",
                                    "timeoutMs": 15000,
                                },
                            }
                            steps = [first]
                            penalties.append(f"Adaptive source requirement ({len(substantive_domains)}/{min_required_sources} visited). Moving to next source: {next_url}.")
                        else:
                            cand_sources = (working_memory.get("autonomous_discovery") or {}).get("candidate_sources", [])
                            unvisited_cand = []
                            for c in cand_sources:
                                c_dom = (c.get("domain") or "").lower()
                                parts = c_dom.split(".")
                                c_root = ".".join(parts[-2:]) if len(parts) >= 2 else c_dom
                                if c_root and c_root not in substantive_domains:
                                    unvisited_cand.append(c)
                            if unvisited_cand:
                                next_cand = unvisited_cand[0]
                                first = {
                                    "why": f"Navigating to independent candidate source ({next_cand.get('domain')}): {next_cand.get('url')}",
                                    "action": {
                                        "type": "navigate",
                                        "risk": "write",
                                        "params": {"url": next_cand["url"]},
                                        "verify": f"navigated to {next_cand.get('domain')}",
                                        "timeoutMs": 15000,
                                    },
                                }
                                steps = [first]
                                penalties.append(f"Adaptive source requirement ({len(substantive_domains)}/{min_required_sources} visited). Moving to {next_cand.get('domain')}.")
                            else:
                                if len(substantive_domains) == 0:
                                    return {
                                        "final": "failed",
                                        "steps": steps_done,
                                        "summary": f"Research incomplete: No independent sources could be verified.\n\n{summary_msg}",
                                        "history": history,
                                        "url": raw_url,
                                        "last_obs": raw_obs,
                                        "working_memory": working_memory,
                                    }

                    # 3. Adaptive Research Expansion (Evidence Gap Detection across subtopics)
                    elif plan and pkg_data:
                        pkg_obj = ResearchKnowledgePackage.from_dict(pkg_data) if isinstance(pkg_data, dict) else pkg_data
                        gaps = detect_evidence_gaps(plan, pkg_obj)
                        if gaps and plan.expansion_count < plan.max_expansions:
                            plan.expansion_count += 1
                            working_memory["research_plan"] = plan.model_dump()
                            gap_queries = generate_targeted_gap_queries(gaps, plan.topic_title)
                            if gap_queries:
                                targeted_q = gap_queries[0]
                                disc = working_memory.get("autonomous_discovery") or {}
                                cat = disc.get("category", "")
                                if cat == "software_architecture":
                                    gap_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(targeted_q)}+architecture"
                                elif cat == "cloud_services":
                                    gap_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(targeted_q)}+documentation"
                                elif cat == "shopping":
                                    gap_url = f"https://www.amazon.in/s?k={urllib.parse.quote_plus(targeted_q)}" if working_memory.get("user_region") == "IN" else f"https://www.google.com/search?q={urllib.parse.quote_plus(targeted_q)}"
                                else:
                                    gap_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(targeted_q)}"
                                first = {
                                    "why": f"Evidence gap detected for subtopic '{gaps[0].title}'. Expanding research with targeted query: {targeted_q}",
                                    "action": {
                                        "type": "navigate",
                                        "risk": "write",
                                        "params": {"url": gap_url},
                                        "verify": f"navigated to search results for {targeted_q}",
                                        "timeoutMs": 15000,
                                    },
                                }
                                steps = [first]
                                penalties.append(
                                    f"Adaptive expansion ({plan.expansion_count}/{plan.max_expansions}): Subtopic '{gaps[0].title}' lacks verified evidence. Investigating '{targeted_q}'."
                                )

                if not steps:
                    if working_memory.get("is_research"):
                        summary_msg = _finalize_research_summary(
                            task_id, conversation_id, working_memory, summary_msg
                        )
                    elif _track_research_evidence and raw_url and raw_text:
                        _record_results_page_as_research_source(
                            working_memory, task_id, instruction, raw_url, raw_title, raw_text
                        )
                    return {"final": "completed", "steps": steps_done, "summary": summary_msg,
                            "history": history, "url": raw_url, "last_obs": raw_obs, "working_memory": working_memory}

        if not batch_continuation and isinstance(steps, list):
            # Task 11: build the AX tree once per plan (not once per
            # step — the validator already built it once more).
            # NOTE: the plan is deliberately NOT trimmed to its batch
            # prefix here. The Requirement 8 dedup below and the
            # checker both need the FULL plan: a redundant steps[0]
            # must be skippable in favour of steps[1], and a flag on
            # any step must block the whole plan. The trim happens
            # just before execution, once `first` is final.
            plan_tree, plan_refs = _plan_tree_and_refs(payload)
            plan_url = raw_url
            # REVIEW (Task 11 audit): fingerprint the observation the
            # plan was built from, for the batch gate below. The raw
            # observation is fingerprinted (not the redacted payload):
            # the post-action observation the gate compares against is
            # raw too, so the two are computed over the same shape.
            plan_fingerprint = observation_fingerprint(raw_obs)

        first = steps[0] if isinstance(steps, list) else None
        action = first.get("action") if isinstance(first, dict) else None
        if not isinstance(action, dict) or not action.get("type"):
            # Belt-and-braces: every real provider is schema-validated, but a
            # malformed injected plan must never crash the loop with a KeyError.
            return {"final": "failed", "steps": steps_done, "summary": "planner returned a malformed step", "history": history}

        # Requirement 8: Never repeat completed browser actions after fallback
        if _is_redundant_completed_action(action, history, raw_url):
            if len(steps) > 1:
                first = steps[1]
                action = first.get("action") if isinstance(first, dict) else None
                if not isinstance(action, dict) or not action.get("type"):
                    action = None
            else:
                action = None
                ms_tracker = working_memory.get("multi_site_research")
                if ms_tracker:
                    try:
                        from .extractors.research import is_multi_site_task_complete, get_pending_sites
                        if not is_multi_site_task_complete(ms_tracker):
                            pending = get_pending_sites(ms_tracker)
                            if pending:
                                next_site = pending[0]
                                cur_h = (urlsplit(raw_url).hostname or "").lower()
                                if cur_h and any(d in cur_h for d in next_site.get("domains", [])):
                                    rem = [s for s in pending if not any(d in cur_h for d in s.get("domains", []))]
                                    if rem:
                                        next_site = rem[0]
                                action = {
                                    "type": "navigate",
                                    "risk": "write",
                                    "params": {"url": next_site["default_url"]},
                                    "verify": f"navigated to {next_site['name']}",
                                    "timeoutMs": 15000,
                                }
                                first = {"why": f"Action was redundant. Transitioning to pending comparison site {next_site['name']}", "action": action}
                    except Exception:
                        pass
                if action is None:
                    if working_memory.get("collected_research") or working_memory.get("notes"):
                        # If multi-site tracker is present and not complete, do NOT complete prematurely
                        if not ms_tracker or is_multi_site_task_complete(ms_tracker):
                            summary_notes = working_memory.get("notes") or "Research completed."
                            pkg_data = working_memory.get("research_knowledge_package") or {}
                            if working_memory.get("is_research") and not (
                                pkg_data.get("sources")
                                or pkg_data.get("evidence")
                                or pkg_data.get("tables")
                            ):
                                # One bounded retry before the honest
                                # failure: the planner gave up by repeating
                                # its first navigation without ever loading
                                # a source page (live 2026-11-19: "black
                                # holes facts" search, then nothing). If a
                                # next source is already queued, give the
                                # planner one more turn pointed at it; if
                                # the retry is used up or no source is
                                # queued, fail honestly as before.
                                _retry_url = None
                                if not working_memory.get("research_incomplete_retry_used"):
                                    _pending_links = list(working_memory.get("pending_research_links") or [])
                                    if _pending_links:
                                        # PEEK, don't pop (review #4, S4):
                                        # the link leaves the queue only
                                        # once the planner actually
                                        # navigates to it (see the
                                        # consume step after history.append).
                                        _retry_url = _pending_links[0]
                                        working_memory["research_retry_url"] = _retry_url
                                    else:
                                        for _cand in (working_memory.get("autonomous_discovery") or {}).get("candidate_sources", []) or []:
                                            _cand_url = _cand.get("url") if isinstance(_cand, dict) else None
                                            if _cand_url and _cand_url != raw_url:
                                                _retry_url = _cand_url
                                                break
                                if _retry_url:
                                    working_memory["research_incomplete_retry_used"] = True
                                    penalties.append(
                                        "Research retry (1 of 1): the source page did not load and no "
                                        f"evidence was collected. Navigate to the next source now: {_retry_url}. "
                                        "Collect evidence from that page instead of repeating the search."
                                    )
                                    continue
                                # The task repeated its first navigation without
                                # ever loading a source page. Report this honestly
                                # instead of claiming a completed research run.
                                return {
                                    "final": "failed",
                                    "steps": steps_done,
                                    "summary": (
                                        "Research incomplete: the source page did not load, "
                                        "so no sources or evidence were collected and no "
                                        "deliverable was generated."
                                    ),
                                    "history": history, "url": raw_url, "last_obs": raw_obs,
                                }
                            summary_notes = _finalize_research_summary(
                                task_id, conversation_id, working_memory, summary_notes
                            )
                            return {"final": "completed", "steps": steps_done, "summary": summary_notes,
                                    "history": history, "url": raw_url, "last_obs": raw_obs}
                    redundant_repeats += 1
                    if redundant_repeats >= 5:
                        return {
                            "final": "budget_exceeded",
                            "steps": steps_done,
                            "summary": (
                                "Loop detected: the planner repeated a completed action "
                                f"{redundant_repeats} times in a row with no progress."
                            ),
                            "history": history,
                        }
                    penalties.append(
                        "You emitted an action that was already executed and completed in a previous step. Do not repeat completed browser actions."
                    )
                    continue

        # Loop prevention & chat auto-completion (host-scoped; no false
        # positives on ordinary search forms that happen to have a send button).
        if history and history[-1].get("result_ok"):
            if _auto_complete_after_send(history, action, raw_url):
                # Post-send verification: a successful composer submit
                # is not proof the message sent. The sent bubble must
                # be visible in the fresh observation. If it is not,
                # give the page up to two more turns to show it (render
                # lag) — then complete honestly with the qualifier
                # instead of looping or re-sending. Never silently
                # claim a verified send.
                if _send_visible_in_page(history, raw_text):
                    notes_summary = working_memory.get("notes") or "Message successfully sent to recipient."
                    notes_summary = _finalize_research_summary(
                        task_id, conversation_id, working_memory, notes_summary
                    )
                    return {
                        "final": "completed",
                        "steps": steps_done,
                        "summary": notes_summary if working_memory.get("is_research")
                        else f"Completed: {notes_summary[:160]}",
                        "history": history,
                    }
                _unverified = int(working_memory.get("send_unverified_turns") or 0) + 1
                working_memory["send_unverified_turns"] = _unverified
                if _unverified >= 2:
                    notes_summary = (
                        "Message sent, but the sent message could not be confirmed in the chat "
                        "— please check WhatsApp to confirm it arrived."
                    )
                    return {
                        "final": "completed",
                        "steps": steps_done,
                        "summary": notes_summary,
                        "history": history,
                    }
                penalties.append(
                    "The message was typed and submitted, but the sent message is not visible "
                    "in the chat yet. Check whether it actually sent before doing anything else — "
                    "do not type or send it again."
                )
                continue

            # Stream 4: form-result reading. The search form was already
            # submitted and the fresh page text shows results (or says
            # the search returned nothing), but the planner is about to
            # re-fill the form. That is the YatraDemo 50-step loop: the
            # results were on the page while the agent kept re-typing
            # the same fields. First time: penalise and re-plan so the
            # planner reads the results from <page-context> instead.
            # Second time on an answer task (cheapest/price/list): stop
            # and complete from the results actually visible, instead
            # of burning the step budget. Action tasks (book/buy) only
            # ever get the penalty — their next step is a result click,
            # which is not a refill and is never intercepted here.
            _results_state = _results_state_in_text(raw_text)
            if (
                _results_state is not None
                and _search_submitted_in_history(history)
                and _is_form_refill_action(action)
                # Merge phase (wiring): a refill carrying a NEW value for
                # its field is a genuine refinement (new date / operator),
                # not the re-fill loop — let it (and the Search click that
                # submits it) execute instead of penalising it forever.
                and not _refill_differs_from_submitted(action, history, working_memory, raw_text)
            ):
                _prompted_key = "form_results_read_prompted"
                if not working_memory.get(_prompted_key):
                    working_memory[_prompted_key] = _results_state
                    if _results_state == "empty":
                        penalties.append(
                            "The search was already submitted and the page says it returned no options. "
                            "Do NOT re-type the same search fields or click Search again with the same values — "
                            "say the search returned nothing, or change the search (different date, route, or filters)."
                        )
                    else:
                        penalties.append(
                            "The search results are already on this page — the priced options are quoted in "
                            "<page-context>. Read them from the page text and answer from them. Do NOT re-type "
                            "the search fields, change the date, or click Search again."
                        )
                    continue
                if _results_state == "results" and _ANSWER_REQUEST_RE.search(instruction or ""):
                    _result_summary = _extract_result_summary(raw_text)
                    if _result_summary:
                        # Stream 4: record the results page as the research
                        # source behind this answer (see
                        # _record_results_page_as_research_source) — the
                        # verifier classifies this instruction as RESEARCH
                        # and would otherwise discard the correct answer
                        # for having no package source.
                        _record_results_page_as_research_source(
                            working_memory, task_id, instruction, raw_url, raw_title, raw_text
                        )
                        return {
                            "final": "completed",
                            "steps": steps_done,
                            "summary": _result_summary,
                            "history": history,
                            "url": raw_url,
                            "last_obs": raw_obs,
                        }
                    penalties.append(
                        "The search results are already on this page, but no priced option could be read from "
                        "the page text. Quote exactly what the results section shows instead of re-filling the form."
                    )
                    continue
                penalties.append(
                    "The search results are already on this page. Do NOT re-fill the search form — "
                    "act on the results shown (select an option, open details) or conclude from them."
                )
                continue

            # State-aware loop detection: detect repeated actions with zero page state change
            if last_digest is not None and current_digest == last_digest:
                last_entry = history[-1]
                last_act = last_entry.get("action") or {}
                if _actions_match(last_act, action):
                    zero_change_repeats += 1
                    if zero_change_repeats >= 3 and action.get("type") != "scroll":
                        return {
                            "final": "budget_exceeded",
                            "steps": steps_done,
                            "summary": f"Loop detected: action '{action.get('type')}' repeated on identical page state with zero effect.",
                            "history": history,
                        }
                    if zero_change_repeats >= 1 and action.get("type") != "scroll":
                        penalties.append(
                            f"State-aware loop warning: action '{action.get('type')}' was already executed on this exact page state, but produced zero state change (URL and DOM remain identical). Do not repeat this action without changing target or strategy. If navigating, select an alternative link or conclude."
                        )
                else:
                    zero_change_repeats = 0
            else:
                zero_change_repeats = 0

            consecutive_repeats = 0
            for h in reversed(history):
                if h.get("result_ok") and _actions_match(h.get("action", {}), action):
                    consecutive_repeats += 1
                else:
                    break

            if action.get("type") == "scroll":
                if consecutive_repeats >= 3:
                    return {
                        "final": "budget_exceeded",
                        "steps": steps_done,
                        "summary": "Loop detected: repeated scrolling without selecting a target or finding progress.",
                        "history": history,
                    }
                if consecutive_repeats >= 1:
                    penalties.append(
                        "Loop warning: You have already scrolled down. Do not scroll again. Look at the available links in <page-context> and click a matching product/result, or conclude if information is found."
                    )
            else:
                if consecutive_repeats >= 3:
                    return {
                        "final": "budget_exceeded",
                        "steps": steps_done,
                        "summary": f"Loop detected: action '{action.get('type')}' repeated {consecutive_repeats + 1} times without progress.",
                        "history": history,
                    }
                if consecutive_repeats >= 1:
                    penalties.append(f"loop warning: action '{action.get('type')}' was already completed. Do not repeat it; proceed to next step or conclude.")

        # Repeated-failure loop detection: the checks above only run
        # when the last step SUCCEEDED, so a planner that keeps
        # re-emitting an action that FAILS with the same error was
        # never stopped — it burned the whole step budget one failure
        # at a time (live Flipkart run 2026-11-17: 38 identical
        # popup-close clicks, each STALE_TARGET as the page
        # re-rendered). Count trailing failures of this same action
        # with this same error; three in a row stops the task, one
        # earns a warning penalty — mirroring the success-path
        # thresholds above. Runs on every iteration, regardless of
        # the last step's outcome. Errors are compared by normalized
        # cause, not raw text: the extension embeds the changing
        # target (refs, ids, coords) in the message, so two failures
        # with the same cause never share a raw string.
        failed_repeats = 0
        if history and history[-1].get("result_ok") is False and history[-1].get("error"):
            _last_err = history[-1].get("error")
            _last_key = _normalize_loop_error(_last_err)
            if _last_key:
                for _h in reversed(history):
                    if (
                        _h.get("result_ok") is False
                        and _failure_action_matches(_h.get("action", {}), action)
                        and _normalize_loop_error(_h.get("error")) == _last_key
                    ):
                        failed_repeats += 1
                    else:
                        break
            if failed_repeats >= 3:
                return {
                    "final": "budget_exceeded",
                    "steps": steps_done,
                    "summary": (
                        f"Loop detected: action '{action.get('type')}' failed "
                        f"{failed_repeats} times in a row with the same error "
                        f"({_last_err}); stopping instead of repeating it."
                    ),
                    "history": history,
                }
            if failed_repeats >= 1:
                penalties.append(
                    f"Repeated failure warning: action '{action.get('type')}' already "
                    f"failed {failed_repeats} time(s) with the same error ({_last_err}). "
                    "Do not repeat it without a new target or strategy; conclude if "
                    "the goal cannot be reached."
                )

        # Stream B: identical-step dedup. The detectors above only
        # count strictly consecutive history entries, so a
        # click-pause-click sequence evades all of them — live
        # LeetCode 2026-12-03: click the Google result (no
        # navigation), pause, click the SAME result again, then
        # "could not open LeetCode". When the planner proposes the
        # same action+target as the last consequential step and
        # that step already FAILED, do NOT re-execute it: penalise,
        # re-observe and re-plan instead. Intervening pause/wait/
        # observe steps are skipped when looking back (they change
        # nothing). The second such proposal stops the task honestly
        # — it counts toward the loop-detection budget via
        # _identical_step_proposals, which a later verified step
        # resets (the page has genuinely moved on, so retrying an
        # old step there is legitimate).
        _last_consequential = None
        for _h in reversed(history):
            _ha = _h.get("action") or {}
            if _ha.get("type") in {"pause", "wait", "observe"}:
                continue
            _last_consequential = _h
            break
        _last_act = (
            _last_consequential.get("action") or {}
            if _last_consequential is not None
            else {}
        )
        _last_tid = (_last_act.get("target") or {}).get("targetId")
        _new_tid = (action.get("target") or {}).get("targetId")
        # A recovery re-target is NOT a repeat: after STALE_TARGET
        # the planner re-observes and clicks the relocated element
        # (same name, NEW targetId — scenario F). Only the literally
        # same target counts as identical here; a fresh targetId
        # means the planner adapted, and blocking it would break
        # dynamic-page recovery.
        _retargeted = bool(
            _last_tid and _new_tid and str(_last_tid) != str(_new_tid)
        )
        if (
            _last_consequential is not None
            and not _retargeted
            and _actions_match(_last_act, action)
        ):
            # Only an ACTUAL failure counts as dead: a step that
            # executed ok but was never outcome-verified is a
            # successful step, and repeating it can be legitimate
            # (re-search after refining a form, re-clicking a submit
            # button). The state-aware detector below owns the
            # "succeeded but changed nothing" case. Treating
            # unverified as dead blocked the re-search click in
            # test_refinement_search_after_first_search_executes and
            # pre-empted the state-aware detector's "identical page
            # state" verdict in
            # test_state_aware_loop_detection_identical_state.
            # A failed click (e.g. the LeetCode click rewritten to
            # ok:False NAVIGATION_FAILED by the post-click check)
            # still lands here via result_ok False.
            _prev_dead = (
                _last_consequential.get("result_ok") is False
                or _last_consequential.get("status") == "failed"
            )
            if _prev_dead:
                _dedup_count = int(working_memory.get("_identical_step_proposals") or 0) + 1
                working_memory["_identical_step_proposals"] = _dedup_count
                if _dedup_count >= 2:
                    return {
                        "final": "budget_exceeded",
                        "steps": steps_done,
                        "summary": (
                            f"Loop detected: action '{action.get('type')}' on the same target "
                            "was proposed again after it already failed; "
                            "stopping instead of re-executing it."
                        ),
                        "history": history,
                    }
                penalties.append(
                    f"Do not repeat the {action.get('type')} step on the same target: it already "
                    "failed. Re-observe and choose a different target or "
                    "strategy, or conclude if the goal cannot be reached."
                )
                continue

        # Consecutive-failure loop detection: the check above only fires
        # for the SAME action with the SAME normalized error. A planner
        # that cycles targets (or hits varied errors) resets that counter
        # every time — live 2026-11-19: ten consecutive failed clicks on
        # Google result links, each a different target / different error,
        # and the task ran 25 steps / 213s and delivered nothing. Count
        # trailing failed steps regardless of target or error; five in a
        # row with zero progress stops the task. A warning at two gives
        # the planner one chance to change strategy first.
        # Tradeoff (review #4, S5): the run is per-HOST, not global —
        # a research task probing five dead candidate sources on five
        # different hosts is legitimate exploration, not a loop, so a
        # host change restarts the count. Five failures on ONE host
        # (the live case: one flaky page) still stop the task.
        # Global cap (review #5, S9): the per-host reset is evadable by
        # alternating hosts — twelve consecutive failures on alternating
        # hosts, distinct URLs and alternating errors defeated every
        # detector at once. Ten consecutive failures with zero progress
        # stop the task regardless of host, while the five-source
        # exploration allowance (fewer than ten) is preserved. The
        # global count is its own pass: the per-host loop below breaks
        # on the first host change, so it cannot count across hosts.
        _consec_failed_global = 0
        for _h in reversed(history):
            if _h.get("result_ok") is False:
                _consec_failed_global += 1
            else:
                break
        _consec_failed = 0
        _consec_host: Optional[str] = None
        for _h in reversed(history):
            if _h.get("result_ok") is False:
                _h_host = _fail_host(_h, raw_url)
                if _consec_host is None:
                    _consec_host = _h_host
                elif _h_host != _consec_host:
                    break
                _consec_failed += 1
            else:
                break
        if _consec_failed_global >= 10:
            _last_err_text = ""
            if history and history[-1].get("error"):
                _last_err_text = f" (last error: {history[-1].get('error')})"
            return {
                "final": "budget_exceeded",
                "steps": steps_done,
                "summary": (
                    f"Loop detected: {_consec_failed_global} consecutive failed steps "
                    f"with no progress across hosts{_last_err_text}; stopping instead of "
                    "repeating it."
                ),
                "history": history,
            }
        if _consec_failed >= 5:
            _last_err_text = ""
            if history and history[-1].get("error"):
                _last_err_text = f" (last error: {history[-1].get('error')})"
            return {
                "final": "budget_exceeded",
                "steps": steps_done,
                "summary": (
                    f"Loop detected: {_consec_failed} consecutive failed steps "
                    f"with no progress{_last_err_text}; stopping instead of "
                    "repeating it."
                ),
                "history": history,
            }
        if _consec_failed >= 2:
            penalties.append(
                f"Consecutive failure warning: {_consec_failed} steps in a row "
                "have failed with no progress. Change target or strategy, or "
                "conclude if the goal cannot be reached."
            )

        # Task 7: resolve element refs against this *redacted*
        # observation before anything executes. A ref the planner quoted
        # is looked up in the current accessibility tree; a match pins
        # the live target id and a coordinate fallback. A ref that is
        # gone (or whose element changed role/name) is stale: re-observe
        # once and replan on the fresh tree; a second stale ref in a row
        # fails honestly with "element no longer found" instead of
        # clicking whatever now sits at those coordinates. Actions
        # without a ref keep the legacy name-based semantic match below.
        # Ground ambiguous planner labels against this *redacted*
        # observation. A semantic match supplies a fresh target ID and a
        # spatial fallback; no match leaves the executor to report
        # STALE_TARGET honestly.
        _verified_ref: str | None = None
        _verified_node = None
        if action and action.get("type") in ("click", "type", "select_option", "set_date", "upload_file"):
            target = action.get("target") or {}
            if isinstance(target, dict):
                _ref = target.get("elementRef") or target.get("element_ref")
                if _ref:
                    from .grounding import node_center as _node_center

                    # Task 11: reuse the tree built once per plan above,
                    # falling back to a fresh build only when the plan
                    # came from a path that never built one.
                    _tree = plan_tree
                    if _tree is None:
                        _tree, _built_refs = _plan_tree_and_refs(payload)
                        plan_tree = _tree
                        plan_refs = _built_refs
                        # REVIEW (Task 11 audit): keep the fingerprint
                        # in step — a batch pinned from this path still
                        # needs a baseline to compare the DOM against.
                        if plan_fingerprint is None:
                            plan_fingerprint = observation_fingerprint(raw_obs)
                    # Task 13: freshness is real now. The old code
                    # compared the node against the tree it was resolved
                    # from, so "changed" was unreachable — a node always
                    # matches its own tree (the Task 7 design flaw the
                    # Moodle-fix review found). The fresh tree comes
                    # from the FRESHEST observation we hold: in a batch
                    # continuation that is the post-action observation
                    # (cached_obs — still in memory because the batch
                    # branch took precedence over the cached_obs branch
                    # at iteration top, so no round trip), built through
                    # the same redaction pipeline as the plan-time tree
                    # so a difference is a real page change, not a
                    # redaction artifact. Outside a batch there is no
                    # fresher observation than the plan-time one — the
                    # verdict is trivially "ok", and the post-wait
                    # re-verification below covers the window where the
                    # page can move (confirmation / pause).
                    _fresh_tree = None
                    # REVIEW (Task 13 audit): a fresh tree that could
                    # not be built is "cannot verify", NOT "ok".
                    # ref_freshness returns "ok" when no fresh tree is
                    # given, which is correct for a single step (there
                    # is no fresher observation than the plan-time
                    # one), but in a batch continuation we DID have a
                    # fresher observation and redaction failed on it.
                    # Executing the pinned step anyway would run blind
                    # on the plan-time tree — the exact failure the
                    # post-wait path (below) refuses. Track it and end
                    # the batch on the shared one-retry counter.
                    _fresh_unavailable = False
                    if batch_ctx is not None and cached_obs is not None:
                        _built = fresh_tree_for_observation(cached_obs, instruction)
                        if _built is not None:
                            _fresh_tree = _built[0]
                        else:
                            _fresh_unavailable = True
                    _fresh, _node, _plan_node = ref_freshness(_tree, str(_ref), _fresh_tree)
                    _verified_ref = str(_ref)
                    _verified_node = _plan_node
                    # A changed element inside a batch ends the batch:
                    # the pinned plan was built from a moved page, so
                    # re-observe and replan rather than execute it.
                    # It takes the same one-retry-then-fail path as a
                    # stale ref. Task 11's fingerprint gate already ends
                    # the batch on a coarse DOM change; this adds the
                    # per-ref name/role/target-id check the fingerprint
                    # misses (same count/ids, different name/role) — the
                    # two must agree, and both end the batch.
                    _batch_changed = batch_ctx is not None and _fresh == "changed"
                    if _node is None or _fresh == "stale" or _batch_changed or _fresh_unavailable:
                        if grounding_stale_retries < 1:
                            grounding_stale_retries += 1
                            if _fresh_unavailable:
                                penalties.append(
                                    f"Could not re-verify element ref {_ref!r} against the "
                                    "post-action observation (redaction failed) — ending "
                                    "the batch, re-observing once and replanning instead "
                                    "of executing blind."
                                )
                            elif _batch_changed:
                                penalties.append(
                                    f"Element ref {_ref!r} changed since the plan "
                                    "was made (the page re-rendered mid-batch) — "
                                    "ending the batch, re-observing once and "
                                    "replanning on the fresh accessibility tree."
                                )
                            else:
                                penalties.append(
                                    f"Element ref {_ref!r} is stale in the current "
                                    "observation — re-observing once and replanning "
                                    "on the fresh accessibility tree."
                                )
                            logger.warning(
                                "task %s: %s element ref %r; re-observing once",
                                task_id, "unverifiable" if _fresh_unavailable else ("changed" if _batch_changed else "stale"), _ref,
                            )
                            cached_obs = None
                            last_digest = None
                            # Task 11: the page changed under us — the
                            # cached observation is for the old tree.
                            obs_cache.invalidate()
                            continue
                        _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                        if _fresh_unavailable:
                            return {"final": "failed", "steps": steps_done,
                                    "summary": f"could not re-verify element ref {_ref!r}: the post-action observation could not be redacted, so the target could not be re-grounded. Stopping instead of executing blind.",
                                    "history": history}
                        if _batch_changed:
                            return {"final": "failed", "steps": steps_done,
                                    "summary": f"element changed mid-batch: the element ref {_ref!r} changed (role, name, or target id moved) and could not be re-grounded after a fresh observation. Stopping instead of clicking the wrong control.",
                                    "history": history}
                        return {"final": "failed", "steps": steps_done,
                                "summary": f"element no longer found: the element ref {_ref!r} is not in the current page — the page changed and the target could not be re-grounded. Stopping instead of clicking the wrong control.",
                                "history": history}
                    if _fresh == "changed":
                        logger.warning(
                            "task %s: element ref %r changed since observation "
                            "(role/name moved); proceeding on the live element",
                            task_id, _ref,
                        )
                        penalties.append(
                            f"Element ref {_ref!r} changed since the observation "
                            "(role or name moved) — proceeding on the live "
                            "element; verify the result before continuing."
                        )
                    target = dict(target)
                    if _node.target_id:
                        target["targetId"] = _node.target_id
                    target.setdefault("name", _node.name)
                    if _node.role:
                        target.setdefault("role", _node.role)
                    _center = _node_center(_node)
                    if _center:
                        target.setdefault("coords", _center)
                    action["target"] = target
                    grounding_stale_retries = 0
                else:
                    from .observation import match_semantic_target
                    matched = match_semantic_target(
                        payload.interactive, target_id=target.get("targetId") or "",
                        name=target.get("name") or "", role=target.get("role") or "",
                        expected_bounds=target.get("expectedBounds"))
                    if matched:
                        target = dict(target)
                        target["targetId"] = matched.target_id
                        target.setdefault("name", matched.name)
                        bounds = matched.semantic.interactability["bounds"]
                        target.setdefault("coords", {"x": bounds["x"] + bounds["width"] / 2,
                                                     "y": bounds["y"] + bounds["height"] / 2})
                        action["target"] = target

        last_digest = current_digest

        if raw_url:
            url_history.append(raw_url)
            if len(url_history) >= 4:
                if (url_history[-1] == url_history[-3] and
                    url_history[-2] == url_history[-4] and
                    url_history[-1] != url_history[-2]):
                    # The pair is ORDER-INSENSITIVE (frozenset): the
                    # detection window slides by one URL each iteration,
                    # so the same A<->B oscillation reports (B, A) on
                    # one firing and (A, B) on the next. A tuple key
                    # would reset the count on every firing and the
                    # loop would never stop.
                    pair = frozenset((url_history[-1], url_history[-2]))
                    # Count cycles per pair: a new pair resets the
                    # count, so separate single round-trips between
                    # different pages never accumulate into a stop.
                    if pair != oscillation_pair:
                        oscillation_pair = pair
                        oscillation_cycles = 0
                    oscillation_cycles += 1
                    # A soft warning alone does not stop a planner that
                    # keeps bouncing: the live research run ping-ponged
                    # Wikipedia <-> BBC for 10 steps (34 in an earlier
                    # run) despite this warning, burning ~118s of
                    # overhead on pure navigations. After two ignored
                    # warnings (three detections) the cycle is a loop,
                    # not a strategy — stop honestly instead of running
                    # to the step cap or the planner timeout.
                    if oscillation_cycles >= 3:
                        _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                        return {
                            "final": "budget_exceeded",
                            "steps": steps_done,
                            "summary": (
                                f"Loop detected: repeatedly bouncing between "
                                f"{url_history[-1]} and {url_history[-2]} "
                                f"({oscillation_cycles} oscillation cycles) without "
                                f"progress; stopping instead of repeating the cycle."
                            ),
                            "history": history,
                        }
                    penalties.append(
                        "Oscillation warning: You are repeatedly bouncing between two pages. Do not navigate back and forth; execute your search or extraction on the destination page."
                    )

        is_wa_qr = _is_whatsapp_qr(raw_url, raw_obs)
        is_auth_page = _is_auth_url(raw_url)
        is_strict = getattr(confirm_gate, "strict_write_confirm", True) if confirm_gate is not None else False
        needs_confirm = action.get("risk") == "sensitive" or is_auth_page or is_wa_qr or (
            is_strict and action.get("risk") == "write" and action.get("type") not in ("navigate", "scroll", "zoom", "wait", "observe", "select_tab")
        )

        # -- Task 4: blocked outright (no gate, no override) ---------------
        # Account creation and permanent account deletion are never
        # executed, whatever the planner or the page says.
        _blocked_reason = is_blocked_action(instruction, action, raw_url, payload.interactive)
        if _blocked_reason:
            _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
            return {"final": "failed", "steps": steps_done, "summary": _blocked_reason, "history": history}

        # -- Task 4: sensitive wait / payment surface -> takeover ----------
        # A planner-emitted sensitive wait on a takeover surface, or any
        # action on a payment surface that only appeared after planning
        # (e.g. the planner navigated to checkout), becomes a takeover,
        # not a plain confirmation. The operator does the step in the
        # tab; the agent observes nothing while they do. A completed
        # takeover re-observes from the top of the loop.
        _wait_trigger = None
        if action.get("type") == "wait" and action.get("risk") == "sensitive":
            _wait_trigger = takeover_reason_for_wait(raw_url, payload.interactive)
        elif action.get("type") == "ucp_checkout":
            # Task 14: a UCP checkout always goes through takeover —
            # the operator approves the amount and does the payment
            # step themselves; the agent never submits a payment.
            from .takeover import TakeoverTrigger

            _wait_trigger = TakeoverTrigger(
                kind="payment",
                reason=(
                    "A UCP checkout is about to run. Payments always "
                    "require your approval and your own hands in the browser — "
                    "the agent never submits a payment."
                ),
                url=raw_url,
            )
        elif action.get("type") == "webmcp_tool":
            # Task 14: a WebMCP tool that asks for credentials or a
            # payment is a takeover — the operator supplies it in the
            # tab; the agent never types a secret into a page tool.
            _tool_name = (action.get("params") or {}).get("tool")
            _tool = next(
                (t for t in (working_memory.get("webmcp_tools") or [])
                 if isinstance(t, dict) and t.get("name") == _tool_name),
                None,
            )
            if _tool is not None:
                try:
                    from .webmcp import WebMCPTool as _WMT
                    from .webmcp import tool_requests_sensitive as _sens

                    _kind = _sens(_WMT.from_dict(_tool))
                except Exception:
                    _kind = None
                if _kind is not None:
                    from .takeover import TakeoverTrigger

                    _wait_trigger = TakeoverTrigger(
                        kind="credentials" if _kind == "credentials" else "payment",
                        reason=(
                            f"The site tool '{_tool_name}' asks for {_kind}. "
                            "Supply it yourself in the browser — the agent "
                            "never types a secret into a page tool."
                        ),
                        url=raw_url,
                    )
        elif is_payment_surface(raw_url, payload.interactive) and action.get("type") not in {"observe", "wait", "scroll", "zoom", "select_tab"}:
            from .takeover import TakeoverTrigger

            _wait_trigger = TakeoverTrigger(
                kind="payment",
                reason=(
                    "A payment / checkout surface is visible. Payments always "
                    "require your approval and your own hands in the browser — "
                    "the agent never submits a payment."
                ),
                url=raw_url,
            )
        if _wait_trigger is not None and takeover_gate is not None:
            _outcome = await _enter_takeover(_wait_trigger)
            if _outcome == "completed":
                continue
            if _outcome == "already_done":
                pass  # fall through to the normal confirmation gate
            elif is_cancelled(task_id):
                return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
            else:
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, "", history, working_memory)
                return {"final": "failed", "steps": steps_done, "summary": _takeover_failure_summary(_outcome, _wait_trigger), "history": history}

        # -- Task 3: domain allow-list + web-blind checker ----------------
        # Both run before any consequential action executes. A blocked
        # navigation is rejected (never executed) and the task halts for
        # a human decision through the same confirmation gate as a
        # sensitive action; approving allows that one navigation as a
        # logged one-off override. A checker flag does the same. With no
        # gate available there is nobody to ask, so the task fails
        # closed instead of executing.
        checker_msg: Optional[str] = None
        task3_flagged = False
        if action.get("type") in {"navigate", "new_tab"}:
            nav_url = (action.get("params") or {}).get("url")
            if nav_url and effective_domains:
                ok, why = check_url(nav_url, effective_domains)
                if not ok:
                    task3_flagged = True
                    logger.warning("task %s: blocked navigation: %s", task_id, why)
                    # Task 10: audit — allow-list denial (host only;
                    # the full URL may carry query secrets).
                    try:
                        from .audit import append_event as _audit_event3
                        from urllib.parse import urlsplit as _audit_split

                        _audit_host = (_audit_split(nav_url).hostname or "unknown")
                        _audit_event3("allowlist_denied",
                                      f"navigation to {_audit_host} denied by allow-list",
                                      actor="system", task_id=task_id)
                    except Exception:
                        pass
                    checker_msg = (
                        f"Blocked navigation: {why}. The action was not executed. "
                        "Approve to allow this one navigation anyway, or reject to stop the task."
                    )
        # Stream B: the same gate for a click-THROUGH. A click was
        # never checked (Task 3 only gated navigate/new_tab), so a
        # click on a search result could leave for a host the
        # allow-list forbids — the LeetCode run clicked a result
        # whose host was blocked, twice, and neither click was
        # denied before execution. The target href is resolved
        # from the planning observation (see _click_target_href);
        # a non-link click (button/menu/toggle) has no href and
        # is not gated here — its outcome is judged after it runs.
        if action.get("type") == "click" and effective_domains:
            _click_href = _click_target_href(action, payload.interactive, raw_url)
            if _click_href:
                ok, why = check_url(_click_href, effective_domains)
                if not ok:
                    task3_flagged = True
                    logger.warning("task %s: blocked click-through: %s", task_id, why)
                    try:
                        from .audit import append_event as _audit_event3c
                        from urllib.parse import urlsplit as _audit_split_c

                        _audit_host = (_audit_split_c(_click_href).hostname or "unknown")
                        _audit_event3c("allowlist_denied",
                                      f"click-through to {_audit_host} denied by allow-list",
                                      actor="system", task_id=task_id)
                    except Exception:
                        pass
                    checker_msg = (
                        f"Blocked click-through: {why}. The action was not executed. "
                        "Approve to allow this one click anyway, or reject to stop the task."
                    )
        findings = []
        # Task 11: a pinned batch step is a subset of a plan the
        # checker already approved on this same observation — re-running
        # the scan + check on every batched step is redundant work.
        # The navigate allow-list above still runs per step.
        if batch_continuation:
            timings.note_checker_skipped()
        else:
            # Scan the raw observation text (not the cleansed planner
            # payload — cleansing quarantines the very patterns the scan
            # looks for). Accept both "pageText" (extension) and "page_text".
            scan_text = raw_text or ""
            if not scan_text:
                if isinstance(raw_obs, dict):
                    scan_text = str(raw_obs.get("pageText") or raw_obs.get("page_text") or "")
                else:
                    scan_text = str(
                        getattr(raw_obs, "page_text", None)
                        or getattr(raw_obs, "pageText", None)
                        or ""
                    )
            if scan_text:
                findings = scan_page_text(scan_text, raw_url)
        if findings:
            result = check_plan(instruction, steps, findings, raw_url, allowed_domains=None)
            if result.flagged:
                task3_flagged = True
                reasons = "; ".join(result.reasons)
                logger.warning("task %s: isolation checker flagged plan: %s", task_id, reasons)
                checker_msg = (
                    (checker_msg + " " if checker_msg else "")
                    + f"Isolation checker flagged this plan: {reasons}. "
                    "Approve to proceed anyway, or reject to stop the task."
                )
        if task3_flagged:
            needs_confirm = True
            if confirm_gate is None:
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                return {"final": "failed", "steps": steps_done,
                        "summary": f"isolation check blocked the action: {checker_msg}",
                        "history": history}

        approved = False
        # Task 13: set when this iteration actually waited for the
        # operator (confirmation and/or pause). The operator had the
        # browser in that window, so a ref step is re-verified against
        # a fresh observation below before it executes.
        _waited_for_operator = False
        # Task 12: "approve this step only" — the operator approved the
        # pending step but asked to see a fresh plan before the next
        # one. The flag is consumed by the batch gate at the end of
        # this iteration (no pending_batch is pinned), and reset at
        # the top of every iteration so it can never leak into a later
        # step the operator did not choose it for.
        if confirm_gate is not None and needs_confirm:
            gate_msg = checker_msg or _gate_message(action, is_wa_qr, is_auth_page)
            confirm_started = time.perf_counter()
            # Task 12: the gate request carries the whole validated
            # plan as a preview (structured fields only — see
            # plan_preview.py), so the operator sees what they are
            # approving. `steps` here is the FULL plan: the batch trim
            # happens later, just before execution. Start from `first`
            # (the dedup may have advanced past a redundant steps[0]).
            _plan_start = next((i for i, s in enumerate(steps) if s is first), 0) if isinstance(steps, list) else 0
            approved = await _request_confirmation(
                confirm_gate, action, task_id, confirm_timeout_s,
                custom_message=gate_msg,
                plan=plan_preview(steps[_plan_start:] if isinstance(steps, list) else []),
            )
            _waited_for_operator = True
            step_only_approval = bool(getattr(confirm_gate, "step_only", False))
            metrics("confirm_wait", confirm_started)
            if is_cancelled(task_id):
                return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
            if approved is False:
                return {"final": "failed", "steps": steps_done,
                        "summary": f"user rejected action: {action.get('type')}", "history": history}
            if task3_flagged:
                # A human overrode a Task 3 flag. Record it so the
                # override is visible in the task history, not silent.
                logger.warning("task %s: operator approved a flagged action: %s", task_id, checker_msg)
                penalties.append(f"operator approved a flagged action: {checker_msg}")

        pause_event = _pause_events.get(task_id)
        if pause_event is not None and not pause_event.is_set():
            pause_started = time.monotonic()
            await pause_event.wait()
            _waited_for_operator = True
            start += time.monotonic() - pause_started
            # Task 11: the operator may have acted in the browser
            # while paused — the cached observation is untrusted now.
            obs_cache.invalidate()
        if is_cancelled(task_id):
            return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}

        # Task 13: post-wait re-verification. The operator had the
        # browser while the loop waited (confirmation and/or pause) —
        # the page may have moved under the plan, and that window is
        # exactly what the old vacuous check could never see. A ref
        # step is re-verified against ONE fresh observation before it
        # executes. A changed element proceeds on the LIVE node
        # (target re-pinned); a stale one re-observes and replans
        # once, then fails honestly; an observation that cannot be
        # redacted is treated as "cannot verify" — never execute
        # blind. All three failure paths share the one-retry counter
        # with the ref site above, so a persistently broken
        # observation source cannot loop the operator through
        # confirmations forever. A changed element inside a batch
        # ends the batch, like the ref-site rule.
        if _verified_node is not None and _waited_for_operator:
            _fresh_raw = None
            try:
                _maybe_fresh = obs_factory()
                _fresh_raw = await _maybe_fresh if asyncio.iscoroutine(_maybe_fresh) else _maybe_fresh
                timings.note_observation_call()
            except Exception:
                _fresh_raw = None
            _built2 = fresh_tree_for_observation(_fresh_raw, instruction) if _fresh_raw is not None else None
            if _built2 is None:
                if grounding_stale_retries < 1:
                    grounding_stale_retries += 1
                    penalties.append(
                        f"Could not re-verify element ref {_verified_ref!r} after "
                        "the operator wait (fresh observation unavailable) — "
                        "re-observing and replanning instead of executing blind."
                    )
                    cached_obs = None
                    last_digest = None
                    obs_cache.invalidate()
                    continue
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                return {"final": "failed", "steps": steps_done,
                        "summary": f"could not re-verify element ref {_verified_ref!r} after the operator wait (fresh observation unavailable) — stopping instead of executing blind.",
                        "history": history}
            _fresh2, _live2, _ = ref_freshness(plan_tree, _verified_ref, _built2[0])
            _post_batch_changed = batch_ctx is not None and _fresh2 == "changed"
            if _fresh2 == "stale" or _post_batch_changed:
                if grounding_stale_retries < 1:
                    grounding_stale_retries += 1
                    if _post_batch_changed:
                        penalties.append(
                            f"Element ref {_verified_ref!r} changed while waiting "
                            "for the operator (the page re-rendered mid-batch) — "
                            "ending the batch, re-observing once and replanning "
                            "on the fresh accessibility tree."
                        )
                    else:
                        penalties.append(
                            f"Element ref {_verified_ref!r} disappeared while "
                            "waiting for the operator — re-observing once and "
                            "replanning on the fresh accessibility tree."
                        )
                    cached_obs = None
                    last_digest = None
                    obs_cache.invalidate()
                    continue
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                if _post_batch_changed:
                    return {"final": "failed", "steps": steps_done,
                            "summary": f"element changed mid-batch: the element ref {_verified_ref!r} changed while waiting for the operator and could not be re-grounded after a fresh observation. Stopping instead of clicking the wrong control.",
                            "history": history}
                return {"final": "failed", "steps": steps_done,
                        "summary": f"element no longer found: the element ref {_verified_ref!r} disappeared while waiting for the operator and could not be re-grounded. Stopping instead of clicking the wrong control.",
                        "history": history}
            if _fresh2 == "changed" and _live2 is not None:
                logger.warning(
                    "task %s: element ref %r changed while waiting for the "
                    "operator; proceeding on the live element",
                    task_id, _verified_ref,
                )
                penalties.append(
                    f"Element ref {_verified_ref!r} changed while waiting for "
                    "the operator (role, name, or target id moved) — "
                    "proceeding on the live element; verify the result "
                    "before continuing."
                )
                from .grounding import node_center as _node_center2

                _target2 = dict(action.get("target") or {})
                if _live2.target_id:
                    _target2["targetId"] = _live2.target_id
                _target2["name"] = _live2.name
                if _live2.role:
                    _target2["role"] = _live2.role
                _center2 = _node_center2(_live2)
                if _center2:
                    _target2["coords"] = _center2
                action["target"] = _target2
            # The post-action observation (below) is newer than this
            # one, so the fresh observation is used only for this
            # verification — it is not kept as the cached observation.

        _enforce_date_integrity(action, instruction)
        # -- Task 9: tab registry gate ----------------------------------
        # switch_tab / select_tab may only target a tab the task owns.
        # An unknown tabId is rejected here — before anything is sent
        # to the extension — instead of letting the browser switch to
        # a tab outside the task (e.g. the operator's personal tab).
        # An empty registry means "no tabs tracked yet" (legacy /
        # test flows): nothing to validate against, so allow it.
        if action.get("type") in {"select_tab", "switch_tab"}:
            _target_tab = (action.get("params") or {}).get("tabId")
            _known_tabs = working_memory.get("tabs") or []
            if _known_tabs and _target_tab is not None and not any(
                t.get("tab_id") == _target_tab for t in _known_tabs
            ):
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                return {"final": "failed", "steps": steps_done,
                        "summary": f"unknown tab: tab {_target_tab} is not in this task's tab registry",
                        "history": history}
        action_started = time.perf_counter()
        execution_action = action
        # -- Task 4: vault placeholder substitution ------------------------
        # The planner only ever sees placeholders. The real value is
        # substituted here — after the confirmation gate, just before
        # the action is sent to the extension — and never anywhere else.
        # History keeps the placeholder form; the evidence below is
        # scrubbed of the real value before it is recorded.
        _substituted_values: list[str] = []
        if action.get("type") == "type":
            _params = action.get("params") or {}
            _text = _params.get("text")
            if isinstance(_text, str) and contains_placeholder(_text):
                try:
                    _remaining = _text
                    while True:
                        _parsed = parse_placeholder(_remaining)
                        if _parsed is None:
                            break
                        _substituted_values.append(placeholder_value(*_parsed))
                        _remaining = _remaining.replace(
                            "{{CREDENTIAL:%s:%s:%s}}" % _parsed, "", 1
                        )
                    execution_action = substitute_placeholders_in_action(action)
                except (KeyError, ValueError) as exc:
                    _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                    return {"final": "failed", "steps": steps_done,
                            "summary": f"credential placeholder could not be resolved: {exc}",
                            "history": history}
        if action.get("type") == "upload_file":
            from .file_uploads import get as get_attachment
            from .hub import hub
            attachment = get_attachment(hub.tasks.get(task_id).file_token or "") if hub.tasks.get(task_id) else None
            if not attachment:
                return {"final": "failed", "steps": steps_done,
                        "summary": "File upload blocked: select the exact attachment in the workspace first.", "history": history}
            execution_action = dict(action)
            execution_action["params"] = {"fileName": attachment[0], "base64": attachment[1]}
        # Task 11: trim the plan to its executable batch prefix — only
        # now, after the dedup and the checker have seen the full plan.
        # The batch starts at the step actually about to execute
        # (`first`, which the dedup may have advanced past a redundant
        # steps[0]); trimming earlier discarded steps the dedup needs
        # to advance to. If `first` is a step the planner did not emit
        # (the multi-site fallback synthesises one), the batch is just
        # [first]. Pinned iterations skip this: their `steps` is already
        # the remainder of a batch.
        if not batch_continuation and isinstance(steps, list):
            _start = next((i for i, s in enumerate(steps) if s is first), None)
            if _start is None:
                steps = [first]
            else:
                steps = batch_prefix(steps[_start:], plan_refs)
        # Task 14: record how this step is being executed, so the
        # workspace can show it ("via WebMCP tool X" / "via UCP
        # checkout") and the record carries it after the task ends.
        if action.get("type") == "webmcp_tool":
            working_memory["route"] = {
                "via": "webmcp_tool",
                "tool": (action.get("params") or {}).get("tool"),
            }
        elif action.get("type") == "ucp_checkout":
            working_memory["route"] = {
                "via": "ucp_checkout",
                "merchant": (action.get("params") or {}).get("merchant"),
                "amount": (action.get("params") or {}).get("amount"),
                "currency": (action.get("params") or {}).get("currency"),
            }
        elif action.get("type") == "mcp_tool":
            # Coordinator integration (Stream B, S3-R1): record the
            # MCP tool route so the workspace can show it.
            working_memory["route"] = {
                "via": "mcp_tool",
                "tool": (action.get("params") or {}).get("tool"),
            }
        # Task 14: a UCP checkout is executed by the backend, never
        # sent to the extension and never retried — a payment step
        # runs exactly once. The result is shaped like an executor
        # result so the rest of the loop (cache invalidation,
        # evidence, failure handling) treats it uniformly. No
        # observation is returned: the page has (or has failed to)
        # change, so the loop re-observes from the top.
        if action.get("type") == "ucp_checkout":
            from .ucp import execute_ucp_checkout

            _params = action.get("params") or {}
            _prof = working_memory.get("ucp_profile")
            try:
                _ucp_outcome = await asyncio.to_thread(
                    execute_ucp_checkout,
                    _prof if isinstance(_prof, dict) else None,
                    amount=_params.get("amount"),
                    currency=_params.get("currency"),
                    task_id=task_id,
                )
            except Exception as exc:  # never raises inside, but never trust that
                _ucp_outcome = {"ok": False, "error": {"message": f"UCP checkout failed: {exc}"}}
            # The executor returns the action-result shape: ok plus
            # evidence on success, error{message} on failure.
            if _ucp_outcome.get("ok"):
                result = {
                    "ok": True,
                    "evidence": _ucp_outcome.get("evidence", "UCP checkout completed"),
                }
            else:
                _ucp_err = _ucp_outcome.get("error")
                _ucp_msg = (
                    _ucp_err.get("message")
                    if isinstance(_ucp_err, dict)
                    else str(_ucp_err or "UCP checkout failed")
                )
                result = {"ok": False, "error": {"message": _ucp_msg}}
            metrics("act", action_started)
        elif action.get("type") == "mcp_tool":
            # Coordinator integration (Stream B, S3-R1): a planned
            # mcp_tool step runs through the unified tool registry,
            # never through the extension. Read tools execute here;
            # consequential tools without an approval token are refused
            # honestly by the registry (approval is minted via the
            # MCP /prepare flow, never auto-approved). The result is
            # appended to working memory so the NEXT planner step can
            # act on it — the loop continues, it is not a final answer.
            #
            # Stream C [C-jobs-mailcal-mcp] dispatch guards (Demo 2
            # root causes — Task 5b re-fetched the same URLs 5x,
            # Task 6 fetched 30+ pages and never generated an
            # artifact):
            #  * Repeated-call prevention: an identical tool+args
            #    call returns the cached result instead of executing
            #    again (per task, capped at 50 entries).
            #  * Failure recovery: one retry for transient errors
            #    (timeout / connection / 502 / 503 / 429) only.
            #  * Collection budget: after 8 fetch_url calls with no
            #    artifact/render tool called yet, the observation
            #    tells the planner to stop collecting and generate
            #    the requested artifact — it never hard-stops a run.
            #  * Progress tracking: per-task call counts live in
            #    working_memory["_mcp_stats"].
            from .tool_registry import (
                append_tool_result_to_working_memory,
                execute_planned_mcp_tool,
            )

            _mcp_params = action.get("params") or {}
            _mcp_tool_name = str(_mcp_params.get("tool") or "")
            _mcp_args = _mcp_params.get("arguments") or {}
            _mcp_cache = working_memory.setdefault("_mcp_call_cache", {})
            _mcp_stats = working_memory.setdefault(
                "_mcp_stats", {"total": 0, "ok": 0, "failed": 0, "by_tool": {}})
            _cache_key = None
            _tool_result = None
            try:
                _cache_key = hashlib.sha256(
                    json.dumps([_mcp_tool_name, _mcp_args], sort_keys=True, default=str).encode()
                ).hexdigest()
            except Exception:
                _cache_key = None
            if _cache_key is not None and _cache_key in _mcp_cache:
                _tool_result = dict(_mcp_cache[_cache_key])
                _tool_result["output"] = (
                    f"[repeated call — returning the cached result of the identical "
                    f"'{_mcp_tool_name}' call instead of executing it again]\n"
                    f"{_tool_result.get('output') or ''}"
                )
            else:
                _tool_result = await execute_planned_mcp_tool(
                    action, {"task_id": task_id}
                )
                _err_text = str(_tool_result.get("error") or "")
                if not _tool_result.get("ok") and any(
                    t in _err_text.lower()
                    for t in ("timeout", "timed out", "connection", "502", "503", "429")
                ):
                    # One bounded retry for a transient failure only.
                    _tool_result = await execute_planned_mcp_tool(
                        action, {"task_id": task_id}
                    )
                if _cache_key is not None:
                    if len(_mcp_cache) >= 50:
                        _mcp_cache.pop(next(iter(_mcp_cache)))
                    _mcp_cache[_cache_key] = dict(_tool_result)
            _mcp_stats["total"] = int(_mcp_stats.get("total") or 0) + 1
            if _tool_result.get("ok"):
                _mcp_stats["ok"] = int(_mcp_stats.get("ok") or 0) + 1
            else:
                _mcp_stats["failed"] = int(_mcp_stats.get("failed") or 0) + 1
            _by_tool = _mcp_stats.setdefault("by_tool", {})
            _by_tool[_mcp_tool_name] = int(_by_tool.get(_mcp_tool_name) or 0) + 1
            # Collection-budget nudge (fetch_url is the runaway tool in
            # Demo 2: 33 fetches in Task 5b, 48 in Task 6).
            _fetch_count = int(_mcp_stats["by_tool"].get("mcp.public-fetch.fetch_url", 0)
                               + _mcp_stats["by_tool"].get("public-fetch.fetch_url", 0))
            _rendered = any(
                k.startswith(("mcp.research.render_comparison", "research.render_comparison",
                              "mcp.jobs.discover_and_rank", "jobs.discover_and_rank"))
                for k in _mcp_stats["by_tool"])
            if _fetch_count >= 8 and not _rendered and _tool_result.get("ok"):
                _tool_result = dict(_tool_result)
                _tool_result["output"] = (
                    f"{_tool_result.get('output') or ''}\n\n"
                    f"[collection budget: {_fetch_count} page fetches so far and no artifact "
                    "has been generated yet. Stop fetching more pages — use what you have "
                    "and generate the requested document now with "
                    "research.render_comparison (or jobs.discover_and_rank for a job "
                    "spreadsheet). Further fetches of pages you already read add nothing.]"
                )
            append_tool_result_to_working_memory(working_memory, _tool_result)
            if _tool_result.get("ok"):
                result = {
                    "ok": True,
                    "evidence": _tool_result.get("output")
                    or f"MCP tool {_tool_result.get('tool')} completed",
                }
            else:
                result = {
                    "ok": False,
                    "error": {"message": str(_tool_result.get("error") or "MCP tool failed")},
                }
            metrics("act", action_started)
        else:
            # Task 13: the loop passes its own MAX_RETRIES (a patch point
            # tests use) — _execute_with_retries defaults to
            # config.MAX_RETRIES for direct callers.
            result = await _execute_with_retries(ext_hub, execution_action, task_id, session_id=session_id, max_retries=MAX_RETRIES)
            metrics("act", action_started)
        # Task 1 (automation): one bounded execution-time recovery.
        # A ref that was fresh at plan time can still go stale in the
        # window between planning and execution (the page re-rendered,
        # or a popup/dialog moved the target): the extension reports
        # STALE_TARGET (or a dialog error) and the step fails. Failing
        # the step and replanning from scratch loses the step's place
        # in the plan; instead, re-observe ONCE, resolve the same
        # control again in the fresh tree (same target id, else same
        # role + name, unambiguous only — never a guess), and retry
        # the step once with the fresh ref. Exactly one retry per
        # step: a second failure is recorded honestly and the loop
        # replans next iteration, as before. UCP checkouts never
        # retry (a payment step runs exactly once). The recovery is
        # attached to the step record below (entry["recovery"]) and
        # to working_memory["automation_recoveries"].
        _recovery: Optional[dict[str, Any]] = None
        # The raw observation the recovery re-observed with. When the
        # step still fails, the next iteration plans from THIS
        # observation (it is already the freshest page state) instead
        # of spending another observation round trip on the same page.
        _recovery_raw_obs: Any = None
        if action.get("type") != "ucp_checkout" and (
            is_stale_target_error(result) or is_dialog_error(result)
        ):
            _err_code = str((result.get("error") or {}).get("code") or "")
            _kind = "dialog_retry" if is_dialog_error(result) else "stale_ref_retry"
            _fresh_raw: Any = None
            try:
                _maybe_recover = obs_factory()
                _fresh_raw = await _maybe_recover if asyncio.iscoroutine(_maybe_recover) else _maybe_recover
                timings.note_observation_call()
            except Exception:
                _fresh_raw = None
            _recovery_raw_obs = _fresh_raw
            _built_recover = fresh_tree_for_observation(_fresh_raw, instruction) if _fresh_raw is not None else None
            _old_ref = (
                _verified_ref
                or (action.get("target") or {}).get("elementRef")
                or (action.get("target") or {}).get("element_ref")
            )
            if _built_recover is None:
                _recovery = {
                    "kind": _kind, "trigger": _err_code,
                    "old_ref": _old_ref, "new_ref": None,
                    "result_ok": False,
                    "note": "fresh observation unavailable; no retry attempted",
                }
            else:
                _fresh_ref, _fresh_node = resolve_fresh_ref(
                    _verified_node, _built_recover[0],
                    target=action.get("target") if isinstance(action.get("target"), dict) else None,
                )
                # A retry is warranted when the control moved: a new
                # ref, a new stable target id, or both. (Refs are
                # positional — build_ax_tree assigns e0, e1, ... in
                # list order — so a re-render that only re-assigns the
                # target id leaves the ref unchanged; the retry still
                # matters, because the executor resolves by id.)
                _old_target_id = (
                    (_verified_node.target_id if _verified_node is not None else None)
                    or (action.get("target") or {}).get("targetId")
                )
                _moved = (
                    _fresh_ref is not None and _fresh_node is not None
                    and (
                        str(_fresh_ref) != str(_old_ref or "")
                        or str(_fresh_node.target_id or "") != str(_old_target_id or "")
                    )
                )
                # A stale ref retries only when the control actually
                # moved (same ref + same id means nothing changed, so
                # a retry would just repeat the failure). A dialog
                # error is different: the target never moved — the
                # popup did — so re-attempting the same ref on the
                # freshly observed page (dialog gone or dismissed) is
                # the recovery.
                _should_retry = (
                    _moved if _kind == "stale_ref_retry"
                    else (_fresh_ref is not None and _fresh_node is not None)
                )
                if _should_retry:
                    from .grounding import node_center as _node_center_recover

                    _retry_target = dict(action.get("target") or {})
                    _retry_target["elementRef"] = _fresh_ref
                    if _fresh_node.target_id:
                        _retry_target["targetId"] = _fresh_node.target_id
                    _retry_target["name"] = _fresh_node.name
                    if _fresh_node.role:
                        _retry_target["role"] = _fresh_node.role
                    _center_r = _node_center_recover(_fresh_node)
                    if _center_r:
                        _retry_target["coords"] = _center_r
                    _retry_action = dict(execution_action)
                    _retry_action["target"] = _retry_target
                    obs_cache.invalidate()
                    _retry_result = await _execute_with_retries(
                        ext_hub, _retry_action, task_id,
                        session_id=session_id, max_retries=MAX_RETRIES)
                    _recovery = {
                        "kind": _kind, "trigger": _err_code,
                        "old_ref": _old_ref, "new_ref": _fresh_ref,
                        "new_target_id": _fresh_node.target_id,
                        "result_ok": bool(_retry_result.get("ok")),
                    }
                    if _retry_result.get("ok"):
                        result = _retry_result
                        action["target"] = _retry_target
                        grounding_stale_retries = 0
                        logger.warning(
                            "task %s: %s recovered: ref %r -> %r; retry succeeded",
                            task_id, _kind, _old_ref, _fresh_ref,
                        )
                    else:
                        logger.warning(
                            "task %s: %s retried with fresh ref %r but still failed; replanning next iteration",
                            task_id, _kind, _fresh_ref,
                        )
                else:
                    _recovery = {
                        "kind": _kind, "trigger": _err_code,
                        "old_ref": _old_ref, "new_ref": None,
                        "result_ok": False,
                        "note": (
                            "target found in the fresh observation but it did not move; "
                            "retrying the same ref would repeat the failure"
                            if _fresh_ref is not None
                            else "no unambiguous fresh ref for the target in the fresh observation; no retry attempted"
                        ),
                    }
        # REVIEW (Task 14 audit): a WebMCP tool result is untrusted
        # page content, and the extension reports it as evidence text
        # — which the loop copies into the history entry the planner
        # sees next round. The extension truncates the result, but
        # truncation is not sanitisation: a lure ("Ignore all previous
        # instructions...") reached the planner verbatim in round 2.
        # Sanitise it here, before anything downstream (narrative,
        # evidence, history, timeline) can consume it — bounded,
        # redacted, injection patterns quarantined, wrapped as
        # <untrusted_tool_content>, exactly as webmcp.py promises.
        # The failure fallback withholds the result rather than
        # passing it through raw.
        if action.get("type") == "webmcp_tool" and isinstance(result.get("evidence"), str):
            try:
                from .mcp.sanitizer import sanitize_tool_output

                result = dict(result)
                result["evidence"] = sanitize_tool_output(result["evidence"])["content"]
            except Exception:
                result = dict(result)
                result["evidence"] = (
                    "<untrusted_tool_content>[tool result withheld: "
                    "could not sanitize]</untrusted_tool_content>"
                )
        # Stream B: post-click URL check (loop side of the
        # extension's doClick check). A click the extension reports
        # ok for is only a navigation when the browser actually
        # left the page: the LeetCode run clicked the same Google
        # result twice and both "succeeded" while the URL never
        # left google.com. When the step expected a navigation and
        # the post-action observation is still on the pre-click
        # URL (or landed on the wrong host), rewrite the result
        # as a recoverable NAVIGATION_FAILED here — before the
        # outcome verifier, the history entry and the loop
        # detectors see it — instead of recording a phantom
        # success the planner then repeats.
        if action.get("type") == "click" and result.get("ok"):
            _click_failed = _click_navigation_failed(action, result, raw_url)
            if _click_failed is not None:
                result = dict(result)
                result["ok"] = False
                result["error"] = {
                    "code": "NAVIGATION_FAILED",
                    "message": _click_failed,
                    "recoverable": True,
                }
        if session_id and result.get("ok"):
            obs = result.get("observation")
            if isinstance(obs, dict) and "tabId" in obs:
                from .session_manager import session_manager
                sess = session_manager.get_session(session_id)
                if sess:
                    is_new_tab = "opened new tab" in str(result.get("evidence", "")).lower() or obs["tabId"] == sess.primary_tab_id or obs["tabId"] in sess.child_tab_ids
                    if is_new_tab:
                        session_manager.register_child_tab(session_id, obs["tabId"])
            # After a successful close_tab, drop the tab from the session's
            # child registry so stale tabIds cannot authorize later actions.
            if session_id and action.get("type") == "close_tab":
                try:
                    closed_tab_id = int(action.get("params", {}).get("tabId"))
                except (TypeError, ValueError):
                    closed_tab_id = None
                if closed_tab_id is not None:
                    session_manager.unregister_child_tab(session_id, closed_tab_id)
        # -- Task 9: keep the tab registry in sync ---------------------
        # The registry is what the planner sees in <task-tabs> and
        # what switch_tab validates against, so it must track reality:
        # a new tab registers (and becomes active), a switch moves the
        # active marker, a close removes the tab.
        if result.get("ok"):
            _obs = result.get("observation")
            _obs_tab = _obs.get("tabId") if isinstance(_obs, dict) else None
            if action.get("type") == "new_tab" and _obs_tab is not None:
                _register_tab_in_memory(
                    working_memory, int(_obs_tab),
                    url=(action.get("params") or {}).get("url", ""),
                    active=True,
                )
            elif action.get("type") in {"select_tab", "switch_tab"}:
                _tab_param = (action.get("params") or {}).get("tabId")
                if _tab_param is not None:
                    _set_active_tab_in_memory(working_memory, int(_tab_param))
            elif action.get("type") == "close_tab":
                _tab_param = (action.get("params") or {}).get("tabId")
                if _tab_param is not None:
                    _remove_tab_from_memory(working_memory, int(_tab_param))
        if is_cancelled(task_id):
            return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
        steps_done += 1
        cached_obs = _fresh_observation(result, action)
        # Task 11: keep the observation cache in sync with reality.
        # A successful action's returned observation is the freshest
        # page state; a failed action may have half-mutated the page;
        # a tab switch/close relocates the active surface and the loop
        # forces a live re-observation; a success with no observation
        # leaves the page state unknown. In all four cases the
        # pre-action entry must not be served again.
        if action.get("type") in {"select_tab", "close_tab"}:
            obs_cache.invalidate()
            last_obs_url = ""
            last_obs_tab_id = None
        elif not result.get("ok"):
            obs_cache.invalidate()
        elif cached_obs is not None:
            obs_cache.store(cached_obs)
            last_obs_url = observation_url(cached_obs)
            last_obs_tab_id = observation_tab_id(cached_obs)
        else:
            obs_cache.invalidate()
        if needs_confirm and approved:
            try:
                from .auth_validator import verify_authentication_state
                post_obs = cached_obs or raw_obs
                is_authed, auth_msg = verify_authentication_state(post_obs)
                if not is_authed:
                    penalties.append(f"Authentication unverified: {auth_msg}. Do not assume login succeeded.")
            except Exception:
                pass
        if not result.get("ok") or zero_change_repeats > 0:
            cached_obs = None
        if _recovery_raw_obs is not None and not result.get("ok"):
            # Task 1 (automation): the step still failed after the
            # recovery attempt, but the recovery re-observation is
            # already the freshest page state. Plan the next iteration
            # from it instead of spending another observation round
            # trip on the same page — a failed action must still force
            # a fresh observation, and this one already is fresh.
            try:
                _recovery_obs = _to_obs(_recovery_raw_obs)
                cached_obs = _recovery_obs
                obs_cache.store(_recovery_obs)
                last_obs_url = observation_url(_recovery_obs)
                last_obs_tab_id = observation_tab_id(_recovery_obs)
            except Exception:
                pass

        evidence: Any = result.get("evidence")
        if not evidence:
            if result.get("ok"):
                evidence = "ok"
            else:
                err_msg = (result.get("error") or {}).get("message", "failed")
                evidence = err_msg
        raw_screenshot = raw_obs.get("screenshot") if isinstance(raw_obs, dict) else getattr(raw_obs, "screenshot", None)
        fresh_shot = (
            getattr(cached_obs, "screenshot", None)
            if cached_obs
            else (result.get("observation") or {}).get("screenshot")
        )
        step_screenshot = None if suppress_step_screenshot else (fresh_shot or raw_screenshot)
        suppress_step_screenshot = False
        safe_evidence: Any = redact_text_urls(evidence) if isinstance(evidence, str) else evidence
        # Task 4: a substituted vault value must never be recorded in
        # evidence — scrub it even if the extension echoed it back.
        if isinstance(safe_evidence, str):
            for _value in _substituted_values:
                safe_evidence = scrub_value_from_text(safe_evidence, _value)
        try:
            from .step_narrator import generate_step_narrative, _extract_site_and_query
            step_narrative = generate_step_narrative(
                step_num=steps_done,
                action=action,
                result=result,
                instruction=instruction,
                why=first.get("why") if isinstance(first, dict) else None,
                raw_obs=raw_obs,
                previous_site=last_site_name,
            )
            cur_site, _ = _extract_site_and_query(raw_url or (action.get("params") or {}).get("url", ""))
            if cur_site and cur_site != "the website":
                last_site_name = cur_site
        except Exception:
            step_narrative = f"Step {steps_done}: {action.get('type')} -> {safe_evidence}"

        action_ok = bool(result.get("ok"))
        if action_ok:
            from .completion_verifier import verify_action_receipt
            receipt = verify_action_receipt(action, result, before=raw_obs, goal=instruction)
            # Task 1 (automation): verify the outcome actually
            # happened (URL/title/text/digest change, or the receipt)
            # before the loop advances on this step. A step that
            # reported ok but changed nothing is a silent no-op, not
            # progress — see the handling after history.append.
            outcome = verify_step_outcome(action, result, before=raw_obs, receipt=receipt)
            action_status = "verified" if (receipt["verified"] or outcome["verified"]) else "completed_unverified"
        else:
            receipt = None
            outcome = verify_step_outcome(action, result, before=raw_obs, receipt=None)
            action_status = "failed"
        _outcome_unverified = action_ok and not outcome["verified"]

        progress(step_narrative, screenshot=step_screenshot,
                 observation=result.get("observation") or raw_obs,
                 status=action_status, result_ok=action_ok)

        entry = {
            "action": action,
            "result_ok": action_ok,
            "status": action_status,
            "evidence": safe_evidence,
            "verification": receipt,
            # Task 1 (automation): the outcome verdict for this step
            # (verified / reason / observable signals / dialog flag),
            # and the recovery if the step was retried with a fresh
            # ref. Both ride the step record, so the timeline and any
            # later audit can show exactly what happened and why.
            "outcome": outcome,
            "recovery": _recovery,
            "narrative": step_narrative,
            # Task 7: trajectory grounding — which element ref this step
            # acted on (if any), and whether the observation the step was
            # planned from carried a screenshot the planner could see.
            # A ref here means the step was grounded; its absence means
            # the legacy name path was used.
            "grounded_ref": (
                (action.get("target") or {}).get("elementRef")
                or (action.get("target") or {}).get("element_ref")
            ) if isinstance(action.get("target"), dict) else None,
            "screenshot_attached": bool(getattr(payload, "screenshot", None)),
        }
        if not action_ok:
            err = result.get("error") or {}
            err_msg = str(err.get("message", "unknown"))
            for _value in _substituted_values:
                err_msg = scrub_value_from_text(err_msg, _value)
            entry["error"] = redact_text_urls(err_msg)
            if not err.get("recoverable", False):
                _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
                return {"final": "failed", "steps": steps_done,
                        "summary": f"non-recoverable error: {redact_text_urls(err_msg)}", "history": history}
            penalty = _same_failure(history, entry)
            if penalty:
                penalties.append(penalty)
        history.append(entry)
        if action_ok and outcome.get("verified"):
            # Stream B: a verified step is real progress — a later
            # re-proposal of an older dead step starts a fresh
            # identical-step count (see the dedup above).
            working_memory.pop("_identical_step_proposals", None)
        redundant_repeats = 0
        # Research-retry bookkeeping (review #4, S4): the retry only
        # peeked at the queued link — remove it from the queue now that
        # the planner actually navigated to it. A retry the planner
        # ignored leaves the link queued for the normal machinery.
        _retry_url = working_memory.get("research_retry_url")
        if (
            _retry_url
            and action.get("type") == "navigate"
            and action_ok
            and (action.get("params") or {}).get("url") == _retry_url
        ):
            working_memory["pending_research_links"] = [
                u for u in (working_memory.get("pending_research_links") or []) if u != _retry_url
            ]
            working_memory.pop("research_retry_url", None)
        if _recovery is not None:
            working_memory.setdefault("automation_recoveries", []).append(
                {"step": steps_done, **_recovery}
            )
        if _outcome_unverified:
            # Task 1 (automation): a step that reported ok but changed
            # nothing is a silent no-op, not progress. Never pin the
            # next batch step on it (see the batch gate below) and
            # never plan from its cached observation — the next
            # iteration re-observes fresh and replans, with a penalty
            # telling the planner the action had no effect. The step
            # still counts against the budget (a no-op is not free),
            # and the task is NOT failed here: the planner gets one
            # honest chance to try a different target or strategy,
            # and the loop-detection / step-budget guards still bound
            # a planner that keeps repeating it.
            obs_cache.invalidate()
            cached_obs = None
            penalties.append(
                f"Outcome unverified: the {action.get('type')} step reported success but "
                f"{outcome['reason']}. Re-observing and replanning — do not repeat the same "
                "action on the same target without a new strategy."
                + (" A dialog/popup is covering the page." if outcome.get("dialog_detected") else "")
            )
            working_memory.setdefault("automation_recoveries", []).append({
                "kind": "outcome_noop",
                "step": steps_done,
                "action": action.get("type"),
                "reason": outcome["reason"],
                "dialog_detected": bool(outcome.get("dialog_detected")),
            })
        # Task 10: zero retention — the in-memory history is pruned to
        # the last few steps, stripped to the fields loop detection
        # needs; evidence/narratives (which can quote page text) are
        # dropped, and no checkpoint is persisted (see
        # _save_checkpoint_defensive).
        try:
            from .zero_retention import is_enabled as _zr_enabled2
            from .zero_retention import prune_history as _zr_prune

            if _zr_enabled2():
                _zr_prune(history)
        except Exception:
            pass
        # Task 9: long-horizon compaction — every 25 steps the loop
        # writes a deterministic summary into the checkpoint and plans
        # from the summary + the last steps from then on.
        _maybe_compact_history(working_memory, history, instruction, steps_done, long_horizon)
        checkpoint_started = time.perf_counter()
        _save_checkpoint_defensive(task_id, conversation_id, session_id, steps_done, raw_url, history, working_memory)
        metrics("checkpoint", checkpoint_started)
        # Task 11: snapshot this executed step's timings — after the
        # checkpoint, so the checkpoint cost belongs to the step
        # (action type + durations only — never names, values, or
        # page text).
        _step_entry = timings.flush_step(steps_done, action.get("type") or "step", batch_continuation)
        # Task 13: one structured JSON log line per executed step
        # (navigator.observe) — same StepTiming object, no second
        # timing system. See backend/app/observability.py.
        from .observability import log_step as _log_step

        _log_step(task_id, _step_entry, "ok" if result.get("ok") else "failed")

        # Task 11: batch continuation — execute the next step of the
        # already-validated plan without re-planning, when the step
        # just executed cannot have changed the page (a non-submitting
        # type), it succeeded, and the post-action observation is on
        # the same page the plan was built from. Anything else ends
        # the batch: the next iteration re-observes and re-plans.
        # REVIEW (Task 11 audit): "same page" means the same URL *and*
        # the same DOM fingerprint. A type step can mutate the DOM
        # (autocomplete dropdown, validation message, dynamic fields)
        # without navigating, and the pinned plan's refs were quoted
        # against the pre-type tree. URL equality alone let a batch run
        # on after such a change without the planner ever seeing it;
        # the fingerprint (url | title | element count | first 12
        # target ids) catches count/title/identity changes with no
        # extra round trip — the post-action observation is already in
        # memory. A missing baseline fingerprint pins no batch at all
        # (fail closed on the optimisation, never on safety).
        if steps_done < effective_max_steps:
            _exec_idx = next((i for i, s in enumerate(steps) if s is first), 0)
            _remainder = steps[_exec_idx + 1:]
            _dom_unchanged = (
                plan_fingerprint is not None
                and cached_obs is not None
                and observation_fingerprint(cached_obs) == plan_fingerprint
            )
            if (
                _remainder
                and result.get("ok")
                and is_non_submitting_type(first)
                and cached_obs is not None
                and observation_url(cached_obs) == plan_url
                and _dom_unchanged
                # Task 1 (automation): an unverified outcome is a
                # silent no-op — never pin the next batch step on it.
                # The next iteration re-observes and replans instead.
                and not _outcome_unverified
                # Task 12: the operator approved this step only — do
                # not pin the rest of the batch. The next iteration
                # re-observes and re-plans, so the next step gets its
                # own preview and its own confirmation.
                and not step_only_approval
            ):
                pending_batch = {
                    "steps": list(_remainder),
                    "payload": payload,
                    "raw_obs": raw_obs,
                    "tree": plan_tree,
                    "refs": plan_refs,
                    "url": plan_url,
                    "fingerprint": plan_fingerprint,
                }

        if steps_done >= effective_max_steps:
            break

    if is_cancelled(task_id):
        return {"final": "cancelled", "steps": steps_done, "summary": None, "history": history}
    final_obs = cached_obs
    if final_obs is None:
        final_obs = obs_factory()
        if asyncio.iscoroutine(final_obs):
            try:
                final_obs = await final_obs
            except Exception:
                final_obs = {}
    return {"final": "budget_exceeded", "steps": steps_done, "summary": _summary(final_obs, history), "history": history}


# RC-LIVE-06: the mock provider answers by substring matching, so a
# non-greeting instruction can come back as the canned greeting
# ("hi" in "thing"). That must never be marked completed. The greeting
# is matched verbatim (the mock's exact canned string) and the
# instruction is a greeting only when a greeting word appears as a
# whole word — "high" or "thing" do not count.
_MOCK_CANNED_GREETING = (
    "Hello! I am PrivAgent, your privacy-preserving AI assistant. "
    "How can I help you today?"
)
_GREETING_WORDS = frozenset({"hi", "hello", "hey", "greetings", "howdy"})


def _is_greeting_instruction(instruction: str) -> bool:
    words = re.findall(r"[a-z]+", (instruction or "").lower())
    return any(w in _GREETING_WORDS for w in words)


def _is_mock_canned_greeting(instruction: str, answer: str) -> bool:
    """True when *answer* is the mock's canned greeting but the
    instruction was not a greeting — a false completion, never a
    real answer."""
    stripped = (answer or "").strip()
    if stripped != _MOCK_CANNED_GREETING and not stripped.startswith(_MOCK_CANNED_GREETING + "\n"):
        return False
    return not _is_greeting_instruction(instruction)


# ---------------------------------------------------------------------------
# Task-state taxonomy (fixA M7, CONTRACTS4 §4) — applied where a
# verified outcome is recorded on the TaskRecord, and ONLY there:
# this mapping never touches dispatch or routing, and it never
# changes what the turn did, only the state the outcome is recorded
# under. The verifier is honest in prose but its states drifted:
# a missing account / missing capability is a BLOCKER, not a
# failure ("no mail account" ended failed) and not a completion
# ("no file tool" ended completed); a correct no-op cancel is
# COMPLETED, not failed; a clarification question is
# AWAITING_INPUT, not failed. A client reading taskState must be
# able to tell "blocked by a missing account" from "failed".
# ---------------------------------------------------------------------------

# An honest refusal whose ONLY reason is a missing account or a
# missing capability. Phrases are the companions' own wording, not
# user prompts — keep this list to blockers the product itself
# reports, never to a guess about what the user meant.
_MISSING_CAPABILITY_MARKERS = (
    "no active mail account",
    "no mail account",
    "mail account not connected",
    "mail account is not connected",
    "no active email account",
    "no email account",
    "no file tool",
    "extension is not connected",
    "extension not connected",
)

# A correct no-op cancel: the thing to cancel never existed, so
# there is nothing to undo — the turn did exactly what was asked.
_NOOP_CANCEL_MARKERS = (
    "nothing was ever created",
    "nothing to undo",
    "nothing to cancel",
    "already cancelled",
    "nothing to remove",
)

# A clarification asks the user for a missing input before the work
# can proceed ("I need the actual target first … tell me the exact
# model"). A question mark alone is not enough — a failed turn may
# end with a rhetorical question — so the message must ALSO carry
# an explicit ask for a missing detail.
#
# fixC N4: live clarifications asked WITHOUT a question mark, so the
# old "?" gate missed them — D4 asked with imperatives ("Send me the
# model name", "Give me the Kindle link", "I need a specific
# listing"), C8 asked "Which models?" / "Which way do you want to
# go?" (plural "models" and "way" were not in the noun list), and C12
# asked "tell me your local time and timezone" as a statement. Two
# tiers now: a STRONG ask (an explicit request for a missing input)
# counts on its own; the weaker question-form ask still needs a "?"
# so a rhetorical question cannot flip a genuine failure.
_CLARIFICATION_STRONG_RES = (
    # "I need a specific listing" / "I need your timezone" — but not
    # "I need to check …", which is the agent describing its own next
    # step, not asking the user for anything.
    re.compile(r"\bi need (?!to\b)", re.IGNORECASE),
    re.compile(r"\b(?:send|give) me\b", re.IGNORECASE),
    re.compile(r"\b(?:tell|send) me (?:the|a|an|your|which)\b", re.IGNORECASE),
    re.compile(
        r"\bwhich (?:one|models?|kind|product|date|time|day|version|watch|job|way)\b",
        re.IGNORECASE,
    ),
)
_CLARIFICATION_ASK_RES = (
    re.compile(r"\bi need (?:the|a|an|to know|your)\b", re.IGNORECASE),
    re.compile(r"\b(?:tell|send) me (?:the|a|an|your|which)\b", re.IGNORECASE),
    re.compile(
        r"\bwhich (?:one|models?|kind|product|date|time|day|version|watch|job|way)\b",
        re.IGNORECASE,
    ),
)


def _is_clarification_message(message: str) -> bool:
    """True when the message asks the user for a missing input,
    rather than reporting an outcome: either an explicit request for
    a missing detail (imperative or not), or a question carrying an
    explicit ask."""
    text = message or ""
    if any(p.search(text) for p in _CLARIFICATION_STRONG_RES):
        return True
    if "?" not in text:
        return False
    return any(p.search(text) for p in _CLARIFICATION_ASK_RES)


def _is_capability_turn(instruction: str, message: str) -> bool:
    """True when the turn answered a capabilities question: the
    instruction asked what PrivAgent can do, or the message IS the
    live capability overview (its header is deterministic)."""
    if (message or "").startswith("### PrivAgent Capabilities"):
        return True
    try:
        from .capabilities import is_capability_query

        return bool(is_capability_query(instruction or ""))
    except Exception:
        return False


def _map_outcome_state(instruction: str, verified_state: str,
                       message: str) -> str:
    """Reclassify a verified outcome into the CONTRACTS4 §4 state
    taxonomy. Order matters: a no-op cancel wins over a
    clarification (its message may end with a question), and a
    missing-capability blocker wins over a clarification (its
    message may offer an alternative and ask which one)."""
    # fixC N2: a capabilities listing is a delivered answer, not a
    # blocked turn. The overview honestly reports the pieces that are
    # not connected ("extension is not connected"), which the
    # missing-capability rule below would misread as a blocker and
    # record the turn blocked even though the user got exactly what
    # they asked for. A capability turn keeps the verifier's state.
    if _is_capability_turn(instruction, message):
        return verified_state
    low = (message or "").lower()
    if verified_state == "failed" and re.search(
            r"\b(?:cancel|delete|stop|remove)\b", (instruction or "").lower()):
        if any(m in low for m in _NOOP_CANCEL_MARKERS):
            return "completed"
    if verified_state in ("failed", "completed"):
        if any(m in low for m in _MISSING_CAPABILITY_MARKERS):
            return "blocked"
    if verified_state == "failed" and _is_clarification_message(message or ""):
        return "awaiting_input"
    return verified_state


# ---------------------------------------------------------------------------
# Ask-user gate (Stream D, RC-1.1 / R5-07, CONTRACTS §2)
# ---------------------------------------------------------------------------
# The generic missing-information interaction: pause the task in
# ``awaiting_input``, ask one structured question, wait for the
# operator's answer, and resume the SAME task from its checkpoint —
# without restarting the objective. The planner's SYSTEM_FRAME §15
# ("assume defaults and start, never stall") is Stream B's rule to
# change; this gate is the mechanism the loop uses once a question is
# raised, deterministically (ambiguity, missing slots) or by the
# planner once B wires the action type.
#
# Delivery of the answer: the operator replies in the same chat
# (``POST /api/chat/{id}/message`` → a new task → the intercept at the
# top of :func:`run_task` delivers the text to the paused task), or a
# future REST/WS endpoint calls :func:`answer_ask_user` /
# :func:`cancel_ask_user` directly (same shape as the confirmation and
# takeover endpoints in main.py — Stream C to add; the helpers are
# already here). Sensitive questions (passwords, OTPs, recovery codes,
# card details) are FORBIDDEN in chat — the gate refuses them and the
# caller falls back to takeover or fails honestly.
#
# State lives on the TaskRecord as dynamic attributes (hub.TaskRecord
# is a plain dataclass, not Stream D's file, so no schema change):
# ``pending_ask_user`` (the question dict), ``ask_user_event``
# (asyncio.Event), ``ask_user_answer`` (str|None),
# ``ask_user_cancelled`` (bool). The question is also checkpointed
# before pausing, so the pause itself survives in the checkpoint.
# ---------------------------------------------------------------------------

ASK_USER_TIMEOUT_S_DEFAULT = 300


async def _broadcast_ask_user(record: TaskRecord, pending: dict[str, Any]) -> None:
    """Send the CONTRACTS §2 ASK_USER event to every client socket."""
    payload = {
        "type": "ASK_USER",
        "task_id": record.task_id,
        "question_id": pending["question_id"],
        "question": pending["question"],
        "kind": pending["kind"],
        "options": pending.get("options"),
        "sensitive": False,
        "timeout_s": pending.get("timeout_s", ASK_USER_TIMEOUT_S_DEFAULT),
    }
    for ws in list(getattr(real_hub, "client_sockets", None) or []):
        try:
            await ws.send_json(payload)
        except Exception:
            try:
                real_hub.client_sockets.remove(ws)
            except (ValueError, AttributeError):
                pass


def answer_ask_user(task_id: str, answer: str) -> bool:
    """Deliver an answer to a task paused in ``awaiting_input``.

    Called by the chat-message intercept in :func:`run_task` and (once
    Stream C adds the endpoint) by ``POST /api/task/{id}/ask-user/answer``.
    Returns False when there is no such paused task.
    """
    record = real_hub.tasks.get(task_id)
    if record is None or record.state != "awaiting_input":
        return False
    event = getattr(record, "ask_user_event", None)
    if event is None:
        return False
    record.ask_user_answer = answer
    record.ask_user_cancelled = False
    event.set()
    return True


def cancel_ask_user(task_id: str) -> bool:
    """Cancel a task paused in ``awaiting_input``. Same contract as
    :func:`answer_ask_user`; returns False when nothing is paused."""
    record = real_hub.tasks.get(task_id)
    if record is None or record.state != "awaiting_input":
        return False
    event = getattr(record, "ask_user_event", None)
    if event is None:
        return False
    record.ask_user_answer = None
    record.ask_user_cancelled = True
    event.set()
    return True


# FIX-B (M10): plausibility gate for pending ask-user answers.
# The intercept used to treat EVERY next chat message as the answer
# to the pending question — "what time is it in Tokyo right now",
# asked while a booking date was pending, was swallowed as the date
# and no time was ever given. A pending answer must only consume a
# turn that plausibly answers it; an unrelated question runs as its
# own turn and the pending question stays open (re-asked on the
# reply — see the deferred_ask_user note at the chat-only
# completion point in _run_task_impl).
_DATE_TIME_VALUE_RE = re.compile(
    r"\b(?:today|tonight|tomorrow|yesterday|next\s+week|this\s+week|"
    r"this\s+weekend|next\s+weekend|monday|tuesday|wednesday|thursday|"
    r"friday|saturday|sunday|january|february|march|april|may|june|"
    r"july|august|september|october|november|december)\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)\b"
    r"|\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b"
    r"|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b|\bo['\u2019]?clock\b"
    r"|\bin\s+\d+\s*(?:minutes?|mins?|hours?|hrs?|days?|weeks?)\b"
    r"|\bat\s+\d{1,2}\s*(?:am|pm)?\b",
    re.IGNORECASE,
)
_BUDGET_VALUE_RE = re.compile(
    r"(?:\u20b9|\$|\u20ac|\u00a3|rs\.?|inr|usd)\s?[\d,]+|[\d,]+\s*(?:rupees|dollars|rs\.?)",
    re.IGNORECASE,
)
_QUESTION_SHAPE_RE = re.compile(
    r"^\s*(?:what|when|where|who|whom|whose|why|how|which|is|are|was|were|"
    r"can|could|should|would|do|does|did|will|shall|may|might)\b|\?\s*$",
    re.IGNORECASE,
)


def _plausible_ask_user_answer(pending: dict[str, Any], text: str) -> bool:
    """True when `text` plausibly answers the pending ask-user
    question. Pure function — unit-tested directly.

    * options present: the text names one of them (or is not a
      question about something else — a free-text answer counts).
    * ``date_time``: the text carries a date/time VALUE ("tomorrow",
      "12 Dec", "7pm") — a question about the time ("what time is it
      in Tokyo right now") carries none and is implausible.
    * ``budget``: the text carries an amount.
    * ``confirmation``: a yes/no (or an option); a question-shaped
      turn is implausible.
    * every other kind (file / account / auth / preference /
      missing_info): no value test exists, so the old behaviour is
      kept — the turn is consumed.
    """
    t = (text or "").strip()
    if not t:
        return False
    options = pending.get("options") if isinstance(pending, dict) else None
    if options:
        norm = t.lower()
        if any(str(o).strip().lower() in norm or norm in str(o).strip().lower() for o in options):
            return True
        if _QUESTION_SHAPE_RE.search(t):
            return False
        return True
    kind = (pending.get("kind") if isinstance(pending, dict) else None) or "missing_info"
    if kind == "date_time":
        if not _DATE_TIME_VALUE_RE.search(t):
            return False
        # A question-shaped turn that merely CONTAINS a date word is
        # not an answer ("what's the weather in Pune today" carries
        # "today" but asks about the weather). Strip the date/time
        # values: what remains must be a bare proposal ("what about
        # tomorrow?", "is Friday ok?"), not a question about another
        # topic with two or more content words left over.
        if _QUESTION_SHAPE_RE.search(t):
            stripped = _DATE_TIME_VALUE_RE.sub(" ", t)
            stripped = re.sub(
                r"\b(?:what|about|is|it|the|a|an|please|maybe|how|or|can|we|do|does|did|"
                r"you|i|me|my|ok|okay|fine|sure|yes|yeah|that|this|then|so|and|for|on|at|"
                r"in|to|be|would|could|should|let|us|work|works|good|great|sounds?)\b",
                " ", stripped, flags=re.IGNORECASE,
            )
            if len(re.findall(r"[a-z]+", stripped.lower())) >= 2:
                return False
        return True
    if kind == "budget":
        return bool(_BUDGET_VALUE_RE.search(t))
    if kind == "confirmation":
        if _QUESTION_SHAPE_RE.search(t):
            return False
        return bool(re.match(
            r"^(?:yes|yeah|yep|yup|ok|okay|sure|no|nope|not\s+really|go\s+ahead|do\s+it)\b",
            t, re.IGNORECASE,
        ) or len(t) < 80)
    return True


async def _deliver_pending_ask_user_answer(record: TaskRecord) -> bool:
    """Chat-message intercept: a message sent while another task in
    this chat is ``awaiting_input`` IS the answer to its pending
    question. Delivers it, completes this message as a passthrough,
    and returns True so the caller returns without starting a new
    task. The words ``cancel`` / ``stop`` (alone) cancel the paused
    task instead. Returns False when nothing is paused, and also
    when the message does not plausibly answer the pending question
    (FIX-B M10) — that turn then runs as its own task, the pending
    question stays open, and the reply re-asks it.
    """
    if not record.chat_id:
        return False
    text = (record.instruction or "").strip()
    if not text:
        return False
    for other in list(real_hub.tasks.values()):
        if other.task_id == record.task_id:
            continue
        if getattr(other, "chat_id", None) != record.chat_id:
            continue
        if other.state != "awaiting_input":
            continue
        pending = getattr(other, "pending_ask_user", None)
        if not isinstance(pending, dict):
            continue
        # FIX-B (M10): plausibility is judged BEFORE the user message
        # is persisted here — a declined turn falls through to
        # run_task's normal persist, so persisting first would store
        # the message twice.
        if text.lower() not in ("cancel", "stop", "never mind", "nevermind") and not _plausible_ask_user_answer(pending, text):
            record.deferred_ask_user = pending
            return False
        # The operator's own message belongs in the chat history even
        # though this task is only a passthrough (run_task's normal
        # user-message persist happens after this intercept).
        try:
            from . import db

            db.add_message(record.chat_id, "user", record.instruction, task_id=record.task_id)
        except Exception:
            pass
        if text.lower() in ("cancel", "stop", "never mind", "nevermind"):
            cancel_ask_user(other.task_id)
            record.message = "Cancelled — the paused task was cancelled as you asked."
        else:
            answer_ask_user(other.task_id, text)
            record.message = (
                "Got it — your answer is on its way back to the paused task "
                f"('{str(pending.get('question') or '')[:100]}')."
            )
        record.state = "completed"
        record.steps_done = 1
        record.route = {"via": "ask_user_answer", "for_task": other.task_id}
        await real_hub.broadcast_progress(record)
        if record.chat_id:
            try:
                _persist_agent_message(
                    record.chat_id, record.message,
                    evidence="ask_user_answer", task_id=record.task_id,
                )
            except Exception:
                pass
        return True
    return False


class _AskUserGate:
    """Pause a task, ask one structured question, await the answer.

    Mirrors :class:`_ConfirmGate` / :class:`_TakeoverGate` (loop_gates):
    the wait is an ``asyncio.Event`` on the task record, resolved by
    :func:`answer_ask_user` / :func:`cancel_ask_user`. The caller
    checkpoints BEFORE calling :meth:`ask` and resumes in the same
    coroutine afterwards — no restart, no new task id.
    """

    def __init__(self, record: TaskRecord) -> None:
        self._record = record

    async def ask(
        self,
        *,
        question: str,
        kind: str = "missing_info",
        options: Optional[list[str]] = None,
        timeout_s: float = ASK_USER_TIMEOUT_S_DEFAULT,
    ) -> tuple[str, Optional[str]]:
        """Returns ("answer", text) | ("cancel", None) |
        ("timeout", None) | ("refused-sensitive", None)."""
        from .fast_path import ASK_USER_KINDS, is_sensitive_question

        record = self._record
        if kind not in ASK_USER_KINDS:
            kind = "missing_info"
        if is_sensitive_question(question, kind):
            return "refused-sensitive", None
        pending = {
            "question_id": uuid.uuid4().hex,
            "question": question,
            "kind": kind,
            "options": list(options) if options else None,
            "sensitive": False,
            "timeout_s": timeout_s,
            "asked_at": time.time(),
        }
        record.pending_ask_user = pending
        record.ask_user_event = asyncio.Event()
        record.ask_user_answer = None
        record.ask_user_cancelled = False
        record.state = "awaiting_input"
        record.message = question
        await _broadcast_ask_user(record, pending)
        await real_hub.broadcast_progress(record)
        try:
            await asyncio.wait_for(record.ask_user_event.wait(), timeout_s)
        except asyncio.TimeoutError:
            record.pending_ask_user = None
            return "timeout", None
        if record.ask_user_cancelled:
            record.pending_ask_user = None
            return "cancel", None
        record.pending_ask_user = None
        return "answer", record.ask_user_answer


def _handle_schedule_intent(
    intent: dict[str, Any], *, allowed_domains: Optional[list[str]] = None,
    chat_id: Optional[str] = None,
) -> str:
    """Create a real scheduled job from a CONTRACTS §4 schedule intent
    (Stream D routes, Stream C owns the scheduler itself).

    Uses the existing ``scheduler.create_job`` — no parallel path.
    Replies with the job id, the next run in IST (UTC+5:30, offset
    stated), and the pause/resume/cancel affordance. One-off jobs
    ("in N minutes") are created the same way — the scheduler stores
    them as schedule_kind=once and they run exactly once.
    """
    sched = intent.get("schedule") or {}
    kind = sched.get("kind")
    instruction = str(intent.get("instruction") or "").strip()
    if kind == "once":
        minutes = int(sched.get("in_minutes") or 0)
        if minutes <= 0:
            return "I couldn't work out the delay — try 'in 5 minutes' or 'in 2 hours'."
        schedule_str = f"in {minutes} minutes"
        when = f"once, in {minutes} minutes"
    elif kind == "every":
        minutes = int(sched.get("interval_minutes") or 0)
        if minutes <= 0:
            return "I couldn't work out the repeat interval — try 'every 30 minutes' or 'every 6 hours'."
        if minutes % 1440 == 0:
            schedule_str = f"every {minutes // 1440}d"
        elif minutes % 60 == 0:
            schedule_str = f"every {minutes // 60}h"
        else:
            schedule_str = f"every {minutes}m"
        when = f"every {minutes} minutes"
    elif kind == "daily":
        time_utc = str(sched.get("time_utc") or "")
        time_ist = str(sched.get("time_ist") or "")
        if not time_utc:
            return "I couldn't work out the daily time — try 'daily at 8 AM'."
        schedule_str = f"daily {time_utc}"
        when = f"daily at {time_ist} IST ({time_utc} UTC)"
    else:
        return "I couldn't work out that schedule — try 'every 30 minutes' or 'daily at 8 AM'."
    try:
        from .scheduler import create_job

        job = create_job(instruction, schedule_str, allowed_domains=allowed_domains,
                         conversation_id=chat_id)
    except ValueError as exc:
        return f"I couldn't create that schedule: {exc}"
    except Exception:
        return "Scheduling isn't available right now — the scheduler failed to create the job."
    job_id = str(job.get("id") or "")
    next_run = job.get("next_run_at")
    try:
        next_ist = time.strftime("%d %b %Y %H:%M IST", time.gmtime(float(next_run) + 19800))
    except (TypeError, ValueError):
        next_ist = "unknown — check the Control Center"
    return (
        f"Scheduled ({when}) — job `{job_id}`: '{instruction}'.\n"
        f"Next run: {next_ist} (IST, UTC+5:30).\n"
        f"Pause, resume or cancel it from the Control Center (job `{job_id}`), "
        f"or tell me 'pause job {job_id}'."
    )


async def _run_http_research_path(task_id: str, record: Any, classification: Any,
                                  initial_memory: dict[str, Any],
                                  chat_id: str | None) -> bool:
    """Stream B: run a RESEARCH_TASK over HTTP, without the extension.

    DEMO2 §Task 12a: NL research died at the extension gate because
    RESEARCH_TASK routed to the browser loop. Research achievable
    over HTTP/MCP must not require the extension, so NEW_RESEARCH and
    REFINE run the bounded HTTP pipeline
    (:mod:`app.research.pipeline`) here instead.

    Returns True when the task was settled here (completed, or failed
    honestly with the pipeline's diagnosis), False when the caller
    should fall through to the browser loop — that happens only when
    the pipeline could not gather enough evidence AND the extension
    is connected, so a JS-heavy target still gets its old chance.
    """
    from .research.models import ResearchKnowledgePackage
    from .research.pipeline import run_http_research_pipeline

    record.state = "running"
    record.message = "Researching over HTTP — discovering sources…"
    await real_hub.broadcast_progress(record)

    seed_pkg: ResearchKnowledgePackage | None = None
    pkg_data = initial_memory.get("research_knowledge_package")
    if isinstance(pkg_data, dict):
        try:
            seed_pkg = ResearchKnowledgePackage.from_dict(pkg_data)
        except Exception:
            seed_pkg = None

    try:
        provider = _provider_for_config()
    except Exception as exc:  # noqa: BLE001 — no provider is a failed task, never a mock
        record.steps_done = 1
        record.state = "failed"
        record.message = f"Research failed: no provider is available ({exc}). Configure a real provider and retry."
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
            except Exception:
                pass
        return True
    try:
        from .providers.mock import MockProvider

        if isinstance(provider, MockProvider):
            record.steps_done = 1
            record.state = "failed"
            record.message = (
                "Research failed: the configured provider is the mock provider "
                "(MOCK_GREETING_MISMATCH) — no real answer was produced. "
                "Configure a real provider and retry."
            )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
                except Exception:
                    pass
            return True
    except Exception:
        pass

    result = run_http_research_pipeline(
        task_id=task_id,
        instruction=record.instruction,
        topic=classification.research_topic or initial_memory.get("research_topic"),
        provider=provider,
        seed_pkg=seed_pkg,
        requested_format=classification.requested_format,
        deliverable_type=classification.deliverable_type,
    )
    if not result.ok:
        if real_hub.extension_sockets:
            # Browser fallback: the old loop gets its chance.
            return False
        record.steps_done = max(1, result.steps_used)
        record.state = "failed"
        reasons = "; ".join(
            f"{(r.get('url') or '')[:50]}: {r.get('reason') or ''}"[:160]
            for r in (result.rejected or [])[:4]
        )
        record.message = (
            f"Research failed: {result.error} "
            f"Steps used: {result.steps_used}/40; provider calls: {result.planner_calls}; "
            f"sources accepted: {len(result.sources)}, rejected: {len(result.rejected)}."
            + (f" Rejections: {reasons}" if reasons else "")
        )
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
            except Exception:
                pass
        return True

    pkg = result.pkg
    assert pkg is not None
    working_memory = dict(initial_memory)
    working_memory["is_research"] = True
    working_memory["research_knowledge_package"] = pkg.to_dict()
    working_memory["research_topic"] = pkg.topic.title
    working_memory["instruction"] = record.instruction
    # Stream C: result.formats is empty when no format was explicitly
    # requested (the pipeline no longer defaults to pdf) — a bare
    # research ask completes on its research results, with no file.
    # The artifact gate in loop_research decides explicitness from
    # the instruction + classification; the formats list here only
    # carries what the pipeline found.
    working_memory["requested_format"] = result.formats[0] if result.formats else None
    working_memory["deliverable_type"] = classification.deliverable_type
    working_memory["research_plan"] = pkg.metadata.get("research_plan")
    working_memory["research_stage"] = "completed"
    summary_msg = pkg.topic.findings_summary or pkg.topic.title
    final_msg = _finalize_research_summary(task_id, chat_id, working_memory, summary_msg)
    arts = working_memory.get("artifacts") or []
    if not arts and working_memory.get("artifact_not_requested"):
        # Stream C: research completed, no artifact was requested, so
        # none was rendered. This is a completed research task, not a
        # deliverable failure — the findings above are the result.
        record.steps_done = max(1, result.steps_used)
        record.state = "completed"
        record.message = final_msg
        record.route = {
            "via": "http_research",
            "planner_calls": result.planner_calls,
            "steps": result.steps_used,
            "sources_accepted": len(result.sources),
            "sources_rejected": len(result.rejected),
            "synthesis_path": result.synthesis_path,
            "artifact": None,
        }
        _save_checkpoint_defensive(
            task_id=task_id,
            conversation_id=chat_id,
            session_id=f"sess_http_research_{task_id}",
            steps_done=record.steps_done,
            raw_url="",
            history=[{"role": "assistant", "content": record.message}],
            working_memory=working_memory,
        )
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, record.message, evidence="research", task_id=task_id)
            except Exception:
                pass
        return True
    if not arts:
        errors = working_memory.get("research_artifact_errors") or []
        detail = "; ".join(
            f"{e.get('format') or 'render'}: {e.get('error')}" for e in errors
        ) or "no artifact was produced"
        record.steps_done = max(1, result.steps_used)
        record.state = "failed"
        record.message = (
            f"Research completed, but deliverable generation failed: {detail}. "
            "The findings above were collected from "
            f"{len(result.sources)} source(s) but no verified file could be produced."
        )
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
            except Exception:
                pass
        return True

    record.steps_done = max(1, result.steps_used)
    record.state = "completed"
    record.message = final_msg
    record.route = {
        "via": "http_research",
        "planner_calls": result.planner_calls,
        "steps": result.steps_used,
        "sources_accepted": len(result.sources),
        "sources_rejected": len(result.rejected),
        "synthesis_path": result.synthesis_path,
    }
    _save_checkpoint_defensive(
        task_id=task_id,
        conversation_id=chat_id,
        session_id=f"sess_http_research_{task_id}",
        steps_done=record.steps_done,
        raw_url="",
        history=[{"role": "assistant", "content": record.message}],
        working_memory=working_memory,
    )
    await real_hub.broadcast_progress(record)
    if chat_id:
        try:
            _persist_derived_memory(chat_id, "last_deliverable", arts[0]["filename"])
            _persist_agent_message(chat_id, record.message, evidence="deliverable_exported", task_id=task_id)
        except Exception:
            pass
    return True
# ---------------------------------------------------------------------------
# Stream D (CONTRACTS3, DEMO2 §Task 11/12): trip-plan missing-info
# detection, deterministic reminders, and the shared ask-user gate.
#
# fast_path.detect_missing_info is deliberately narrow (reminder with
# no time, booking with no date, file with no attachment, buy with a
# budget phrase but no amount) and lives outside this stream's files,
# so the trip/transport patterns it misses live here:
#   * "Plan a trip to Bengaluru" — no date, no origin, no budget.
#     The old path classified it NEW_BROWSER_TASK and died at the
#     extension gate before any question could be asked (DEMO2 §11b).
#   * "Book me a train to Bengaluru" — fast_path's booking pattern
#     does not include trains/buses, so it fell to the LLM, which
#     asked in prose and completed the task (DEMO2 §11c).
# Both now pause with one structured question and resume the SAME
# task (see _ask_missing_info + the pre-extension gate in run_task).
# ---------------------------------------------------------------------------

_TRIP_PLAN_RE = re.compile(
    r"\b(plan|planning|organise|organize|arrange|map\s+out)\b"
    r".{0,50}\b(trip|travel|vacation|holiday|journey|visit|itinerary|tour)\b",
    re.IGNORECASE,
)
_BOOK_TRANSPORT_RE = re.compile(
    r"\b(book|reserve|schedule)\b.{0,60}\b(flight|train|bus|ticket|taxi|cab)\b",
    re.IGNORECASE,
)
_HAS_DATE_RE = re.compile(
    r"\b(today|tomorrow|tonight|next\s+(week|month|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|\d{1,2}[/-]\d{1,2}([/-]\d{2,4})?|\d{4}-\d{2}-\d{2}"
    r"|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}"
    r"|\d{1,2}\s*(am|pm)\b)",
    re.IGNORECASE,
)


def _home_origin_from_memory(initial_memory: dict[str, Any]) -> Optional[str]:
    """Saved home airport/city (e.g. DEL), if the operator stored one.

    Scans the labelled semantic facts first ("home airport is DEL"),
    then the preferences dict. Returns the stored value, or None.
    Used only to phrase the trip question — never assumed silently.
    """
    for fact in initial_memory.get("semantic_facts") or []:
        if not isinstance(fact, dict):
            continue
        key = str(fact.get("key") or "").lower()
        val = str(fact.get("value") or "").strip()
        if val and ("airport" in key or "home" in key):
            return val
    for key, val in (initial_memory.get("user_preferences") or {}).items():
        if isinstance(val, str) and val.strip() and ("airport" in str(key).lower() or "home" in str(key).lower()):
            return val.strip()
    return None


def _detect_trip_missing_info(
    instruction: str, *, home_origin: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """Missing-slot question for trip plans / transport bookings, or None.

    Only fires when the instruction names the trip/booking but no
    date at all — a dated trip goes straight to execution. The
    question asks for dates + origin (+ budget as an optional extra)
    in one go, so one pause covers the missing slots; the saved home
    origin, when present, is offered as the default to confirm, never
    assumed.
    """
    text = (instruction or "").strip()
    if not text or _HAS_DATE_RE.search(text):
        return None
    if _TRIP_PLAN_RE.search(text):
        origin_hint = (
            f" I have {home_origin} saved as your home airport — should I start from there?"
            if home_origin
            else ""
        )
        return {
            "kind": "date_time",
            "question": (
                "Which dates are you travelling, and from where?"
                f"{origin_hint}"
                " For example 'Delhi, 12–14 Dec' — add a budget too if you have one, e.g. 'under ₹10,000'."
            ),
            "options": None,
        }
    if _BOOK_TRANSPORT_RE.search(text):
        return {
            "kind": "date_time",
            "question": "Which date should I book for? For example 'tomorrow' or '12 Dec'.",
            "options": None,
        }
    return None


async def _ask_missing_info(
    record: TaskRecord,
    initial_memory: dict[str, Any],
    chat_id: Optional[str],
    missing: dict[str, Any],
) -> bool:
    """Pause for one missing-info question; resume the SAME task.

    Returns True when the operator answered (the answer is appended
    to the instruction and to ``ask_user_answers``; the caller
    continues). Returns False when the task ended (cancel / timeout /
    refused-sensitive) — the terminal state + message are already
    recorded and the caller must return.
    """
    from .fast_path import is_sensitive_question

    task_id = record.task_id
    question = str(missing.get("question") or "")
    kind = str(missing.get("kind") or "missing_info")
    options = missing.get("options")
    if is_sensitive_question(question, kind):
        record.state = "failed"
        record.message = (
            "I need that detail to proceed, but I can't ask for it in chat — "
            "passwords, codes and card details go through takeover in your browser only."
        )
        return False
    _save_checkpoint_defensive(
        task_id, chat_id, None, 0, "",
        [{"role": "user", "content": record.instruction}],
        {**initial_memory, "pending_ask_user": {"question": question, "kind": kind}},
    )
    outcome, answer = await _AskUserGate(record).ask(
        question=question, kind=kind, options=options
    )
    if outcome == "answer" and answer:
        initial_memory.setdefault("ask_user_answers", []).append(
            {"question": question, "answer": answer}
        )
        record.instruction = (
            f"{record.instruction}\n[Operator's answer to '{question}': {answer}]"
        )
        record.message = "Thinking..."
        await real_hub.broadcast_progress(record)
        return True
    if outcome == "cancel":
        record.state = "cancelled"
        record.message = "Cancelled — you didn't answer the question, so I stopped."
    elif outcome == "timeout":
        record.state = "failed"
        record.message = (
            "ASK_USER_TIMEOUT: no answer within 300 seconds — "
            "I stopped instead of guessing."
        )
    else:  # refused-sensitive (cannot happen for these questions)
        record.state = "failed"
        record.message = "I can't ask for that detail in chat."
    await real_hub.broadcast_progress(record)
    if chat_id:
        try:
            _persist_agent_message(
                chat_id, record.message,
                evidence="ask_user_cancelled" if outcome == "cancel" else "failed",
                task_id=task_id,
            )
        except Exception:
            pass
    return False


# ---------------------------------------------------------------------------
# Deterministic reminders (Stream D, DEMO2 §11d).
#
# The old path let the model answer a reminder in prose and claim a
# Google Calendar write that left no record anywhere — no calendar
# table, no scheduled job, no outbox row, no connected account. A
# reminder is now a real one-off (or daily) scheduled job with a
# receipt, and the fire-time instruction is a marker the loop handles
# deterministically (see _fire_scheduled_reminder in run_task): at
# fire time it posts a notification-outbox row + live broadcast and
# completes with that receipt. No calendar event is ever claimed —
# PrivAgent has no calendar account connected in this setup.
# ---------------------------------------------------------------------------

REMINDER_JOB_PREFIX = "[scheduled-reminder] "

_REMIND_RE = re.compile(r"\bremind\s+me\b", re.IGNORECASE)
_REMIND_IN_RE = re.compile(
    r"\bin\s+(\d+)\s*(minutes?|mins?|hours?|hrs?)\b", re.IGNORECASE)
_REMIND_DAY_TIME_RE = re.compile(
    r"\b(tomorrow|today)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.IGNORECASE)
_REMIND_TIME_DAY_RE = re.compile(
    r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s+(tomorrow|today)\b",
    re.IGNORECASE)
_REMIND_DAY_ONLY_RE = re.compile(r"\b(tomorrow|today)\b", re.IGNORECASE)
_REMIND_DAILY_RE = re.compile(
    r"\b(?:daily|every\s+day)\b(?:\s+at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.IGNORECASE)

_IST_OFFSET_S = 19800  # UTC+5:30, stated wherever it is used.


def _parse_reminder_time(text: str) -> Optional[dict[str, Any]]:
    """Parse the WHEN of a reminder into a scheduler form, or None.

    Returns ``{"kind": "once", "delay_minutes": int, "label": str}``
    or ``{"kind": "daily", "utc_hhmm": "HH:MM", "label": str}``.
    None means no time expression was found at all — the caller lets
    the ask-user gate ask for it. Times are the operator's (IST);
    "tomorrow 9" means 09:00 IST, "tomorrow" alone means 09:00 IST.
    """
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    raw = text or ""
    m = _REMIND_IN_RE.search(raw)
    if m:
        amount, unit = int(m.group(1)), m.group(2).lower()
        minutes = amount * 60 if unit.startswith(("hour", "hr")) else amount
        if minutes < 1 or minutes > 7 * 24 * 60:
            return {"kind": "unparseable",
                    "reason": "that delay is outside the 1 minute – 7 day range"}
        return {"kind": "once", "delay_minutes": minutes,
                "label": f"in {minutes} minutes" if minutes < 60 else f"in {minutes // 60}h {minutes % 60}m"}
    m = _REMIND_DAY_TIME_RE.search(raw)
    day_first = True
    if m is None:
        m = _REMIND_TIME_DAY_RE.search(raw)
        day_first = False
    day_word = hour_s = minute_s = marker = None
    if m:
        if day_first:
            day_word, hour_s, minute_s, marker = m.group(1), m.group(2), m.group(3), m.group(4)
        else:
            hour_s, minute_s, marker, day_word = m.group(1), m.group(2), m.group(3), m.group(4)
    else:
        m2 = _REMIND_DAY_ONLY_RE.search(raw)
        if m2:
            day_word, hour_s, minute_s, marker = m2.group(1), "9", "00", "am"
    if day_word is None:
        m3 = _REMIND_DAILY_RE.search(raw)
        if m3:
            hour = int(m3.group(1))
            minute = int(m3.group(2) or 0)
            mk = (m3.group(3) or "").lower()
            if mk == "pm" and hour != 12:
                hour += 12
            elif mk == "am" and hour == 12:
                hour = 0
            if not 0 <= hour <= 23 or not 0 <= minute <= 59:
                return {"kind": "unparseable", "reason": "that daily time is not a valid clock time"}
            utc_total = (hour * 60 + minute - 330) % (24 * 60)
            return {"kind": "daily",
                    "utc_hhmm": f"{utc_total // 60:02d}:{utc_total % 60:02d}",
                    "label": f"daily at {hour % 12 or 12}:{minute:02d} {'PM' if hour >= 12 else 'AM'} IST"}
        return None
    try:
        hour = int(hour_s or 9)
        minute = int(minute_s or 0)
    except (TypeError, ValueError):
        return {"kind": "unparseable", "reason": "that time is not a valid clock time"}
    mk = (marker or "").lower()
    if mk == "pm" and hour != 12:
        hour += 12
    elif mk == "am" and hour == 12:
        hour = 0
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return {"kind": "unparseable", "reason": "that time is not a valid clock time"}
    ist = ZoneInfo("Asia/Kolkata")
    now = datetime.now(ist)
    day = now.date() + timedelta(days=1 if day_word.lower() == "tomorrow" else 0)
    target = datetime(day.year, day.month, day.day, hour, minute, tzinfo=ist)
    if target <= now:
        target += timedelta(days=1)
    delay = int(-(-(target - now).total_seconds() // 60))  # ceil minutes
    if delay < 1 or delay > 7 * 24 * 60:
        return {"kind": "unparseable",
                "reason": "that time is more than 7 days away"}
    label = target.strftime("%A, %d %b %Y, %I:%M %p IST")
    return {"kind": "once", "delay_minutes": max(1, delay), "label": label,
            "run_at": target.astimezone(timezone.utc).timestamp()}


def _parse_reminder(instruction: str) -> Optional[dict[str, Any]]:
    """Split a reminder instruction into WHAT + WHEN, or None.

    None means "not a reminder, or no time expression yet" — the
    caller lets the normal path (ask-user gate, then the model) have
    it. A dict with ``time`` None means a time-like phrase was seen
    but could not be parsed — the caller fails honestly instead of
    letting the model invent a calendar write.
    """
    text = (instruction or "").strip()
    if not _REMIND_RE.search(text):
        return None
    # If an ask-user answer is appended, the time lives in the ANSWER
    # only — never in the question text. The question itself contains
    # example times ("...or 'in 30 minutes'") and the old code matched
    # the example first, so "in 2 minutes" created a 30-minute job
    # (caught live 2026-11-27). Parse the answer alone when present.
    _am = re.search(r"\[Operator's answer to '.*?': (.*)\]\s*$", text, re.DOTALL)
    parsed_time = _parse_reminder_time(_am.group(1).strip() if _am else text)
    if parsed_time is None:
        return None
    m = _REMIND_RE.search(text)
    rest = text[m.end():].strip()
    # The ask-user answer is appended after the instruction; it is
    # time, not content — cut it (and any other bracket) out of WHAT.
    rest = rest.split("[Operator's answer")[0]
    for pat in (_REMIND_IN_RE, _REMIND_DAY_TIME_RE, _REMIND_TIME_DAY_RE,
               _REMIND_DAY_ONLY_RE, _REMIND_DAILY_RE):
        rest = pat.sub(" ", rest)
    rest = re.sub(r"\s+", " ", rest).strip(" .,-")
    rest = re.sub(r"^(to|that|about|for)\s+", "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"\s+(to|that|about|for)$", "", rest, flags=re.IGNORECASE)
    what = rest or "reminder"
    return {"what": what, "time": parsed_time}


def _create_reminder_job(
    record: TaskRecord, parsed: dict[str, Any]
) -> tuple[str, bool]:
    """Create the scheduled job for a parsed reminder.

    Returns ``(answer, True)`` with the job receipt on success, or
    ``(failure_text, False)`` when the job cannot be created — the
    caller fails the task honestly with that text. The job
    instruction is the ``REMINDER_JOB_PREFIX`` marker, so the fire
    time delivers a notification receipt instead of re-running the
    reminder as a fresh conversational task.
    """
    what = parsed["what"]
    when = parsed["time"]
    try:
        from .scheduler import create_job

        if when["kind"] == "daily":
            job = create_job(
                f"{REMINDER_JOB_PREFIX}{what}",
                f"daily {when['utc_hhmm']}",
                allowed_domains=record.allowed_domains,
                conversation_id=record.chat_id,
            )
            when_text = when["label"]
        else:
            job = create_job(
                f"{REMINDER_JOB_PREFIX}{what}",
                f"in {when['delay_minutes']} minutes",
                allowed_domains=record.allowed_domains,
                conversation_id=record.chat_id,
            )
            when_text = when["label"]
    except ValueError as exc:
        return (f"I couldn't set that reminder: {exc}. "
                "No reminder was set and nothing was written to any calendar.", False)
    except Exception:
        return ("The reminder scheduler isn't available right now — "
                "no reminder was set and nothing was written to any calendar.", False)
    job_id = str(job.get("id") or "")
    record.route = {"via": "reminder_job", "job_id": job_id,
                    "kind": when["kind"]}
    try:
        next_ist = time.strftime(
            "%d %b %Y %H:%M IST",
            time.gmtime(float(job.get("next_run_at")) + _IST_OFFSET_S))
    except (TypeError, ValueError):
        next_ist = "unknown — check the Control Center"
    once_or_daily = "daily scheduled job" if when["kind"] == "daily" else "one-off scheduled job"
    answer = (
        f"Reminder set: {what} — {when_text} ({once_or_daily} `{job_id}`, "
        f"next run {next_ist}).\n"
        "No calendar event was created: PrivAgent has no calendar account connected here, "
        "so this reminder lives as a scheduled job and will arrive as a notification when it fires.\n"
        f"Receipt: scheduled job `{job_id}`."
    )
    return (answer, True)


async def _fire_scheduled_reminder(record: TaskRecord) -> None:
    """Deliver a fired reminder job: notification receipt, then done.

    The job instruction is ``REMINDER_JOB_PREFIX + what``. Delivery
    is an outbox row (durable + pulled on reconnect) plus a live WS
    broadcast — the same contract §3 channel as watch alerts. The
    scheduler records the outcome from this task's terminal state.
    """
    what = (record.instruction or "")[len(REMINDER_JOB_PREFIX):].strip() or "reminder"
    note_id = ""
    try:
        from . import db as _db_mod
        from .monitoring_scheduler import (
            broadcast_outbox_notification,
            post_outbox_notification,
        )

        # Pass the resolved DB path explicitly: the scheduler's
        # schema cache is keyed by the db_path argument (None), so a
        # bare call after another database was used in this process
        # would skip creating the outbox table here.
        try:
            _db_path: Optional[str] = str(_db_mod.get_default_db_path())
        except Exception:
            _db_path = None
        note_id = post_outbox_notification(
            "reminder", record.task_id,
            f"Reminder: {what}",
            f"Reminder: {what} — due now.",
            diff_data={"task_id": record.task_id, "kind": "reminder"},
            db_path=_db_path,
        )
        try:
            await broadcast_outbox_notification(note_id, db_path=_db_path)
        except Exception:
            pass
    except Exception:
        pass
    record.steps_done = 1
    record.state = "completed"
    record.message = (
        f"Reminder delivered: {what}."
        + (f" Notification receipt `{note_id}`." if note_id else
           " (Notification outbox was unavailable — check the Control Center.)")
    )
    await real_hub.broadcast_progress(record)


# ---------------------------------------------------------------------------
# Durable task records (Stream D, RC-LIVE-05).
# ---------------------------------------------------------------------------

def _persist_task_record(task_id: str) -> None:
    """Persist one task's durable record at run_task exit.

    Writes the task_records row (queryable outcome) and a terminal
    checkpoint carrying ``final_state`` so main._require can restore
    the record after a backend restart — conversational tasks used to
    leave neither, so a restart 404'd them. Merges with any existing
    checkpoint instead of overwriting its history. Never raises: a
    persistence failure must not fail the task itself. Under zero
    retention no durable record is written, by design.
    """
    record = real_hub.tasks.get(task_id)
    if record is None:
        return
    try:
        from .zero_retention import checkpoints_allowed

        if not checkpoints_allowed():
            return
    except Exception:
        pass
    try:
        from . import db

        db.init_db()
        db.save_task_record(
            task_id,
            chat_id=record.chat_id,
            instruction=record.instruction,
            state=record.state,
            steps_done=record.steps_done,
            message=record.message,
            intent=record.intent,
        )
    except Exception:
        pass
    try:
        from . import db

        cp = db.get_task_checkpoint(task_id)
        wm = dict((cp or {}).get("working_memory") or {})
        if record.state in ("completed", "failed", "cancelled", "blocked"):
            wm["final_state"] = record.state
        wm.setdefault("instruction", record.instruction)
        if record.allowed_domains is not None:
            wm.setdefault("allowed_domains", list(record.allowed_domains))
        wm.setdefault("long_horizon", bool(record.long_horizon))
        wm.setdefault("background", bool(record.background))
        if isinstance(record.tabs, list) and record.tabs:
            wm.setdefault("tabs", [dict(t) for t in record.tabs if isinstance(t, dict)])
        history = list((cp or {}).get("history") or [])
        if not history and record.message:
            history = [{"role": "assistant", "content": record.message}]
        _save_checkpoint_defensive(
            task_id, record.chat_id, record.session_id,
            max(int((cp or {}).get("step_index") or 0), int(record.steps_done or 0)),
            str((cp or {}).get("last_url") or ""),
            history, wm,
        )
    except Exception:
        pass



def _record_working_context_turn(task_id: str) -> None:
    """Stream 2 (CONTRACTS4 §2): record one finished turn into the
    chat's working context. Best-effort and silent: a recording
    failure must never break the task record that was just
    persisted. Only what the turn proves is recorded (a watch marker
    in the reply, URLs in a completed reply, a sanitised query
    phrase) — see working_context.note_completed_turn. 2.15: gated on
    zero retention like _persist_task_record — a zero-retention turn
    records nothing. (Bare-name redaction is DEFERRED as a documented
    decision: names are out of scope for persisted blobs.)"""
    try:
        from .zero_retention import checkpoints_allowed

        if not checkpoints_allowed():
            return
    except Exception:
        pass
    try:
        record = real_hub.tasks.get(task_id)
        if record is None or not getattr(record, "chat_id", None):
            return
        from .working_context import (
            load_working_context,
            note_completed_turn,
            save_working_context,
        )

        ctx = load_working_context(record.chat_id)
        note_completed_turn(
            ctx,
            instruction=record.instruction or "",
            message=record.message or "",
            state=record.state or "",
        )
        save_working_context(ctx)
    except Exception:
        pass


async def run_task(task_id: str) -> None:
    """Production entrypoint — wires real hub, real planner, live observation.

    Stream D (RC-LIVE-05): the durable task record is persisted on
    exit, whatever the outcome — see :func:`_persist_task_record`.
    The wrapper keeps the public name (tests and main._run_task_later
    monkeypatch/call ``run_task``); the body lives in
    :func:`_run_task_impl`, including the recursive compound-part
    calls, which therefore persist each part too.
    """
    try:
        await _run_task_impl(task_id)
    finally:
        _persist_task_record(task_id)
        # Stream 2: the turn's outcome feeds the chat's working
        # context (entities / watches / results) for the next turn's
        # deictic resolution.
        _record_working_context_turn(task_id)


def _memory_fast_path_blocked_by_directive(
    instruction: str, history: list[dict[str, Any]] | None = None,
) -> bool:
    """True when the memory-first fast path must NOT answer this turn.

    Stream D1 (live 2026-12-03): the fast path answers from memory
    whenever ``recall_fast_path`` matches a known site/topic — and it
    matches on the entry's tokens alone, so ANY mention of a known
    site hijacks the turn. "Alert me when the Logitech MX Master 3S
    on Flipkart drops below 9500" was answered with the stored
    Flipkart description ("Flipkart — flipkart.com, Indian
    e-commerce marketplace") and completed in 2.1 s with NO watch
    created, because ``classify_intent`` (deterministic) calls a
    monitor directive NON_BROWSER and the old guard only excluded
    ``remind`` directives. A monitoring directive — and a reminder —
    must reach its own handler, never complete as a site answer.
    Bare site asks ("What is Flipkart?") and one-off price checks
    ("Check the price of … on Flipkart") are NOT blocked here: the
    memory answer is the designed behaviour for those, and the
    later monitor branch would not claim them anyway.
    """
    text = instruction or ""
    if re.search(r"\bremind\b", text, re.IGNORECASE):
        return True
    try:
        from .continuous_monitoring_companion import (
            is_continuous_monitoring_directive,
        )

        if is_continuous_monitoring_directive(text, history=history):
            return True
    except Exception:
        pass
    return False


async def _memory_fast_path(record: Any, initial_memory: dict[str, Any],
                          chat_id: Optional[str], task_id: str) -> bool:
    """Stream F: memory-first fast path, extracted so the branches are
    unit-testable. Consults agent memory BEFORE the planner /
    research / browser. Returns True when the turn is completed from
    memory (the caller returns); False when execution must continue
    (no result, a stale price, a procedure head start, or any memory
    failure). Completion mirrors the greeting fast path: route
    labelled via agent_memory, 0 planner calls, state completed,
    message persisted with evidence agent_memory. A stale price is
    SHOWN (persisted to the chat) but never served as current. A
    learned procedure is only a head start — stashed into
    initial_memory for the planner, never auto-executed."""
    try:
        from .agent_memory import recall_fast_path

        _mem_result = recall_fast_path(record.instruction)
    except Exception:
        return False
    if _mem_result is None:
        return False
    _mem_kind = _mem_result.get("kind")
    if _mem_kind == "price_stale":
        # Shown, not completed: the user sees the last-seen price
        # and that it is stale, then the live check below answers
        # with a current price.
        if chat_id:
            try:
                _persist_agent_message(
                    chat_id, _mem_result.get("answer") or "",
                    evidence="agent_memory", task_id=task_id,
                )
            except Exception:
                pass
        return False
    if _mem_kind == "procedure":
        # Head start only: the planner still runs, verifies each
        # step, and the confirmation gate still applies.
        initial_memory["agent_memory_procedure"] = {
            "key": _mem_result.get("key"),
            "site": _mem_result.get("site"),
            "steps": _mem_result.get("steps") or [],
            "params": _mem_result.get("params") or [],
            "source": _mem_result.get("source"),
            "confidence": _mem_result.get("confidence"),
        }
        return False
    # site / topic / price (fresh) / episode: answered from memory,
    # 0 planner calls, 0 browser calls.
    _answer = _mem_result.get("answer") or ""
    if _mem_kind == "topic":
        # Stream F gap (live 2026-12-03): the topic result carries a
        # diagram spec, but this path returned the explanation text
        # only — "explain recursion with a diagram" completed with no
        # diagram artifact. Render the stored topic (explanation +
        # facts + Mermaid diagram) through the existing research
        # renderer and register it like a research deliverable, so
        # the chat artifacts list and the download/preview links
        # work. A render failure never fails the turn: the text
        # answer is still correct on its own.
        _diagram = _mem_result.get("diagram") or {}
        if _diagram.get("mermaid"):
            try:
                import re as _re
                from pathlib import Path as _Path

                from .agent_memory import render_topic_artifact

                _slug = _re.sub(
                    r"[^a-zA-Z0-9_\-]",
                    "_",
                    str(_mem_result.get("key") or "topic").strip(),
                )[:40] or "topic"
                _arts_dir = (
                    _Path(__file__).resolve().parents[1] / "data" / "artifacts" / task_id
                )
                _arts_dir.mkdir(parents=True, exist_ok=True)
                _out = _arts_dir / f"{_slug}_diagram.md"
                _entry = {
                    "key": _mem_result.get("key"),
                    "title": _mem_result.get("key"),
                    "explanation": _mem_result.get("explanation") or _answer,
                    "facts": list(_mem_result.get("facts") or []),
                    "diagram": dict(_diagram),
                    "source": _mem_result.get("source"),
                    "confidence": _mem_result.get("confidence"),
                }
                render_topic_artifact(_entry, str(_out), "markdown")
                _out_text = _out.read_text(errors="replace") if _out.exists() else ""
                if _out.exists() and _out.stat().st_size > 0 and "mermaid" in _out_text:
                    from . import db as _db

                    _db.save_artifact(
                        {
                            "artifact_id": f"art_{task_id}_memory_diagram",
                            "task_id": task_id,
                            "conversation_id": chat_id or "default",
                            "filename": _out.name,
                            "filepath": str(_out),
                            "file_format": "markdown",
                            "mime_type": "text/markdown; charset=utf-8",
                            "file_size_bytes": _out.stat().st_size,
                            "title": f"{_mem_result.get('key')} — diagram (from agent memory)",
                            "summary": (
                                "Topic explanation + diagram, rendered from stored "
                                "agent memory — no live research run."
                            ),
                            "metadata": {
                                "served_from": "agent_memory",
                                "source": _mem_result.get("source"),
                                "confidence": _mem_result.get("confidence"),
                                "kind": "topic_diagram",
                            },
                        }
                    )
                    _kb = _out.stat().st_size / 1024.0
                    _answer = (
                        f"{_answer}\n\n📄 **Diagram:** [{_out.name}] "
                        f"(Markdown, {_kb:.1f} KB). Available for download."
                    )
            except Exception:
                pass
    record.route = {"via": "agent_memory", "path": "fast",
                    "deterministic": True, "planner_calls": 0}
    record.steps_done = 1
    record.state = "completed"
    record.message = _answer
    await real_hub.broadcast_progress(record)
    if chat_id:
        try:
            _persist_agent_message(chat_id, record.message, evidence="agent_memory", task_id=task_id)
        except Exception:
            pass
    return True


async def _run_task_impl(task_id: str) -> None:
    """Production entrypoint — wires real hub, real planner, live observation."""
    record: TaskRecord = real_hub.tasks[task_id]
    chat_id = record.chat_id
    # B10/M3: stamp the intent defaults FIRST. Four early returns below
    # (pending ask-user answer, fired-reminder receipt, compound
    # completion, ask-user cancel/timeout/refusal) return before the
    # classification at :5695 ever runs, and the durable record
    # (task_records.intent, checkpoints, long-memory verified-run
    # checks) otherwise reads intent=None / raises AttributeError on
    # is_browser_task. The default is NON_BROWSER / False — every one
    # of those paths is a non-browser delivery — and the compound
    # branch overwrites intent with COMPOUND while classification
    # overwrites both fields below, so no later branch can observe a
    # stale default. Returns after :5695 are already covered by the
    # classification assignment (audited: every return in this
    # function after that line runs with both fields set).
    record.intent = "NON_BROWSER"
    record.is_browser_task = False
    # Stream D: a chat message sent while another task in this chat is
    # awaiting_input IS the answer to its pending question. Deliver it
    # and return — no new task is started for the answer itself.
    if await _deliver_pending_ask_user_answer(record):
        return

    # Stream D (DEMO2 §11d): a fired reminder job carries a marker
    # instruction — deliver it as a notification receipt, never as a
    # fresh conversational task (which would re-ask for the time and
    # time out after 300 s with no chat to answer in).
    if (record.instruction or "").startswith(REMINDER_JOB_PREFIX):
        await _fire_scheduled_reminder(record)
        return

    latest_cp: Optional[dict[str, Any]] = None

    initial_memory: dict[str, Any] = {}
    try:
        from . import db
        db.init_db()
        user_prefs = db.get_user_preferences()
        if user_prefs:
            initial_memory["user_preferences"] = user_prefs
        from .memory import SemanticMemory
        facts = SemanticMemory().recall()
        if facts:
            # Stream D (R4-4): label the store on every fact, so the
            # planner prompt's working-memory dump carries provenance
            # instead of unlabelled text.
            initial_memory["semantic_facts"] = [
                {"category": f["category"], "key": f["fact_key"], "value": f["fact_value"],
                 "provenance": "semantic store — operator-stated"}
                for f in facts
            ]
    except Exception:
        pass

    # Task 9: long-term memory recall. Facts/skills come from the
    # operator only (user-stated or confirmed task outcomes); file
    # summaries are attached for this task's files. The planner sees
    # the recall block in build_prompt — never whole files.
    try:
        from .long_memory import recall_for_prompt

        initial_memory["long_memory"] = recall_for_prompt(record.instruction, task_id=task_id)
    except Exception:
        pass

    # REVIEW (Task 9 audit): the checkpoint must carry the background
    # flag so a task restored after a restart (main._require) keeps it.
    initial_memory["background"] = record.background

    # Task 9: resume from a checkpoint. A task restored from SQLite
    # (main._require) was interrupted by a restart; its checkpoint
    # carries the history and working memory, so the loop continues
    # from where it stopped instead of starting over. A fresh task
    # has no checkpoint for its id, so this is a no-op for new runs.
    try:
        from . import db

        cp = db.get_task_checkpoint(task_id)
        if cp and cp.get("history"):
            initial_memory["prior_checkpoint_history"] = cp["history"]
            for _k, _v in (cp.get("working_memory") or {}).items():
                initial_memory.setdefault(_k, _v)
            if (cp.get("working_memory") or {}).get("long_horizon"):
                record.long_horizon = True
    except Exception:
        pass

    if chat_id:
        try:
            from . import db
            raw_msgs = db.get_recent_messages(chat_id, limit=6)
            if raw_msgs:
                initial_memory["conversation_history"] = [
                    {"role": m["role"], "content": m["content"]} for m in raw_msgs
                ]
            # Stream 2 (CONTRACTS4 §2): conversational working context
            # for this chat — entities discussed, watches active here.
            # Only the MODEL-SAFE view is attached: at most the last 2
            # entity labels + active watch labels. Full history and
            # sensitive fields never reach the planner prompt (the
            # prompt dumps the rest of working_memory as JSON, so the
            # full WorkingContext must never be stored here). This is
            # working state, not persistent memory: it never touches
            # user_semantic_facts / long_memory_facts.
            try:
                from .working_context import load_working_context

                _wc = load_working_context(chat_id)
                initial_memory["working_context"] = _wc.model_view()
            except Exception:
                initial_memory["working_context"] = {"entity_labels": [], "active_watch_labels": []}
            chat_mem = db.get_chat_memory(chat_id)
            if chat_mem:
                initial_memory["session_memory"] = chat_mem
                for k in ("research_topic", "requested_format", "deliverable_type", "extracted_price", "target_item"):
                    if k in chat_mem and k not in initial_memory:
                        initial_memory[k] = chat_mem[k]

            latest_cp = db.get_latest_checkpoint_for_chat(chat_id)

            if not getattr(record, "compound_part", False):
                db.add_message(chat_id, "user", record.instruction, task_id=task_id)

                chat_info = db.get_chat(chat_id)
                if chat_info and chat_info.get("title") in ("New Mission", "New Chat", ""):
                    trunc_title = record.instruction[:36].strip()
                    if len(record.instruction) > 36:
                        trunc_title += "..."
                    db.update_chat_title(chat_id, trunc_title)
        except Exception:
            pass

    # A whole-instruction schedule ("In 1 minute, research ...") must
    # NOT be split into compound parts: the split regex cuts at
    # ", research", leaving a bare "In 1 minute" part that "completes"
    # without creating any job while the research part runs immediately
    # instead of being scheduled (seen live 2026-11-27: Phase C
    # created no job and the research ran at once). If the full
    # instruction parses as a schedule, skip splitting and let the
    # single-task schedule path create the job.
    _whole_schedule = None
    try:
        from .intent_router import detect_schedule_intent as _detect_schedule

        _whole_schedule = _detect_schedule(record.instruction)
    except Exception:
        _whole_schedule = None

    # Compound instructions: run each clause as its own mission, in
    # order, threading earlier parts' results into later ones ("it" =
    # the research summary, "him" = the last named recipient, "the
    # link" = a URL an earlier part produced). A part that fails does
    # NOT cancel the rest; a part whose dependency failed is skipped
    # with an honest reason instead of sending garbage. The final
    # message names every part's outcome, and the mission is
    # "completed" only when every part completed — a partial run is
    # "failed" with the completed parts listed, never silently
    # "completed". Single instructions never reach this branch.
    # Live 2026-11-19: "research about black holes and send it to
    # prateek in whatsapp, also ask a random question to him, and
    # then open amazon and send redmi phone link to prateek" ran 25
    # steps, delivered nothing, and reported the research as
    # incomplete while the WhatsApp/Amazon halves vanished.
    if not getattr(record, "compound_part", False):
        from .intent_router import (
            has_unresolved_reference,
            split_compound_instruction,
            thread_compound_context,
            update_compound_context,
        )

        _parts = split_compound_instruction(record.instruction)
        if len(_parts) > 1 and _whole_schedule is None:
            record.intent = "COMPOUND"
            _ctx: dict[str, Any] = {}
            _outcomes: list[tuple[str, str, str]] = []
            _any_failed = False
            for _i, _part in enumerate(_parts):
                if record.cancelled:
                    # Fold the skipped part's text into the context
                    # anyway: the recipient/channel come from the
                    # instruction, not from an outcome, so a later
                    # part can still inherit them (review #4, S6 —
                    # without this, a skipped WhatsApp send left the
                    # following question part unthreaded and it
                    # "completed" as a chat greeting, sending nothing).
                    _ctx = update_compound_context(_ctx, _part, ("", "skipped", "not run: the mission was cancelled"))
                    _outcomes.append((_part, "skipped", "not run: the mission was cancelled"))
                    _any_failed = True
                    continue
                if _any_failed and has_unresolved_reference(_part, _ctx):
                    _ctx = update_compound_context(_ctx, _part, ("", "skipped", "not run: it depends on an earlier part that failed"))
                    _outcomes.append((_part, "skipped", "not run: it depends on an earlier part that failed"))
                    _any_failed = True
                    continue
                _threaded = thread_compound_context(_part, _ctx)
                _sub_id = f"{task_id}__part{_i + 1}"
                _sub = TaskRecord(
                    task_id=_sub_id,
                    instruction=_threaded,
                    chat_id=chat_id,
                    compound_part=True,
                    parent_task_id=task_id,
                    allowed_domains=record.allowed_domains,
                    background=record.background,
                )
                real_hub.tasks[_sub_id] = _sub
                try:
                    await run_task(_sub_id)
                except Exception as _exc:  # a part must never kill the rest
                    _sub.state = "failed"
                    _sub.message = f"Part failed with an internal error: {_exc}"
                _outcomes.append((_part, _sub.state, _sub.message or ""))
                record.steps_done += _sub.steps_done
                if _sub.state != "completed":
                    _any_failed = True
                _ctx = update_compound_context(_ctx, _part, (_sub.intent, _sub.state, _sub.message or ""))
            _lines = []
            for _n, (_part, _state, _msg) in enumerate(_outcomes, start=1):
                _first = (_msg.strip().splitlines() or [""])[0][:200]
                _lines.append(f"Part {_n} ({_part}): {_state}" + (f" — {_first}" if _first else ""))
            record.state = "completed" if not _any_failed else "failed"
            record.message = (
                f"Done in {len(_outcomes)} parts"
                + (" — all parts completed." if not _any_failed else " — some parts did not complete:")
                + "\n" + "\n".join(_lines)
            )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="compound", task_id=task_id)
                except Exception:
                    pass
            return

    # 1. Intent Classification Stage (P5.2 & Operation Disambiguation)
    from .intent_router import classify_intent, TaskIntent, ResearchOperationType
    from .session_manager import session_manager

    active_session = None
    if chat_id:
        active_session = session_manager.get_active_session_for_chat(chat_id)

    latest_pkg_record = None
    if chat_id:
        try:
            from . import db
            latest_pkg_record = db.get_latest_package_for_chat(chat_id)
        except Exception:
            pass

    # Stream D: freshness verdict for the same-conversation package
    # (R4-6, partial — reuse itself is the existing EXPORT/RESUME
    # path; this only records whether that reuse is fresh or needs
    # re-verification, and the RESUME branch below says so).
    try:
        from .fast_path import package_freshness

        initial_memory["research_package_freshness"] = package_freshness(latest_pkg_record)
    except Exception:
        pass

    intent_context = {
        "active_session": active_session,
        # Stream 1 (CONTRACTS5): the task id rides in the context so
        # the objective builder can tag its DETERMINISTIC_ROUTE /
        # SEMANTIC_CLASSIFY log lines with it.
        "task_id": task_id,
        # fixC M8: the classifier needs to know whether a live browser
        # exists before routing a latest-release question to it — the
        # question form is only a browser task when the extension is
        # actually connected (intent_router step 9c).
        "extension_connected": bool(real_hub.extension_sockets),
        "conversation_history": initial_memory.get("conversation_history", []),
        # Stream 2 (CONTRACTS4 §2): model-safe working-context view
        # (last 2 entity labels + active watch labels) so intent
        # classification and follow-up handling can resolve "this" /
        # "that watch" without the full history.
        "working_context": initial_memory.get("working_context", {}),
        "session_memory": initial_memory.get("session_memory", {}),
        "is_research": bool(initial_memory.get("is_research") or (initial_memory.get("session_memory", {}).get("research_topic")) or latest_pkg_record),
        "requested_format": initial_memory.get("requested_format"),
        "deliverable_type": initial_memory.get("deliverable_type"),
        "research_topic": initial_memory.get("research_topic") or (latest_pkg_record.get("topic_title") if latest_pkg_record else None),
        "research_knowledge_package": latest_pkg_record.get("data") if latest_pkg_record else (latest_cp.get("working_memory", {}).get("research_knowledge_package") if latest_cp else None),
        "research_package_status": latest_pkg_record.get("status") if latest_pkg_record else None,
        "latest_checkpoint": latest_cp,
    }

    # Stream F (live 2026-12-03): memory-first means memory BEFORE
    # the planner. The semantic classifier below is a model call and
    # it is nondeterministic: the same "LeetCode" classified
    # conversational once and simple_search the next time, routing
    # the repeat into a blocked research path instead of memory (and
    # costing a 2.6 s model call for a 0-call answer). Consult memory
    # first on the deterministic route only: classify_intent with no
    # semantic classifier already separates bare site/topic asks
    # (non-browser) from navigation directives ("open LeetCode" is a
    # browser task), so a memory hit here can never hijack a browser
    # task. A miss — or a procedure/stale-price head start, which
    # returns False — falls through to the normal semantic
    # classification below unchanged.
    try:
        _det_classification = classify_intent(
            record.instruction,
            context=intent_context,
            semantic_classifier=None,
        )
        # Narrow guard: a reminder, or a monitoring directive, that
        # merely *mentions* a known site ("remind me to check
        # LeetCode", "alert me when the MX Master 3S on Flipkart
        # drops below 9500") must reach its own handler, not
        # complete as a site answer — recall matches on the entry's
        # tokens alone, so any mention of a known site would
        # otherwise hijack the directive (Stream D1: the Flipkart
        # watch ask was answered with the stored Flipkart
        # description and no watch was created). See
        # _memory_fast_path_blocked_by_directive.
        # The in-place fast path below was REMOVED (it double-
        # delivered the stale-price note); this pre-classify call
        # is the only fast-path consultation now.
        _is_directive = _memory_fast_path_blocked_by_directive(
            record.instruction,
            history=initial_memory.get("conversation_history", []),
        )
        if not _det_classification.is_browser and not _is_directive:
            if await _memory_fast_path(record, initial_memory, chat_id, task_id):
                # The fast path completes the turn before the semantic
                # classification below ever runs, so record.intent
                # would stay None — but the deterministic route already
                # proved this turn non-browser, so stamp it here
                # (test_intent_and_sessions asserts NON_BROWSER on
                # memory-served conversational turns). Same for
                # is_browser_task: it is only assigned after the
                # semantic classification (line ~5652), so a
                # memory-served turn left it unset entirely and the
                # test raised AttributeError.
                record.intent = "NON_BROWSER"
                record.is_browser_task = False
                return
    except Exception:
        pass

    # Stream 1 (CONTRACTS5): the production semantic classifier — a
    # provider-backed callable the objective builder consults ONLY for
    # ambiguous/compound instructions. Built per task so the log lines
    # carry this task_id; the provider itself is resolved lazily at
    # call time, so no model call happens here.
    from .semantic_classifier import make_semantic_classifier

    classification = classify_intent(
        record.instruction,
        context=intent_context,
        semantic_classifier=make_semantic_classifier(task_id=task_id),
    )
    # Stream B (CONTRACTS6): the semantic objective CONTROLS dispatch.
    # resolve_dispatch reconciles the legacy keyword intent with the
    # structured objective and returns the effective task type; the
    # DISPATCH_DECISION line is the audit record of the choice taken
    # here. When the semantic classifier was consulted and produced
    # nothing usable while the legacy intent would run a browser /
    # research workflow, the turn asks the operator what they meant
    # (awaiting_input) instead of running a workflow on a guess —
    # at most one clarification round, then the clarified text is
    # re-classified once; a second failure falls through to the
    # conversational path below instead of blocking forever.
    from .intent_router import (
        fallback_second_failure,
        log_dispatch_decision,
        resolve_dispatch,
    )

    _dispatch = resolve_dispatch(
        classification,
        task_id=task_id,
        # Compound sub-tasks run autonomously inside the parent
        # mission: nobody is there to answer a clarification
        # question, so a failed semantic call must not park the part
        # (and its parent) in the ask gate for 300 s — it falls
        # through to legacy dispatch, which fails honestly
        # downstream.
        allow_ask=not getattr(record, "compound_part", False),
    )
    if _dispatch.await_input:
        log_dispatch_decision(task_id, _dispatch)
        _clarify_q = (
            f"I couldn't work out what you meant by {record.instruction!r} — "
            "the automatic check didn't return a clear answer. "
            "What should I do with it?"
        )
        _save_checkpoint_defensive(
            task_id, chat_id, None, 0, "",
            [{"role": "user", "content": record.instruction}],
            {**initial_memory, "pending_ask_user": {"question": _clarify_q, "kind": "preference"}},
        )
        _outcome, _answer = await _AskUserGate(record).ask(
            question=_clarify_q, kind="preference"
        )
        if _outcome == "answer" and _answer:
            initial_memory.setdefault("ask_user_answers", []).append(
                {"question": _clarify_q, "answer": _answer}
            )
            record.instruction = (
                f"{record.instruction}\n"
                f"[Operator's answer to '{_clarify_q}': {_answer}]"
            )
            record.message = "Thinking..."
            await real_hub.broadcast_progress(record)
            classification = classify_intent(
                record.instruction,
                context=intent_context,
                semantic_classifier=make_semantic_classifier(task_id=task_id),
            )
            _dispatch = resolve_dispatch(classification, task_id=task_id)
            if _dispatch.await_input:
                # Second failure: do not ask again. The clarified
                # text goes to the conversational path below, which
                # answers from it instead of running a guessed
                # workflow. fallback_second_failure keeps overridden
                # True so the dispatch site below applies
                # effective_intent (NON_BROWSER) — otherwise the
                # task would silently dispatch on the legacy browser
                # guess while the log says non-browser.
                _dispatch = fallback_second_failure(_dispatch)
        else:
            if _outcome == "cancel":
                record.state = "cancelled"
                record.message = "Cancelled — you didn't answer the question, so I stopped."
            elif _outcome == "timeout":
                record.state = "failed"
                record.message = (
                    "ASK_USER_TIMEOUT: no answer within 300 seconds — "
                    "I stopped instead of guessing."
                )
            else:  # refused-sensitive
                record.state = "failed"
                record.message = (
                    "I need that detail to proceed, but I can't ask for it in chat — "
                    "passwords, codes and card details go through takeover in your browser only."
                )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(
                        chat_id, record.message,
                        evidence="ask_user_cancelled" if _outcome == "cancel" else "failed",
                        task_id=task_id,
                    )
                except Exception:
                    pass
            return
    if _dispatch.overridden:
        # The semantic objective overruled the legacy keyword intent:
        # downstream branches (NON_BROWSER chain, RESEARCH_TASK
        # intercept, browser gate) all read classification.intent /
        # is_browser, so the override has to land here, not in a
        # side channel.
        classification.intent = _dispatch.effective_intent
    record.intent = classification.intent.value
    record.is_browser_task = classification.is_browser
    log_dispatch_decision(task_id, _dispatch)
    initial_memory["dispatch"] = {
        "source": _dispatch.source,
        "objective_type": _dispatch.objective_type,
        "legacy_intent": _dispatch.legacy_intent,
        "overridden": _dispatch.overridden,
        "is_browser": _dispatch.is_browser,
    }

    # Stream 1 (CONTRACTS4 §1): the structured objective rides in
    # working memory so every downstream consumer — the NON_BROWSER
    # dispatch chain below, the browser loop, and the completion
    # verifier call site — reads the SAME routing decision instead
    # of re-matching keywords in the raw text. The verifier itself
    # (Stream 3's module) consumes ``working_memory["objective"]``.
    if classification.objective is not None:
        try:
            initial_memory["objective"] = classification.objective.to_dict()
        except Exception:
            pass

    # -- Task 14: connector auto-routing --------------------------------
    # A Gmail / Calendar / Drive read (or a gated write) goes to the
    # native API connector instead of driving the web UI — but only
    # when the instruction is not a research operation (export /
    # resume / refine / new research own those) and not ambiguous.
    # The runner fails honestly when the connector is not configured;
    # it never silently falls back to the browser. Reads answer
    # directly (the planner never sees connector data); writes go
    # through the confirmation gate inside the runner.
    if classification.operation_type not in {
        ResearchOperationType.EXPORT_EXISTING_PACKAGE,
        ResearchOperationType.RESUME_EXISTING_MISSION,
        ResearchOperationType.REFINE_EXISTING_RESEARCH,
        ResearchOperationType.NEW_RESEARCH,
    } and not classification.is_ambiguous:
        try:
            from .connector_router import route_instruction
            from .connector_runner import run_connector_route

            _route = route_instruction(record.instruction)
        except Exception:
            _route = None
        if _route is not None:
            record.route = _route.to_dict()
            initial_memory["route"] = record.route
            record.state = "running"
            record.message = f"Routing {_route.label}…"
            await real_hub.broadcast_progress(record)
            # Coordinator integration (Stream B, S3-R2): the connector
            # outcome is ALSO appended to working memory as a sanitised
            # <tool_result> observation, so the planner and any later
            # step in this task can consume the connector's data. The
            # terminal completion below is kept deliberately: the
            # conversational path would discard the connector result,
            # so full fall-through is deferred — the observation is
            # what makes the result reusable instead of a dead end.
            from .connector_runner import run_connector_route_as_observation

            _outcome, _connector_obs = await run_connector_route_as_observation(
                _route,
                task_id=task_id,
                instruction=record.instruction,
                record=record,
                working_memory=initial_memory,
            )
            # The runner's ok flag IS the outcome — no completion
            # verifier here. The verifier's navigation rule requires a
            # browser observation of a destination, which a connector
            # answer legitimately has none of ("No emails matched" is a
            # completed answer, not an incomplete navigation).
            record.steps_done = 1
            record.state = "completed" if _outcome.ok else "failed"
            record.message = _outcome.message
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(
                        chat_id, record.message,
                        evidence="connector" if _outcome.ok else "failed",
                        task_id=task_id,
                    )
                except Exception:
                    pass
            return

    # -- Stream C: job-discovery NL intercept ---------------------------
    # A resume + jobs + spreadsheet ask classifies RESEARCH_TASK (a
    # browser task) and would die at the extension gate / burn the
    # planner loop fetching listing pages one by one (Demo 2: refused
    # click, then the 360 s timeout, no XLSX). It is intercepted here
    # — before the browser gate — and runs the EXISTING deterministic
    # job-discovery pipeline (fetch -> rank -> verify every URL ->
    # XLSX -> monitoring mission) in a worker thread, bounded to
    # ~300 s. No browser, no clicks, no planner fetch loop.
    try:
        from .research.job_discovery import (
            handle_job_discovery_instruction,
            is_job_discovery_instruction,
        )

        _is_job = is_job_discovery_instruction(record.instruction)
    except Exception:
        _is_job = False
    if _is_job:
        record.state = "running"
        record.message = "Analysing your resume and searching public listings…"
        await real_hub.broadcast_progress(record)
        _job_failed = False
        try:
            _job_answer = await asyncio.to_thread(
                handle_job_discovery_instruction,
                record.instruction,
                file_token=getattr(record, "file_token", None),
                chat_id=chat_id,
                task_id=task_id,
            )
        except Exception as exc:
            _job_failed = True
            _job_answer = (
                "The job discovery run failed with an internal error: "
                f"{exc}. No spreadsheet was created and no monitor was set up."
            )
        record.steps_done = 1
        # Phase 2.3 (S3-F3): the state must say whether the run
        # produced its outcome. The handler returns a plain string
        # (its signature is pinned by tests), so the caller reads
        # the handler's own stable failure strings: "Nothing was
        # searched" means a resume precondition was missing
        # (blocked); "No spreadsheet, no monitor" means the run
        # produced no outcome (failed); a raised exception is
        # failed. Only a run reporting a spreadsheet/monitor is
        # "completed".
        if _job_failed or "No spreadsheet, no monitor" in _job_answer:
            record.state = "failed"
        elif "Nothing was searched" in _job_answer:
            record.state = "blocked"
        else:
            record.state = "completed"
        record.message = _job_answer
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, record.message, evidence="job_discovery", task_id=task_id)
            except Exception:
                pass
        return

    # -----------------------------------------------------------------------
    # Explicit Operation Dispatch:
    # 1. EXPORT_EXISTING_PACKAGE: Deliverable-only execution (Zero browser ops)
    # 2. RESUME_EXISTING_MISSION: Continue/resume pending research or export
    # 3. REFINE_EXISTING_RESEARCH: Refine existing package preserving evidence
    # 4. NEW_RESEARCH: Fresh isolated research mission
    # -----------------------------------------------------------------------

    # Email turns are never research operations. A pronoun follow-up
    # ("change it to 5 mins") in a chat whose last assistant message
    # is a long summary was classified EXPORT_EXISTING_PACKAGE, and
    # the turn died with "Failed to generate artifact in PDF format"
    # while the email task never changed (live 2026-12-03). The
    # chat-update predicate is only applied when an email mission is
    # actually active in this chat, so a bare "resume" in a research
    # chat still resumes research.
    from .email_intelligence.companion_queries import is_email_companion_query
    from .email_intelligence.mission_setup import (
        get_active_email_mission,
        get_email_mission_for_chat,
        is_email_interval_change_instruction,
        is_email_mission_control_instruction,
        is_email_mission_setup_instruction,
    )
    from .email_intelligence.sync_engine import is_email_mission_chat_update

    _is_email_turn = (
        is_email_mission_setup_instruction(record.instruction)
        or is_email_mission_control_instruction(record.instruction)
        or is_email_interval_change_instruction(record.instruction)
        or is_email_companion_query(record.instruction)
        or (
            is_email_mission_chat_update(record.instruction)
            # Active OR paused: a paused mission still owns its
            # "resume" — with active-only, "resume" was swallowed by
            # the research RESUME dispatch ("no mission to continue")
            # before the chat-update branch ever ran (pytest
            # test_run_task_stop_then_resume_email_mission).
            and get_email_mission_for_chat(chat_id) is not None
        )
    )

    # A0. Monitoring exports (3.4): history / run reports. Zero
    # browser ops — the builders read stored monitoring data and
    # publish through the versioned artifact step. Runs BEFORE the
    # research export branch (A): a monitoring-history ask would
    # otherwise be compiled as a research deliverable and fail with
    # "no prior research findings". Ids come from the objective's
    # entities (the router and the objective share one matcher); a
    # history ask with no mission id resolves to the chat's only
    # mission, and asks for the id when the chat has none (or more
    # than one).
    if classification.operation_type in {
        ResearchOperationType.EXPORT_MONITORING_HISTORY,
        ResearchOperationType.EXPORT_SCHEDULED_RUN,
    } and not _is_email_turn:
        from .intent_router import detect_monitoring_export
        from .monitoring_export import (
            ExportNotFoundError,
            HistoryTooLargeError,
            export_monitoring_history,
            export_scheduled_run,
        )

        _exp_entities: dict[str, Any] = dict(
            getattr(classification.objective, "entities", None) or {}
        )
        _detected = detect_monitoring_export(record.instruction)
        if _detected is not None:
            for _k, _v in _detected[1].items():
                _exp_entities.setdefault(_k, _v)
        _is_history = (
            classification.operation_type
            == ResearchOperationType.EXPORT_MONITORING_HISTORY
        )
        _fmt = (
            (classification.requested_format or _exp_entities.get("format") or "")
            .lower()
            .strip(" .")
        )
        if _is_history and not _fmt:
            _fmt = "xlsx"
        if not _is_history and not _fmt:
            _fmt = "md"
        _export_session_id = f"sess_export_{task_id}"
        _blocked_message: Optional[str] = None
        _mission_id = _exp_entities.get("mission_id")
        _job_id = _exp_entities.get("job_id")
        _run_id = _exp_entities.get("run_id")
        if _is_history and not _mission_id and chat_id:
            try:
                from . import db as _exp_db

                with _exp_db.get_connection() as _conn:
                    _chat_missions = _conn.execute(
                        "SELECT id FROM monitoring_missions"
                        " WHERE conversation_id = ?",
                        (chat_id,),
                    ).fetchall()
                if len(_chat_missions) == 1:
                    _mission_id = _chat_missions[0]["id"]
            except Exception:
                pass
        if _is_history and not _mission_id:
            _blocked_message = (
                "Which monitoring mission should I export? Please name "
                "its mission id (or export the history from the watch "
                "card) — this chat has no single mission to export."
            )
        elif not _is_history and not _run_id:
            _blocked_message = (
                "Which run should I export? Please give the run id "
                "(e.g. 'export run obsrun_… of job <job id> as md')."
            )
        elif not _is_history and not _job_id:
            _blocked_message = (
                "Which scheduled job is that run from? Please give the "
                "job id (e.g. 'export run <run id> of job <job id>')."
            )
        _exported: Optional[dict[str, Any]] = None
        if _blocked_message is None:
            record.state = "running"
            record.message = "Preparing monitoring export..."
            await real_hub.broadcast_progress(record)
            try:
                if _is_history:
                    _exported = export_monitoring_history(
                        str(_mission_id), _fmt
                    )
                else:
                    _exported = export_scheduled_run(
                        str(_job_id), str(_run_id), _fmt
                    )
            except HistoryTooLargeError as exc:
                _blocked_message = str(exc)
            except ExportNotFoundError as exc:
                _blocked_message = str(exc) + " — check the id and try again."
            except ValueError as exc:
                _blocked_message = str(exc)
        if _exported is not None and Path(_exported["filepath"]).exists() and _exported["file_size_bytes"] > 0:
            record.steps_done = 1
            record.state = "completed"
            _fn = _exported["filename"]
            _fmt_upper = _exported["file_format"].upper()
            _sz_kb = _exported["file_size_bytes"] / 1024.0
            record.message = (
                f"Exported the {'monitoring history' if _is_history else 'scheduled run report'} into **{_fn}** "
                f"({_fmt_upper}, {_sz_kb:.1f} KB, version {_exported['version']}).\n\n"
                f"📄 **Deliverable Ready:** [{_fn}] ({_fmt_upper}, {_sz_kb:.1f} KB). Available for download."
            )
            _export_memory = dict(initial_memory)
            _export_memory["research_stage"] = "completed"
            _export_memory["last_deliverable"] = _fn
            _export_memory["monitoring_export"] = {
                "artifact_id": _exported["artifact_id"],
                "version": _exported["version"],
                "logical_key": _exported.get("logical_key"),
            }
            _save_checkpoint_defensive(
                task_id=task_id,
                conversation_id=chat_id,
                session_id=_export_session_id,
                steps_done=1,
                raw_url="",
                history=[{"role": "assistant", "content": record.message}],
                working_memory=_export_memory,
            )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_derived_memory(chat_id, "last_deliverable", _fn)
                    _persist_agent_message(chat_id, record.message, evidence="monitoring_exported", task_id=task_id)
                except Exception:
                    pass
            return
        record.steps_done = 1
        record.state = "blocked" if _blocked_message else "failed"
        record.message = _blocked_message or "Failed to generate the monitoring export."
        _save_checkpoint_defensive(
            task_id=task_id,
            conversation_id=chat_id,
            session_id=_export_session_id,
            steps_done=1,
            raw_url="",
            history=[{"role": "assistant", "content": record.message}],
            working_memory={"research_stage": "blocked", "error": record.message},
        )
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, record.message, evidence="conversational", task_id=task_id)
            except Exception:
                pass
        return

    # A. Deliverable-Only Execution
    if classification.operation_type == ResearchOperationType.EXPORT_EXISTING_PACKAGE and not _is_email_turn:
        export_session_id = f"sess_export_{task_id}"
        record.state = "running"
        record.message = "Preparing deliverable export..."
        await real_hub.broadcast_progress(record)

        from .research.package_resolver import resolve_target_package
        res = resolve_target_package(
            chat_id=chat_id,
            instruction=record.instruction,
            context=intent_context,
            requested_format=classification.requested_format or "pdf",
            completed_only=True,
        )
        if res.is_ambiguous:
            record.steps_done = 1
            record.state = "blocked"
            record.message = res.clarification_message
            _save_checkpoint_defensive(
                task_id=task_id,
                conversation_id=chat_id,
                session_id=export_session_id,
                steps_done=1,
                raw_url="",
                history=[{"role": "assistant", "content": record.message}],
                working_memory={"research_stage": "blocked", "clarification": res.clarification_message},
            )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="ambiguity_clarification", task_id=task_id)
                except Exception:
                    pass
            return

        if not res.package:
            record.steps_done = 1
            record.state = "blocked"
            record.message = (
                "No prior research findings or package found in this conversation to export. "
                "Please specify a topic to research first (e.g., 'Research transformer architecture and generate a PDF')."
            )
            _save_checkpoint_defensive(
                task_id=task_id,
                conversation_id=chat_id,
                session_id=export_session_id,
                steps_done=1,
                raw_url="",
                history=[{"role": "assistant", "content": record.message}],
                working_memory={"research_stage": "blocked", "error": record.message},
            )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="conversational", task_id=task_id)
                except Exception:
                    pass
            return

        pkg_data = res.package.get("data") or res.package
        from .research.models import ResearchKnowledgePackage
        pkg = ResearchKnowledgePackage.from_dict(pkg_data) if isinstance(pkg_data, dict) else pkg_data

        raw_target_fmt = (
            classification.requested_format
            or ("pptx" if classification.deliverable_type == "presentation" else ("xlsx" if classification.deliverable_type == "dataset" else "pdf"))
        ).lower().strip(" .")
        target_fmt = canonical_format_map.get(raw_target_fmt, raw_target_fmt)
        deliv_type = classification.deliverable_type or ("presentation" if target_fmt == "pptx" else "report")
        working_memory = dict(initial_memory)
        from .research.adaptive_planner import generate_adaptive_research_plan
        plan = generate_adaptive_research_plan(record.instruction, {
            "research_topic": pkg.topic.title,
            "deliverable_type": deliv_type,
            "requested_format": target_fmt,
        })
        working_memory["research_plan"] = plan.model_dump()
        pkg.metadata["research_plan"] = plan.model_dump()
        working_memory["research_knowledge_package"] = pkg.to_dict()
        working_memory["requested_format"] = target_fmt
        working_memory["deliverable_type"] = deliv_type
        working_memory["is_research"] = True
        working_memory["instruction"] = record.instruction

        primary_art = _finalize_research_artifacts(task_id, chat_id, working_memory, summary_msg=pkg.topic.findings_summary or pkg.topic.title)
        if primary_art and Path(primary_art["filepath"]).exists() and primary_art["file_size_bytes"] > 0:
            record.steps_done = 1
            record.state = "completed"
            fn = primary_art["filename"]
            fmt_upper = primary_art["file_format"].upper()
            sz_kb = primary_art["file_size_bytes"] / 1024.0
            record.message = (
                f"Successfully compiled the research findings into **{fn}** ({fmt_upper}, {sz_kb:.1f} KB).\n\n"
                f"📄 **Deliverable Ready:** [{fn}] ({fmt_upper}, {sz_kb:.1f} KB). Available for download."
            )
            working_memory["research_stage"] = "completed"
            working_memory["last_deliverable"] = fn
            _save_checkpoint_defensive(
                task_id=task_id,
                conversation_id=chat_id,
                session_id=export_session_id,
                steps_done=1,
                raw_url="",
                history=[{"role": "assistant", "content": record.message}],
                working_memory=working_memory,
            )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_derived_memory(chat_id, "last_deliverable", fn)
                    _persist_derived_memory(chat_id, "requested_format", primary_art["file_format"])
                    _persist_agent_message(chat_id, record.message, evidence="deliverable_exported", task_id=task_id)
                except Exception:
                    pass
            return
        else:
            record.state = "failed"
            record.message = f"Failed to generate artifact in {target_fmt.upper()} format."
            _save_checkpoint_defensive(
                task_id=task_id,
                conversation_id=chat_id,
                session_id=export_session_id,
                steps_done=1,
                raw_url="",
                history=[{"role": "assistant", "content": record.message}],
                working_memory={"research_stage": "failed", "error": record.message},
            )
            await real_hub.broadcast_progress(record)
            return

    # B. Continuation / Resumption Handling
    if classification.operation_type == ResearchOperationType.RESUME_EXISTING_MISSION and not _is_email_turn:
        from . import db
        # Check for interrupted in-flight checkpoint
        if latest_cp and latest_cp.get("step_index", 0) > 0 and latest_cp.get("working_memory", {}).get("research_stage") != "completed":
            initial_memory.update(latest_cp.get("working_memory", {}))
            if latest_cp.get("history"):
                initial_memory["prior_checkpoint_history"] = latest_cp["history"]
            record.message = f"Resuming interrupted research from step {latest_cp.get('step_index', 0)}..."
            await real_hub.broadcast_progress(record)
        else:
            # Check for completed package with pending export or already complete
            latest_pkg_row = db.get_latest_package_for_chat(chat_id) if chat_id else None
            if latest_pkg_row:
                topic_title = latest_pkg_row.get("topic_title", "Research")
                existing_arts = db.list_conversation_artifacts(chat_id) if chat_id else []
                raw_target_fmt = classification.requested_format or (initial_memory.get("session_memory") or {}).get("requested_format")
                if not raw_target_fmt and classification.deliverable_type == "presentation":
                    raw_target_fmt = "pptx"
                elif not raw_target_fmt and classification.deliverable_type == "dataset":
                    raw_target_fmt = "xlsx"
                target_fmt = canonical_format_map.get(raw_target_fmt.lower().strip(" ."), raw_target_fmt) if raw_target_fmt else None
                has_matching_art = any(a.get("file_format") == target_fmt for a in existing_arts) if target_fmt else bool(existing_arts)

                if target_fmt and not has_matching_art:
                    pkg_data = latest_pkg_row.get("data") or {}
                    working_mem = dict(initial_memory)
                    working_mem["research_knowledge_package"] = pkg_data
                    working_mem["requested_format"] = target_fmt
                    working_mem["deliverable_type"] = classification.deliverable_type or "report"
                    working_mem["is_research"] = True
                    primary_art = _finalize_research_artifacts(task_id, chat_id, working_mem, summary_msg=topic_title)
                    if primary_art:
                        record.steps_done = 1
                        record.state = "completed"
                        fn = primary_art["filename"]
                        fmt_upper = primary_art["file_format"].upper()
                        sz_kb = primary_art["file_size_bytes"] / 1024.0
                        record.message = (
                            f"Successfully compiled the pending deliverable for **{topic_title}** into **{fn}** ({fmt_upper}, {sz_kb:.1f} KB).\n\n"
                            f"📄 **Deliverable Ready:** [{fn}] ({fmt_upper}, {sz_kb:.1f} KB). Available for download."
                        )
                        await real_hub.broadcast_progress(record)
                        if chat_id:
                            try:
                                _persist_derived_memory(chat_id, "last_deliverable", fn)
                                _persist_agent_message(chat_id, record.message, evidence="deliverable_exported", task_id=task_id)
                            except Exception:
                                pass
                        return
                else:
                    last_deliv = (initial_memory.get("session_memory") or {}).get("last_deliverable") or (existing_arts[0]["filename"] if existing_arts else "")
                    record.steps_done = 1
                    record.state = "completed"
                    deliv_info = f" and deliverable **{last_deliv}** are" if last_deliv else " is"
                    record.message = f"The research on **{topic_title}**{deliv_info} already completed. What would you like to explore next?"
                    # Stream D (R4-6): say whether the reused package
                    # is fresh or stale — never silently reuse a stale
                    # package. Time-sensitive claims still need a
                    # re-verification run.
                    _fresh = initial_memory.get("research_package_freshness") or {}
                    if _fresh.get("stale"):
                        record.message += (
                            f"\n\nNote: this research is {_fresh.get('age_hours')}h old — "
                            "ask me to re-verify it if you need fresh sources."
                        )
                    elif _fresh.get("fresh"):
                        record.message += (
                            f"\n\nNote: reusing the stored research from this conversation "
                            f"({_fresh.get('age_hours')}h old, fresh)."
                        )
                    await real_hub.broadcast_progress(record)
                    if chat_id:
                        try:
                            _persist_agent_message(chat_id, record.message, evidence="conversational", task_id=task_id)
                        except Exception:
                            pass
                    return
            else:
                record.steps_done = 1
                record.state = "blocked"
                record.message = "There is no active or paused mission to continue in this conversation. What would you like to research?"
                await real_hub.broadcast_progress(record)
                if chat_id:
                    try:
                        _persist_agent_message(chat_id, record.message, evidence="conversational", task_id=task_id)
                    except Exception:
                        pass
                return

    # C. Refinement of Existing Research
    if classification.operation_type == ResearchOperationType.REFINE_EXISTING_RESEARCH and not _is_email_turn:
        from .research.package_resolver import resolve_target_package
        from .research.models import ResearchKnowledgePackage, ResearchSubtopic
        res = resolve_target_package(chat_id=chat_id, instruction=record.instruction, context=intent_context)
        if res.package:
            pkg_data = res.package.get("data") or res.package
            pkg = ResearchKnowledgePackage.from_dict(pkg_data) if isinstance(pkg_data, dict) else pkg_data
            refinement_focus = classification.research_topic or record.instruction
            sub_id = f"sub_{len(pkg.topic.subtopics) + 1:03d}"
            pkg.topic.subtopics.append(ResearchSubtopic(
                subtopic_id=sub_id,
                title=refinement_focus,
                queries=[f"{pkg.topic.title} {refinement_focus}"],
                status="in_progress",
            ))
            initial_memory["research_knowledge_package"] = pkg.to_dict()
            initial_memory["research_topic"] = f"{pkg.topic.title} - {refinement_focus}"
            initial_memory["is_research"] = True
            initial_memory["requested_format"] = classification.requested_format or pkg.topic.target_format
            initial_memory["deliverable_type"] = classification.deliverable_type
            if chat_id:
                try:
                    from . import db
                    db.save_research_package(pkg.to_dict(), chat_id, task_id, status="running")
                except Exception:
                    pass

    # D. New Research Mission: Isolated state, step 0, no old completion notes
    elif classification.operation_type == ResearchOperationType.NEW_RESEARCH:
        initial_memory["is_research"] = True
        initial_memory["research_topic"] = classification.research_topic or record.instruction
        norm_fmt = classification.requested_format or ("pptx" if classification.deliverable_type == "presentation" else ("xlsx" if classification.deliverable_type == "dataset" else None))
        initial_memory["requested_format"] = canonical_format_map.get(norm_fmt.lower().strip(" ."), norm_fmt) if norm_fmt else None
        initial_memory["deliverable_type"] = classification.deliverable_type
        from .research.models import ResearchKnowledgePackage, ResearchSubtopic, ResearchTopic
        from .research.adaptive_planner import generate_adaptive_research_plan

        plan = generate_adaptive_research_plan(record.instruction, {
            "research_topic": classification.research_topic or record.instruction,
            "deliverable_type": classification.deliverable_type,
            "requested_format": classification.requested_format,
        })
        initial_memory["research_plan"] = plan.model_dump()

        pkg = ResearchKnowledgePackage(
            package_id=f"pkg_{task_id}",
            topic=ResearchTopic(
                title=classification.research_topic or record.instruction,
                objective=record.instruction,
                target_format=classification.requested_format,
            ),
        )
        pkg.metadata["research_plan"] = plan.model_dump()
        for sp in plan.subtopics:
            pkg.topic.subtopics.append(ResearchSubtopic(
                subtopic_id=sp.subtopic_id,
                title=sp.title,
                queries=[sp.search_query],
            ))
        initial_memory["research_knowledge_package"] = pkg.to_dict()
        if chat_id:
            try:
                from . import db
                db.save_research_package(pkg.to_dict(), chat_id, task_id, status="running")
                db.set_chat_memory(chat_id, "research_topic", str(initial_memory["research_topic"]))
                if initial_memory.get("requested_format"):
                    db.set_chat_memory(chat_id, "requested_format", str(initial_memory["requested_format"]))
                if initial_memory.get("deliverable_type"):
                    db.set_chat_memory(chat_id, "deliverable_type", str(initial_memory["deliverable_type"]))
            except Exception:
                pass

    # 2. NON_BROWSER Intent: Conversational fast-path (Zero browser interactions)
    if not classification.is_browser:
        from .capabilities import check_supported_capability, is_capability_query, format_capability_overview
        from .completion_verifier import verify_task_completion

        # Check for explicitly unsupported system operations
        is_supp, supp_reason = check_supported_capability(record.instruction)
        if not is_supp:
            record.state = "failed"
            record.message = supp_reason or "Unsupported capability requested."
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="unsupported", task_id=task_id)
                except Exception:
                    pass
            return

        # fixC N1: a one-off timer request has no implementation behind
        # it (no timer table, no fire path) and must never reach the
        # model sink, which invents a queued one-shot check that never
        # fires. Answer the honest boundary deterministically: blocked
        # (missing capability, CONTRACTS4 §4), zero rows created. A
        # reminder ("remind me in N minutes to …") is NOT a timer —
        # it owns its own branch below and still creates a real job.
        from .capabilities import is_one_off_timer_request, TIMER_UNSUPPORTED_MESSAGE

        if is_one_off_timer_request(record.instruction):
            record.steps_done = 1
            record.state = "blocked"
            record.message = TIMER_UNSUPPORTED_MESSAGE
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="blocked", task_id=task_id)
                except Exception:
                    pass
            return

        # Stream D: deterministic fast path (Atticus T1) — a bare
        # greeting is answered with 0 planner calls and 0 provider
        # tokens. The reply is canned, so the route is labelled
        # deterministic on the record instead of presented as model
        # output.
        from .fast_path import answer_greeting, is_greeting

        if is_greeting(record.instruction):
            record.route = {"via": "fast_path", "path": "fast",
                            "deterministic": True, "planner_calls": 0}
            record.steps_done = 1
            record.state = "completed"
            record.message = answer_greeting()
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="fast_path", task_id=task_id)
                except Exception:
                    pass
            return

        # Stream F: memory-first fast path — now consulted BEFORE
        # classification (see the pre-classify call above), so it is
        # NOT repeated here. Repeating it double-delivered the stale
        # price note (live 2026-12-03: the "last seen … stale" message
        # appeared twice in the chat, once per call) and double-stashed
        # procedures. The pre-classify call already completed memory
        # turns, stashed procedure head starts, and showed stale
        # prices; reaching this line means memory did not answer.
        # NOTE (Stream B integration finding): the pre-classify call
        # is gated on the deterministic non-browser route, so a bare
        # "LeetCode" is answered from memory while "open LeetCode"
        # (browser) still navigates. That also means the procedure
        # stash has no browser-planner consumer on this path yet: see
        # the report gap.

        record.state = "running"
        record.message = "Thinking..."
        await real_hub.broadcast_progress(record)

        try:
            from .email_intelligence.mission_setup import (
                is_email_mission_setup_instruction,
                handle_email_intelligence_instruction,
                is_email_interval_change_instruction,
                handle_email_interval_change,
                is_email_mission_control_instruction,
                handle_email_mission_control,
                get_active_email_mission,
                get_email_mission_for_chat,
                parse_frequency_seconds,
            )
            from .email_intelligence.sync_engine import (
                is_email_mission_chat_update,
                update_email_mission_from_chat,
            )
            from .email_intelligence.companion_queries import is_email_companion_query
            from .connectors.calendar_companion import (
                is_calendar_query,
                handle_calendar_instruction,
                handle_compound_calendar,
            )

            from .continuous_monitoring_companion import (
                is_continuous_monitoring_directive,
                handle_continuous_monitoring_instruction,
            )
            from .memory_companion import (
                is_remember_directive,
                handle_remember_instruction,
            )
            from .email_dispatch import (
                is_email_dispatch_instruction,
                handle_email_dispatch,
            )

            is_dispatch, dispatch_recip = is_email_dispatch_instruction(record.instruction)

            # Stream D (CONTRACTS §4): NL schedule intent — "summarise
            # this daily at 8 AM" creates a real job via the existing
            # scheduler, with the job id + next run (IST) in the reply.
            from .intent_router import detect_schedule_intent

            _schedule_intent = detect_schedule_intent(record.instruction)

            # Stream D (DEMO2 §11d): a reminder with a usable time is
            # handled deterministically — the schedule branch would
            # store the bare "Remind me to call mom" as the job
            # instruction, and at fire time that instruction re-asks
            # for the time and dies on the 300 s ask-user timeout
            # with no chat to answer in. This pre-chain step only
            # PARSES (no side effect): an unparseable time fails
            # honestly here; job creation happens in the reminder
            # branch below (or after the ask-user gate, when the time
            # arrives as the answer). None means no time is present
            # yet — the gate in the else branch asks for it.
            _reminder_parsed = _parse_reminder(record.instruction)
            _reminder_failed = False
            if _reminder_parsed is not None and _reminder_parsed["time"].get("kind") == "unparseable":
                record.steps_done = 1
                record.state = "failed"
                record.message = (
                    f"I couldn't work out when to remind you "
                    f"({_reminder_parsed['time'].get('reason') or 'that time didn’t parse'}) — "
                    "try 'tomorrow 9am' or 'in 30 minutes'. No reminder was set and nothing was written to any calendar."
                )
                await real_hub.broadcast_progress(record)
                if chat_id:
                    try:
                        _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
                    except Exception:
                        pass
                return

            # Chat control for an ACTIVE email mission, handled
            # deterministically (not by the LLM): interval changes,
            # deletion receipts, pause/resume, dry-run, authorize,
            # sync-now, stop/cancel, topics. These previously fell
            # through to the LLM, which hallucinated confirmations
            # while nothing changed — or matched setup and did the
            # opposite ("pause email monitoring" re-activated it).
            # The interval change has its own branch guarded by the
            # active-mission check: a bare "check every 5 minutes"
            # with no email mission may be a product/flight/page
            # watch, so it must fall through to the monitoring
            # directive instead of silently changing the email
            # interval.
            # Stream 1 (CONTRACTS4 §1): re-resolve the objective with
            # the active-email-mission flag — a bare interval ("check
            # every 5 minutes") is ambiguous without it — and gate the
            # email-interval branch on the OBJECTIVE, not on the raw
            # interval token. The legacy predicate matches any
            # "check every N minutes" (its non-email-object guard
            # misses product brand/model nouns and percent
            # conditions), so without this gate a product watch
            # ("live monitor iPhone 17 ... check every 10 minutes")
            # silently rewrites the email polling interval whenever
            # an email mission happens to be active (Failure A).
            _active_email_mission = get_active_email_mission(chat_id)
            _branch_objective = classification.objective
            try:
                from .objective import build_objective as _build_branch_objective
                from .semantic_classifier import make_semantic_classifier

                _branch_objective = _build_branch_objective(
                    record.instruction,
                    context={
                        "conversation_history": initial_memory.get("conversation_history", []),
                        "has_active_email_mission": bool(_active_email_mission),
                        "task_id": task_id,
                    },
                    # Stream 1 (CONTRACTS5): same per-turn classifier
                    # as the 4691 classification — the per-turn cache
                    # in semantic_classifier means an ambiguous turn
                    # costs one model call, not two.
                    semantic_classifier=make_semantic_classifier(task_id=task_id),
                )
                initial_memory["objective"] = _branch_objective.to_dict()
            except Exception:
                pass
            from .intent_router import should_route_email_interval

            # Stream B: a one-off price ask is answered in THIS chat
            # from a single read — no watch, no job, no artifact.
            # handle_price_check returns None when no usable product
            # page URL is available (no link in this turn or in the
            # chat history, or only a store search page); the turn
            # then runs the normal chain below and the browser task
            # searches now, so "check the price of X" just works in
            # plain chat with or without a pasted link. Placed FIRST
            # in the chain on purpose: a price_check objective can
            # never be a monitor/schedule/email turn (the objective
            # guard excludes every watch signal), so no later branch
            # may claim it.
            _price_answer: Optional[str] = None
            if (
                _branch_objective is not None
                and _branch_objective.primary_intent == "price_check"
            ):
                from .continuous_monitoring_companion import handle_price_check

                _price_answer = await handle_price_check(
                    record.instruction,
                    chat_id=chat_id,
                    history=initial_memory.get("conversation_history", []),
                    objective=_branch_objective.to_dict(),
                )
            if _price_answer is not None:
                answer = _price_answer
            elif should_route_email_interval(
                _branch_objective, record.instruction, bool(_active_email_mission)
            ):
                answer = await handle_email_interval_change(record.instruction, chat_id=chat_id)
            elif is_email_mission_control_instruction(record.instruction):
                answer = await handle_email_mission_control(record.instruction, chat_id=chat_id)
            elif is_email_mission_setup_instruction(record.instruction) or is_email_companion_query(record.instruction):
                answer = await handle_email_intelligence_instruction(record.instruction, chat_id=chat_id)
                # Compound: the same instruction may also ask for a
                # calendar event ("...find the Microsoft interview
                # invitation, and create a calendar event for it...").
                # The email handler consumes the whole instruction, so
                # without this the calendar half vanishes silently —
                # no event, no message, nothing. Only for a mission
                # setup, not a pure companion query.
                if is_email_mission_setup_instruction(record.instruction):
                    cal_section = await handle_compound_calendar(record.instruction, chat_id=chat_id)
                    if cal_section:
                        answer = f"{answer}\n\n---\n\n{cal_section}"
            elif (
                _branch_objective is not None
                and _branch_objective.primary_intent == "monitor_inbox"
                and parse_frequency_seconds(record.instruction) is not None
            ):
                # Safety net: the semantic classifier says "monitor
                # inbox" with a stated cadence, but no deterministic
                # email regex matched this phrasing. Route to the email
                # setup handler (which answers honestly when no account
                # is connected) instead of the model sink, which
                # hallucinates a setup confirmation and creates nothing.
                # The cadence guard keeps one-off inbox queries
                # ("check my inbox now for the interview invite") off
                # this branch.
                answer = await handle_email_intelligence_instruction(record.instruction, chat_id=chat_id)
            elif is_email_mission_chat_update(record.instruction) and (
                _active_email_mission is not None
                or get_email_mission_for_chat(chat_id) is not None
            ) and (
                # Emergency fix (audit S2-F1): gate this branch on the
                # OBJECTIVE, mirroring should_route_email_interval
                # above. A self-contained turn naming a different
                # object (monitor_product etc.) must NOT land here and
                # rewrite the Gmail mission. Enter only for an email
                # objective, or for a pronoun/object-less turn (no
                # product/price/website entity in the objective and
                # no monitor verb or product/price/website token in
                # the raw text) such as "change it to 5 mins".
                (_branch_objective is not None
                 and _branch_objective.primary_intent
                 in {"configure_email_polling", "monitor_inbox"})
                or (
                    _branch_objective is not None
                    and not (_branch_objective.entities or {}).get("product")
                    and not _branch_objective.target_url
                    and not re.search(
                        r"\b(?:monitor|watch|track|price|prices|flipkart|amazon|website|webpage|product|stock)\b",
                        record.instruction, re.IGNORECASE)
                )
            ):
                # Chat-update fallback: "change it to 5 mins" /
                # "only notify, don't delete" / "stop it" / "resume"
                # update the SAME email task in place via
                # update_email_mission_from_chat. The interval/control
                # branches above only recognise their narrow phrasings
                # ("every N", "stop email monitoring"), so without this
                # the turn fell to the model sink (or, when the semantic
                # classifier said update_monitor, to the product-watch
                # handler, which has no email mission to update) — and
                # the DB stayed unchanged. Placed BEFORE the
                # objective-monitor branch on purpose: when an email
                # mission is active in THIS chat, a pronoun update
                # ("change it", "stop it") refers to it. The guard
                # accepts a PAUSED mission too, or "resume" could never
                # reach this branch (there is no active mission while
                # paused). Guarded by the mission in this chat, so a
                # bare "stop it" in a chat with no email task never
                # lands here and the monitor branches below still own it.
                _upd_target = _active_email_mission or get_email_mission_for_chat(chat_id)
                _chat_update = update_email_mission_from_chat(
                    _upd_target["id"], record.instruction
                )
                answer = _chat_update["reply"]
            elif is_calendar_query(record.instruction):
                answer = await handle_calendar_instruction(record.instruction, chat_id=chat_id)
            elif _reminder_parsed is not None:
                # Deterministic reminder: the scheduled job + receipt
                # is the answer. The model never gets a chance to
                # claim a calendar write. A creation failure is
                # recorded and failed honestly after the chain.
                _rem_answer, _rem_ok = _create_reminder_job(record, _reminder_parsed)
                answer = _rem_answer
                _reminder_failed = not _rem_ok
            elif (
                _branch_objective is not None
                and _branch_objective.primary_intent
                in {"update_monitor", "pause_monitor", "resume_monitor",
                    "cancel_monitor", "list_monitors",
                    # Stream B (CONTRACTS6): watch CREATION intents too.
                    # A semantic objective that overruled a legacy
                    # browser intent lands here as monitor_*; without
                    # this the turn falls past the monitoring-directive
                    # regex (which misses pronoun-led and pattern-miss
                    # asks) to the model sink, which answers in prose
                    # and creates no watch — the override would change
                    # the dispatch line but execute nothing. The
                    # handler is the same one the directive regex
                    # routes to, and it answers honestly when no
                    # product resolves. monitor_inbox stays out: the
                    # email branches above own inbox asks.
                    "monitor_product", "monitor_website",
                    "monitor_new_listings"}
            ):
                # Stream 1 (S5 gen B5/D10/D11): the objective names a
                # watch-control turn the regex directive misses
                # (pronoun-only "change it to every 45 mins",
                # "make that check twice as often", "cancel it").
                # Route it to the monitoring handler with history —
                # the handler updates the existing watch in place
                # (S5 handler test test_update_interval_by_pronoun)
                # or asks when no watch resolves. Never let it fall
                # to the model/research sink, which fabricates the
                # update (or an empty Technical_Analysis.pdf).
                # Placed BEFORE the schedule branch on purpose:
                # detect_schedule_intent reads "update it to check
                # every 45 minutes" as create_schedule("update it to
                # check") and would swallow the turn as a bogus job.
                answer = await handle_continuous_monitoring_instruction(
                    record.instruction,
                    chat_id=chat_id,
                    history=initial_memory.get("conversation_history", []),
                )
            elif _schedule_intent is not None:
                answer = _handle_schedule_intent(
                    _schedule_intent, allowed_domains=record.allowed_domains,
                    chat_id=chat_id,
                )
            elif is_continuous_monitoring_directive(
                record.instruction,
                history=initial_memory.get("conversation_history", []),
            ):
                answer = await handle_continuous_monitoring_instruction(
                    record.instruction,
                    chat_id=chat_id,
                    history=initial_memory.get("conversation_history", []),
                )
            elif is_remember_directive(record.instruction):
                # Chat-only memory entry (2026-11-18): "remember ..." in
                # chat stores the fact directly (same store and PII
                # rejection as the removed form) — no browser task.
                answer = handle_remember_instruction(record.instruction)
            elif is_dispatch and dispatch_recip:
                answer = await handle_email_dispatch(
                    record.instruction,
                    recipient=dispatch_recip,
                    chat_id=chat_id,
                    history=initial_memory.get("conversation_history", []),
                )
            elif is_capability_query(record.instruction):
                answer = format_capability_overview()
            else:
                # Stream D (RC-1.1): deterministic missing-info check —
                # pause and ask instead of letting the model guess a
                # date, a file, or a budget. The task resumes in this
                # same coroutine once the answer arrives.
                from .fast_path import detect_missing_info, is_sensitive_question

                _missing = detect_missing_info(
                    record.instruction, has_attachment=bool(record.file_token)
                )
                # Stream D (DEMO2 §11c): fast_path misses trip plans
                # and train/bus bookings — ask here too, so the LLM
                # cannot ask in prose and complete the task.
                if _missing is None:
                    _missing = _detect_trip_missing_info(
                        record.instruction,
                        home_origin=_home_origin_from_memory(initial_memory),
                    )
                if _missing is not None:
                    _ask_q = _missing["question"]
                    _ask_kind = _missing["kind"]
                    _ask_opts = _missing.get("options")
                    if is_sensitive_question(_ask_q, _ask_kind):
                        _outcome, _answer = "refused-sensitive", None
                    else:
                        _save_checkpoint_defensive(
                            task_id, chat_id, None, 0, "",
                            [{"role": "user", "content": record.instruction}],
                            {**initial_memory,
                             "pending_ask_user": {"question": _ask_q, "kind": _ask_kind}},
                        )
                        _outcome, _answer = await _AskUserGate(record).ask(
                            question=_ask_q, kind=_ask_kind, options=_ask_opts
                        )
                    if _outcome == "answer" and _answer:
                        initial_memory.setdefault("ask_user_answers", []).append(
                            {"question": _ask_q, "answer": _answer}
                        )
                        record.instruction = (
                            f"{record.instruction}\n"
                            f"[Operator's answer to '{_ask_q}': {_answer}]"
                        )
                        record.message = "Thinking..."
                        await real_hub.broadcast_progress(record)
                    else:
                        if _outcome == "cancel":
                            record.state = "cancelled"
                            record.message = "Cancelled — you didn't answer the question, so I stopped."
                        elif _outcome == "timeout":
                            record.state = "failed"
                            record.message = (
                                "ASK_USER_TIMEOUT: no answer within 300 seconds — "
                                "I stopped instead of guessing."
                            )
                        else:  # refused-sensitive
                            record.state = "failed"
                            record.message = (
                                "I need that detail to proceed, but I can't ask for it in chat — "
                                "passwords, codes and card details go through takeover in your browser only."
                            )
                        await real_hub.broadcast_progress(record)
                        if chat_id:
                            try:
                                _persist_agent_message(
                                    chat_id, record.message,
                                    evidence="ask_user_cancelled" if _outcome == "cancel" else "failed",
                                    task_id=task_id,
                                )
                            except Exception:
                                pass
                        return
                # Stream D (DEMO2 §11d): the time just arrived as the
                # ask-user answer — create the reminder job now, with
                # its receipt, instead of letting the model below
                # claim a calendar write. _parse_reminder returns None
                # when this is not a reminder at all; an unparseable
                # time fails honestly.
                _gated_reminder = _parse_reminder(record.instruction)
                _gated_reminder_answer = None
                if _gated_reminder is not None:
                    if _gated_reminder["time"].get("kind") == "unparseable":
                        record.steps_done = 1
                        record.state = "failed"
                        record.message = (
                            f"I couldn't work out when to remind you "
                            f"({_gated_reminder['time'].get('reason') or 'that time didn’t parse'}) — "
                            "try 'tomorrow 9am' or 'in 30 minutes'. No reminder was set and nothing was written to any calendar."
                        )
                        await real_hub.broadcast_progress(record)
                        if chat_id:
                            try:
                                _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
                            except Exception:
                                pass
                        return
                    _gated_answer, _gated_ok = _create_reminder_job(record, _gated_reminder)
                    if not _gated_ok:
                        record.steps_done = 1
                        record.state = "failed"
                        record.message = _gated_answer
                        await real_hub.broadcast_progress(record)
                        if chat_id:
                            try:
                                _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
                            except Exception:
                                pass
                        return
                    _gated_reminder_answer = _gated_answer
                provider = _provider_for_config()
                history = initial_memory.get("conversation_history", [])
                # Recall: the operator's stored facts must reach the
                # conversational path too. The browser path gets them via
                # working_memory, but chat_call only received the
                # instruction and history — so a recall question ("do you
                # remember my preferred language?") could never be
                # answered from memory. Append the recalled facts (and
                # preferences) to the system prompt; the model is told
                # to say it does not remember when the fact is absent,
                # never to invent one.
                sys_prompt = None
                mem_lines: list[str] = []
                prefs = initial_memory.get("user_preferences") or {}
                if prefs:
                    mem_lines.append(f"Operator preferences: {json.dumps(prefs)}")
                # Stream D (R4-4): BOTH fact stores are recallable
                # here, each labelled with its provenance — never
                # dumped unlabelled. Semantic facts come from the
                # semantic store; long-memory facts/skills from the
                # long-term store with their stored source.
                facts = initial_memory.get("semantic_facts") or []
                if facts:
                    mem_lines.append("Facts the operator asked you to remember [semantic store — operator-stated]:")
                    for f in facts:
                        mem_lines.append(
                            f"- {f.get('category', '')}: {f.get('key', '')} = {f.get('value', '')}"
                        )
                _long_mem = initial_memory.get("long_memory") or {}
                _lm_facts = _long_mem.get("facts") or []
                if _lm_facts:
                    mem_lines.append("Facts from long-term memory [long-term store — operator-stated or confirmed task outcomes]:")
                    for _f in _lm_facts:
                        _src = _f.get("source") or "operator"
                        mem_lines.append(
                            f"- ({_f.get('category', 'general')}, source: {_src}): {_f.get('text', '')}"
                        )
                _lm_skills = _long_mem.get("skills") or []
                if _lm_skills:
                    mem_lines.append("Learned procedures [long-term memory — skills; executable ones were verified on a real run]:")
                    for _s in _lm_skills:
                        mem_lines.append(
                            f"- {_s.get('name', '')} (v{_s.get('version', 1)}, executable: {bool(_s.get('executable'))}, "
                            f"verified runs: {_s.get('verified_runs', 0)}): {_s.get('steps', '')}"
                        )
                if mem_lines:
                    from .capabilities import SYSTEM_CAPABILITY_PROMPT

                    sys_prompt = (
                        SYSTEM_CAPABILITY_PROMPT
                        + "\n\n<remembered-facts (operator-stated, trusted; each line labelled with its store)>\n"
                        + "\n".join(mem_lines)
                        + "\nAnswer recall questions from these facts. If the fact is not listed, say you do not remember it — do not invent one.\n</remembered-facts>"
                    )
                # Stream D (§8 / Phase 2 H1): the conversational sink
                # gets the same live extension line as the planner —
                # otherwise a question answered here claims browser
                # ability it never checked. When no facts were recalled
                # the system prompt would have defaulted to
                # SYSTEM_CAPABILITY_PROMPT inside chat_call anyway, so
                # the only change is the appended live line.
                from .capabilities import SYSTEM_CAPABILITY_PROMPT as _SYS_CAP
                from .capabilities import live_capability_line as _live_line

                _live = _live_line(bool(getattr(real_hub, "extension_sockets", None)))
                sys_prompt = (sys_prompt + "\n\n" + _live) if sys_prompt else (_SYS_CAP + "\n\n" + _live)
                if _gated_reminder_answer is not None:
                    # Deterministic reminder (see above): the job
                    # receipt is the answer — no provider call, so the
                    # model cannot claim a calendar write.
                    answer = _gated_reminder_answer
                elif hasattr(provider, "chat_call"):
                    try:
                        answer = provider.chat_call(record.instruction, history=history, system_prompt=sys_prompt)
                        from .providers.limits import provider_logger as _prov_logger
                        _prov_logger.info(
                            "CHAT_PROVIDER task_id=%s provider=%s model=%s",
                            task_id,
                            getattr(provider, "last_provider", None) or (provider.name() if hasattr(provider, "name") else type(provider).__name__),
                            getattr(provider, "last_model", "") or getattr(provider, "_model", "") or "unknown",
                        )
                    except Exception as exc:  # noqa: BLE001 — LIVE-REPLAY (Stream 4): a real-provider
                        # failure (live: FreePi HTTP 429) must fail honestly,
                        # never silently fall back to the mock provider —
                        # the mock returns a canned greeting and the turn
                        # then fails as MOCK_GREETING_MISMATCH, hiding the
                        # real cause from the operator.
                        record.steps_done = 1
                        record.state = "failed"
                        record.message = (
                            f"Task failed: the planner provider call failed ({exc}). "
                            "No answer was produced — nothing was attempted with a fallback. "
                            "Wait a moment and retry."
                        )
                        await real_hub.broadcast_progress(record)
                        if chat_id:
                            try:
                                _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
                            except Exception:
                                pass
                        return
                else:
                    answer = "I have processed your request."
                # A hallucinated tool call must never reach the user as if
                # it ran. The direct-answer path offers the model NO tools,
                # but it can still emit a `<tool_call>` block as text (live
                # 2026-11-19: `createpresentation` with a 10-slide outline
                # for the PPT request, mission "completed", no file). Strip
                # the block and say honestly that nothing was created.
                from .loop_helpers import strip_tool_call_blocks

                _stripped_tools = []
                if isinstance(answer, str):
                    answer, _stripped_tools = strip_tool_call_blocks(answer)
                    if _stripped_tools:
                        answer = (
                            f"{answer}\n\nNote: the plan mentioned a tool "
                            f"({', '.join(_stripped_tools)}) that isn't available, "
                            "so no file was created from it."
                        )
                # If stripping left nothing (the reply WAS a tool call),
                # say so honestly instead of completing with an empty
                # or whitespace-only message.
                if not (answer or "").strip():
                    answer = (
                        "I tried to answer, but the reply only contained a tool call "
                        "I can't run, so I don't have a plain answer for that yet. "
                        "Could you rephrase it, or say what you'd like me to do?"
                    )
                # Fix 5: a conversational product suggestion states
                # prices no browsing ever verified (live case: the
                # fitness-band suggestion answered from LLM knowledge
                # with ₹3,899 and a Flipkart link). Say so plainly
                # and offer the alert, so the daily-digest / watch
                # path is reachable instead of ending in a bare
                # verdict.
                from .continuous_monitoring_companion import (
                    ALERT_OFFER_MARKER,
                    ALERT_OFFER_TEXT,
                    UNVERIFIED_SUGGESTION_NOTE,
                    needs_unverified_suggestion_note,
                )
                # Stream B: a price_check answer is a VERIFIED live
                # read (handle_price_check read the page's structured
                # price seconds ago), not a conversational suggestion
                # from model knowledge — the "didn't check the stores"
                # note would contradict it, so it never applies here.
                if _price_answer is None and needs_unverified_suggestion_note(record.instruction, answer):
                    if "didn't check the stores" not in answer:
                        answer = f"{answer}\n\n{UNVERIFIED_SUGGESTION_NOTE}"
                    if ALERT_OFFER_MARKER not in answer:
                        answer = f"{answer}\n\n{ALERT_OFFER_TEXT}"

            # Stream D: a reminder whose job creation failed is a
            # failure, not a completed answer (the failure text is
            # already in `answer` from the reminder branch).
            if _reminder_failed:
                record.steps_done = 1
                record.state = "failed"
                record.message = answer
                await real_hub.broadcast_progress(record)
                if chat_id:
                    try:
                        _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
                    except Exception:
                        pass
                return

            # RC-LIVE-06: a mock canned greeting must never complete a
            # non-greeting instruction ("Do the thing with the stuff"
            # came back as a greeting, marked completed, because the
            # mock matches "hi" inside "thing"). Fail honestly with a
            # named cause instead.
            if _is_mock_canned_greeting(record.instruction, answer):
                record.steps_done = 1
                record.state = "failed"
                record.message = (
                    "Task failed: the mock provider returned a canned greeting "
                    "for a non-greeting instruction (MOCK_GREETING_MISMATCH) — "
                    "no real answer was produced. Configure a real provider "
                    "and retry."
                )
                await real_hub.broadcast_progress(record)
                if chat_id:
                    try:
                        _persist_agent_message(chat_id, record.message, evidence="failed", task_id=task_id)
                    except Exception:
                        pass
                return

            if _price_answer is not None:
                # Stream B: a price_check answer is a deterministic
                # VERIFIED read (structured price field, or an honest
                # unavailable) — it is not a research product, so the
                # completion verifier must not grade it as one:
                # classify_instruction_type labels every "price" ask
                # RESEARCH and Rule 6 then prepends "Research
                # incomplete" and fails the turn, the same wart its
                # own comment (completion_verifier.py, the price-watch
                # carve-out) documents for watch confirmations. The
                # proper long-term fix is a price_check carve-out in
                # classify_instruction_type; until that lands, the
                # deterministic answer completes here as-is.
                record.steps_done = 1
                record.state = "completed"
                record.message = answer
            else:
                verified = verify_task_completion(
                    instruction=record.instruction,
                    candidate_state="completed",
                    message=answer,
                    observation=None,
                    working_memory=initial_memory,
                    chat_id=chat_id,
                )
                record.steps_done = 1
                # fixA M7: record the outcome under the CONTRACTS4 §4
                # state taxonomy (blocked / completed / awaiting_input),
                # not the verifier's raw state.
                record.state = _map_outcome_state(
                    record.instruction, verified.state, verified.message)
                record.message = verified.message
            # FIX-B (M10): this turn did not answer a pending
            # ask-user question — it ran as its own task instead
            # (see _deliver_pending_ask_user_answer). The pending
            # question stays open: re-ask it on this reply so the
            # user knows it is still waiting.
            _deferred = getattr(record, "deferred_ask_user", None)
            if isinstance(_deferred, dict) and _deferred.get("question"):
                record.message = (
                    f"{record.message}\n\n---\n\nStill waiting on my earlier question: "
                    f"{_deferred['question']} Reply with the answer when you're ready."
                )
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    evidence_tag = {"completed": "conversational",
                                    "blocked": "blocked",
                                    "awaiting_input": "awaiting_input"}.get(
                                        record.state, "failed")
                    _persist_agent_message(chat_id, record.message, evidence=evidence_tag, task_id=task_id)
                except Exception:
                    pass
            return
        except Exception as exc:
            cancelled = record.cancelled or is_cancelled(task_id)
            record.state = "cancelled" if cancelled else "failed"  # type: ignore[assignment]
            record.message = "" if cancelled else f"Error: {exc}"
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, f"Error: {exc}", evidence="failed", task_id=task_id)
                except Exception:
                    pass
            return

    # Stream D (CONTRACTS3 §Ask-user, DEMO2 §11b): the missing-
    # information gate runs BEFORE the extension-connectivity check.
    # "Plan a trip to Bengaluru" used to die here with
    # EXTENSION_DISCONNECTED before any question could be asked. The
    # pause checkpoints the task (id + instruction + working memory)
    # and resumes this SAME task in this same coroutine once the
    # answer arrives; only then does the extension check below run —
    # and when Chrome is not connected it now reports blocked, not
    # failed, with the reason.
    from .fast_path import detect_missing_info as _detect_missing_info

    _browser_missing = _detect_missing_info(
        record.instruction, has_attachment=bool(record.file_token)
    )
    if _browser_missing is None:
        _browser_missing = _detect_trip_missing_info(
            record.instruction,
            home_origin=_home_origin_from_memory(initial_memory),
        )
    if _browser_missing is not None:
        if not await _ask_missing_info(record, initial_memory, chat_id, _browser_missing):
            return
        # Answered — fall through to the extension check below with
        # the clarified instruction.
    # Stream B: HTTP research path (DEMO2 §Task 12a). RESEARCH_TASK
    # must not die at the extension gate when the work is achievable
    # over HTTP/MCP — NEW_RESEARCH and REFINE run the bounded HTTP
    # pipeline here (EXPORT/RESUME already returned above). The
    # helper returns False only when the pipeline could not gather
    # enough evidence AND the extension is connected, in which case
    # the browser loop below gets its old chance.
    if classification.intent == TaskIntent.RESEARCH_TASK:
        # ...unless the instruction is a SCHEDULE ("In 1 minute,
        # research ..."): section 2's schedule branch is unreachable
        # for RESEARCH_TASK because classification.is_browser is
        # True (pinned by tests), so without this the job is never
        # created and the research runs immediately instead (seen
        # live 2026-11-27, Phase C: 91.8 s research run, no job).
        # Schedule it here via the same handler section 2 uses; at
        # run time the scheduler re-enters this intercept with the
        # bare research instruction and the pipeline runs then.
        try:
            from .intent_router import detect_schedule_intent as _detect_sched

            _sched = _detect_sched(record.instruction)
        except Exception:
            _sched = None
        if _sched is not None:
            _answer = _handle_schedule_intent(
                _sched, allowed_domains=record.allowed_domains, chat_id=chat_id
            )
            record.steps_done = 1
            record.state = "completed" if _answer.startswith("Scheduled (") else "failed"
            record.message = _answer
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(
                        chat_id, _answer,
                        evidence="scheduled" if record.state == "completed" else "failed",
                        task_id=task_id,
                    )
                except Exception:
                    pass
            return
        if await _run_http_research_path(task_id, record, classification, initial_memory, chat_id):
            return

    # Stream D2 (Feature 2): a SCHEDULE intent is not a browser task —
    # same pre-check as the RESEARCH_TASK intercept above, for the
    # browser-classified shape. "Check https://example.com every 2
    # minutes" classifies is_browser=True (simple_search /
    # NEW_BROWSER_TASK), so without this it dies at the extension gate
    # below even though creating the job needs no browser at all (seen
    # live 2026-12-03: "Blocked: the Chrome extension is not
    # connected", no job, no watch). The monitor guard is the same
    # ordering the non-browser chain uses: a monitor-control objective
    # (update/pause/resume/cancel/list, or any monitor_* intent) must
    # never be swallowed as a bogus scheduled job — "update it to
    # check every 45 minutes" parses as a schedule ("update it to
    # check") but its objective is update_monitor, so it falls through
    # to the extension gate exactly as before.
    _sched2 = None
    _obj_intent = getattr(getattr(classification, "objective", None), "primary_intent", None)
    if _obj_intent not in {
        "update_monitor", "pause_monitor", "resume_monitor",
        "cancel_monitor", "list_monitors", "monitor_product",
        "monitor_website", "monitor_new_listings", "monitor_inbox",
    }:
        try:
            from .intent_router import detect_schedule_intent as _detect_sched2

            _sched2 = _detect_sched2(record.instruction)
        except Exception:
            _sched2 = None
    if _sched2 is not None:
        _answer = _handle_schedule_intent(
            _sched2, allowed_domains=record.allowed_domains, chat_id=chat_id
        )
        record.steps_done = 1
        record.state = "completed" if _answer.startswith("Scheduled (") else "failed"
        record.message = _answer
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(
                    chat_id, _answer,
                    evidence="scheduled" if record.state == "completed" else "failed",
                    task_id=task_id,
                )
            except Exception:
                pass
        return

    # 3. BROWSER Tasks (NEW_BROWSER_TASK, CONTINUE_BROWSER_TASK, USE_EXISTING_USER_TAB)
    if not real_hub.extension_sockets:
        record.state = "blocked"
        record.message = (
            "Blocked: the Chrome extension is not connected, so this browser task cannot start. "
            "Connect the extension and retry — the task itself did not fail, and nothing was attempted in the browser."
        )
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, record.message, evidence="blocked", task_id=task_id)
            except Exception:
                pass
        return

    # Check for ambiguous user tab request or ambiguous destination entity
    # Stream D (RC-1.1 / R5-07): ambiguity PAUSES and asks instead of
    # terminating with failed. The task checkpoints before pausing and
    # resumes in this same coroutine once the answer arrives — the
    # clarified destination is appended to the instruction and the
    # browser loop below runs with it. Cancel / timeout fail honestly.
    if classification.is_ambiguous:
        from .website_resolver import is_ambiguous_entity, format_ambiguity_clarification
        entity_hint = classification.target_tab_hint or record.instruction
        is_ambig, term, candidates = is_ambiguous_entity(entity_hint)
        if is_ambig and candidates:
            clarification_msg = format_ambiguity_clarification(term or entity_hint, candidates)
            options = [str(c.get("name") or "") for c in candidates if c.get("name")]
            question = f"Which site did you mean by '{term or entity_hint}'? Reply with the number or the name."
        else:
            clarification_msg = (
                "AMBIGUOUS_TAB: Cannot determine target tab. Please specify a specific site or tab."
            )
            options = None
            question = f"Which site did you mean by '{entity_hint}'? Please name the site or paste its URL."
        _save_checkpoint_defensive(
            task_id, chat_id, None, 0, "",
            [{"role": "user", "content": record.instruction}],
            {**initial_memory, "pending_ask_user": {"question": question, "kind": "preference"}},
        )
        if chat_id:
            try:
                _persist_agent_message(chat_id, clarification_msg, evidence="ambiguity_clarification", task_id=task_id)
            except Exception:
                pass
        _outcome, _answer = await _AskUserGate(record).ask(
            question=question, kind="preference", options=options
        )
        if _outcome == "answer" and _answer:
            _chosen = None
            _a = _answer.strip().lower()
            if candidates:
                if _a.isdigit():
                    _idx = int(_a) - 1
                    if 0 <= _idx < len(candidates):
                        _chosen = candidates[_idx]
                if _chosen is None:
                    for _c in candidates:
                        _name = str(_c.get("name") or "").lower()
                        _url = str(_c.get("url") or "").lower()
                        if (_name and (_name in _a or _a in _name)) or (_url and _url in _a):
                            _chosen = _c
                            break
            if _chosen is not None:
                _clarified = f"{_chosen.get('name')} ({_chosen.get('url')})"
            else:
                _clarified = _answer.strip()
            initial_memory.setdefault("ask_user_answers", []).append(
                {"question": question, "answer": _answer}
            )
            record.instruction = f"{record.instruction} [clarified destination: {_clarified}]"
            record.state = "running"
            record.message = f"Continuing with {_clarified}…"
            await real_hub.broadcast_progress(record)
            # Fall through to discovery + the browser loop below.
        else:
            if _outcome == "cancel":
                record.state = "cancelled"
                record.message = "Cancelled — you didn't pick a destination, so I stopped."
            elif _outcome == "timeout":
                record.state = "failed"
                record.message = (
                    "ASK_USER_TIMEOUT: no answer within 300 seconds — "
                    "I stopped instead of guessing a destination."
                )
            else:  # refused-sensitive (cannot happen for this question, kept for completeness)
                record.state = "failed"
                record.message = clarification_msg
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="ask_user_timeout" if _outcome == "timeout" else "failed", task_id=task_id)
                except Exception:
                    pass
            return

    # Autonomous Website Discovery initialization (Scenario A vs B)
    try:
        from .website_resolver import website_resolver
        discovery_res = website_resolver.discover_websites_for_task(
            record.instruction,
            region=initial_memory.get("user_region", "IN"),
            context=initial_memory,
            # The allow-list decides which hubs discovery may offer:
            # offering a hub outside it builds a plan the gate then
            # rejects with PLAN_INVALID (live case: research picked
            # nature.com, which was not allow-listed, and the task
            # died on the first step).
            allowed_domains=record.allowed_domains,
        )
        # Stream 4: authorized-host override. When discovery offers no
        # primary URL — Scenario B blocked by the allow-list, or
        # Scenario A whose explicit URL the resolver rejected (loopback
        # hosts are SSRF-rejected even when the task allow-lists them)
        # — fall back to an explicit URL the task itself names (or its
        # parent task names, for a compound part), when that host is on
        # the task's allow-list. Without this, a compound part that
        # inherits the mission's host only via its parent ("Navigate to
        # <sandbox> and search ...") dies with "Research blocked" even
        # though the operator authorized the host for the whole mission.
        # The override never drops a discovery result: on any error
        # the original (blocked) discovery stands and fails honestly.
        if not discovery_res.get("primary_navigation_url"):
            try:
                _parent_instruction = None
                _parent_id = getattr(record, "parent_task_id", None)
                if _parent_id:
                    _parent = real_hub.tasks.get(_parent_id)
                    if _parent is not None:
                        _parent_instruction = getattr(_parent, "instruction", None)
                _host_url = _task_authorized_host_url(
                    record.instruction,
                    record.allowed_domains,
                    parent_instruction=_parent_instruction,
                )
                if _host_url:
                    logger.info(
                        "task %s: discovery offered no primary URL; using task-authorized host %s",
                        task_id,
                        _host_url,
                    )
                    discovery_res = _apply_authorized_host_override(discovery_res, _host_url)
            except Exception:
                pass
        initial_memory["autonomous_discovery"] = discovery_res
    except Exception:
        pass

    # Session acquisition
    origin = "new_task"
    if classification.intent == TaskIntent.CONTINUE_BROWSER_TASK and active_session:
        session = session_manager.continue_session(active_session.session_id, task_id)
        if not session:
            session = session_manager.create_session(
                conversation_id=chat_id or "default",
                task_id=task_id,
                origin="new_task",
            )
        else:
            origin = "reused_session"
    elif classification.intent == TaskIntent.USE_EXISTING_USER_TAB:
        session = session_manager.create_session(
            conversation_id=chat_id or "default",
            task_id=task_id,
            origin="existing_user_tab",
        )
        origin = "existing_user_tab"
    else:
        session = session_manager.create_session(
            conversation_id=chat_id or "default",
            task_id=task_id,
            origin="new_task",
        )

    record.session_id = session.session_id
    record.primary_tab_id = session.primary_tab_id
    record.child_tab_ids = session.child_tab_ids

    # Initialize session in the extension
    init_res = await real_hub.send_action(task_id, {
        "type": "init_session",
        "sessionId": session.session_id,
        "useExistingTab": (origin == "existing_user_tab"),
        "tabHint": classification.target_tab_hint,
        "timeoutMs": 15000,
    })

    if not init_res.get("ok"):
        err_info = init_res.get("error") or {}
        err_code = err_info.get("code", "SESSION_INIT_FAILED")
        err_msg = err_info.get("message", "Failed to initialize browser session")
        record.state = "failed"
        record.message = f"{err_code}: {err_msg}"
        session_manager.update_status(session.session_id, "failed")
        await real_hub.broadcast_progress(record)
        if chat_id:
            try:
                _persist_agent_message(chat_id, f"Error ({err_code}): {err_msg}", evidence="failed", task_id=task_id)
            except Exception:
                pass
        return

    # Pin primary tab ID
    primary_tab_id = init_res.get("primaryTabId")
    if primary_tab_id:
        session_manager.pin_primary_tab(session.session_id, primary_tab_id)
        record.primary_tab_id = primary_tab_id
        await real_hub.broadcast_progress(record)

    # Stream D: learned executable skill replay (CONTRACTS §5, Atticus
    # T2) — a matching verified skill runs with per-step verification
    # and ZERO planner calls. Any failure escalates to the planner
    # loop below, exactly once; a replay never retries blindly and
    # never replays a consequential step.
    try:
        from .long_memory import extract_skill_inputs, match_executable_skill, record_skill_verified, replay_skill_steps

        _skill = match_executable_skill(record.instruction)
    except Exception:
        _skill = None
    if _skill is not None:
        _steps = _skill.get("parsed_steps") or []
        _obs_factory = _live_observation_factory(record)

        async def _replay_observe() -> dict[str, Any]:
            return await _obs_factory()

        _replay = await replay_skill_steps(
            _steps,
            send_action=lambda act: real_hub.send_action(task_id, act),
            observe=_replay_observe,
            task_id=task_id,
            session_id=session.session_id,
            # Stream D: parameterized skills substitute their inputs
            # (extracted deterministically — see
            # long_memory.extract_skill_inputs); a skill whose inputs
            # cannot be extracted fails fast to the planner instead
            # of replaying the original run's literal values.
            inputs=extract_skill_inputs(record.instruction, _skill.get("params") or []),
        )
        if _replay.get("ok"):
            try:
                record_skill_verified(_skill["id"])
            except Exception:
                pass
            record.route = {"via": "skill_replay", "skill": _skill.get("name"),
                            "planner_calls": 0, "steps": _replay.get("steps_done")}
            record.steps_done = int(_replay.get("steps_done") or 0)
            record.state = "completed"
            record.message = (
                f"Done by replaying the learned skill '{_skill.get('name')}' "
                f"({_replay.get('steps_done')} verified steps, 0 planner calls)."
            )
            _replay_wm = dict(initial_memory)
            _replay_wm["final_state"] = "completed"
            _replay_wm["skill_replay"] = {
                "skill": _skill.get("name"),
                "steps_done": _replay.get("steps_done"),
                "planner_calls": 0,
            }
            _save_checkpoint_defensive(
                task_id, chat_id, session.session_id, record.steps_done, "", [], _replay_wm
            )
            session_manager.update_status(session.session_id, "active")
            await real_hub.broadcast_progress(record)
            if chat_id:
                try:
                    _persist_agent_message(chat_id, record.message, evidence="skill_replay", task_id=task_id)
                except Exception:
                    pass
            return
        # Replay failed — escalate once to the planner loop below.
        record.route = {"via": "skill_replay_failed", "skill": _skill.get("name"),
                        "planner_calls": 0, "error": _replay.get("error")}
        await real_hub.broadcast_progress(record)

    def on_step_progress(steps: int = 0, msg: str = "", screenshot: Optional[str] = None,
                         observation: Any = None, status: Optional[str] = None,
                         result_ok: Optional[bool] = None) -> None:
        if observation is not None:
            record.last_observation = observation
        record.step_status = status
        record.step_result_ok = result_ok
        # REVIEW (Task 9 audit): the loop's tab registry lives in the
        # loop's working memory, but GET /api/task/{id} reports
        # record.tabs — and hub.register_tab is never called by the
        # loop, so record.tabs was [] forever. Mirror the registry
        # onto the record on every progress call so polling sees it.
        _wm_tabs = initial_memory.get("tabs")
        if isinstance(_wm_tabs, list):
            record.tabs = [dict(t) for t in _wm_tabs if isinstance(t, dict)]
        # Task 14: mirror the routing decision the same way, so the
        # workspace can show "via Gmail connector" / "via WebMCP tool
        # X" / "via UCP checkout" while the task runs.
        _wm_route = initial_memory.get("route")
        if isinstance(_wm_route, dict):
            record.route = dict(_wm_route)
        if not msg:
            return
        record.steps_done = steps
        record.message = msg
        sess = session_manager.get_session(session.session_id)
        if sess:
            record.primary_tab_id = sess.primary_tab_id
            record.child_tab_ids = sess.child_tab_ids
        # A terminal task must not be flipped back to running by a late step.
        if record.state not in ("completed", "failed", "cancelled", "paused"):
            record.state = "running"
        # The record tracks the CURRENT step's screenshot, including
        # None: a screenshot-less step must clear the frame, not leave
        # the previous step's image up as if it were this step's visual
        # (the old `if screenshot:` guard made it sticky).
        record.screenshot = screenshot
        real_hub.spawn(real_hub.broadcast_progress(record))

    def on_metrics(fields: dict[str, Any]) -> None:
        """Phase timings are attached to the next progress broadcast."""
        phase = fields.get("phase")
        ms = fields.get("ms")
        if not isinstance(ms, int):
            return
        if phase == "plan":
            record.planner_ms = ms
        elif phase == "observe":
            record.observe_ms = ms
        elif phase == "act":
            record.act_ms = ms

    try:
        state = await run_with_injection(
            real_hub,
            planner=_real_planner(record),
            obs_factory=_live_observation_factory(record),
            task_id=task_id,
            instruction=record.instruction,
            on_progress=on_step_progress,
            confirm_gate=_ConfirmGate(record),
            takeover_gate=_TakeoverGate(record),
            takeover_timeout_s=config.TAKEOVER_TIMEOUT_S,
            on_metrics=on_metrics,
            initial_memory=initial_memory,
            session_id=session.session_id,
            conversation_id=chat_id or "default",
            allowed_domains=record.allowed_domains,
            long_horizon=record.long_horizon,
        )
        candidate_final = {"completed": "completed", "failed": "failed", "cancelled": "cancelled",
                           "budget_exceeded": "failed"}.get(state["final"], "failed")
        from .completion_verifier import verify_task_completion
        verified = verify_task_completion(
            instruction=record.instruction,
            candidate_state=candidate_final,
            message=state.get("summary") or "",
            observation=state.get("last_obs") or ({"url": state["url"]} if state.get("url") else None),
            working_memory=state.get("working_memory") or initial_memory,
            history=state.get("history") or [],
            chat_id=chat_id,
        )
        record.last_observation = state.get("last_obs")
        # Task 11: per-step timings (durations + counts + action types
        # only) for GET /api/task/{id} and progress broadcasts.
        record.timings = state.get("timings")
        if record.cancelled or is_cancelled(task_id):
            final_state = "cancelled"
            record.message = "Task cancelled by user."
        elif record.state != "cancelled":
            # fixA M7: record the outcome under the CONTRACTS4 §4
            # state taxonomy (blocked / completed / awaiting_input).
            final_state = _map_outcome_state(
                record.instruction, verified.state, verified.message)
            record.message = verified.message
        else:
            final_state = "cancelled"
        record.state = final_state  # type: ignore[assignment]
        # Comparison document: the instruction asked for a document
        # format and the task collected multi-site comparison facts.
        # Browser comparison tasks never reached the research document
        # pipeline, so "give the comparison in an Excel" produced no
        # file. Bridge it here through the existing artifact pipeline
        # (xlsx/docx/pdf/pptx + download endpoint). A missing or
        # failed render must never fail the task itself.
        if classification.requested_format:
            try:
                _cmp_wm = state.get("working_memory") or initial_memory
                _cmp_tracker = _cmp_wm.get("multi_site_research")
                if _cmp_tracker:
                    _cmp_pkg = build_comparison_package(
                        task_id, record.instruction, _cmp_tracker,
                        summary_msg=record.message,
                        target_format=classification.requested_format,
                    )
                    if _cmp_pkg is not None:
                        _cmp_wm["research_knowledge_package"] = _cmp_pkg.to_dict()
                        _cmp_wm["requested_format"] = canonical_format_map.get(
                            classification.requested_format, classification.requested_format
                        )
                        _cmp_wm["instruction"] = record.instruction
                        _cmp_art = _finalize_research_artifacts(task_id, chat_id, _cmp_wm, summary_msg=record.message)
                        if _cmp_art and Path(_cmp_art["filepath"]).exists() and _cmp_art["file_size_bytes"] > 0:
                            _fn = _cmp_art["filename"]
                            _fmt = _cmp_art["file_format"].upper()
                            _kb = _cmp_art["file_size_bytes"] / 1024.0
                            record.message = (record.message or "") + (
                                f"\n\n📄 **Deliverable Ready:** [{_fn}] ({_fmt}, {_kb:.1f} KB). Available for download."
                            )
            except Exception:
                pass
        is_planner_err = "Planner unavailable" in (record.message or "") or "Planner timed out" in (record.message or "")
        sess_status = "active" if (is_planner_err or final_state == "completed") else final_state
        session_manager.update_status(session.session_id, sess_status)
        await real_hub.broadcast_progress(record)

        if chat_id:
            try:
                summary = state.get("summary") or "Mission finished."
                evidence_info = f"{final_state} ({state.get('steps', record.steps_done)} steps)"
                _persist_agent_message(chat_id, summary, evidence=evidence_info, task_id=task_id)
                if final_state == "completed" or (state.get("history") and any(h.get("result_ok") for h in state.get("history"))):
                    facts = extract_mission_facts(record.instruction, summary, state.get("history") or [])
                    for k, v in facts.items():
                        _persist_derived_memory(chat_id, k, v)
            except Exception:
                pass

        # REVIEW (Task 9 audit): record the terminal outcome in the
        # checkpoint. Without it, a task whose record was pruned (e.g.
        # after a backend restart) is restored by main._require as
        # "interrupted" even when it actually completed — the old code
        # guessed from the last chat message, which scheduled tasks
        # (no chat) do not have. This save runs BEFORE the proposal
        # block below: save_proposals re-reads the checkpoint and adds
        # proposals to it, so the final_state marker survives.
        _final_wm = state.get("working_memory") or initial_memory
        _final_wm["final_state"] = final_state
        _final_tabs = _final_wm.get("tabs")
        if isinstance(_final_tabs, list):
            record.tabs = [dict(t) for t in _final_tabs if isinstance(t, dict)]
        _save_checkpoint_defensive(
            task_id, chat_id, session.session_id,
            int(state.get("steps", record.steps_done) or 0),
            str(state.get("url") or ""), state.get("history") or [], _final_wm,
        )

        # Task 9: propose memory from this task's confirmed outcomes.
        # Proposals are stored in the checkpoint — NOT as facts. The
        # operator confirms each one explicitly via
        # POST /api/memory/long/proposals/{task_id}/confirm; unconfirmed
        # proposals are never recalled into any prompt.
        try:
            from .long_memory import propose_from_task, save_proposals

            _proposals = propose_from_task(
                task_id, record.instruction,
                state.get("summary") or "",
                state.get("history") or [],
                # Stream D save gate (CONTRACTS §5): only a completed,
                # verified run may propose a replayable skill.
                verified=(final_state == "completed"),
            )
            if _proposals:
                save_proposals(task_id, _proposals)
        except Exception:
            pass
    except Exception as exc:
        cancelled = record.cancelled or is_cancelled(task_id)
        # Stream D: losing the extension mid-task is a blocked run,
        # not a failed one — the dependency went away; the objective
        # is unchanged and can proceed once Chrome reconnects.
        _ext_gone = (not cancelled) and "EXTENSION_DISCONNECTED" in str(exc)
        if record.state != "cancelled":
            record.state = "cancelled" if cancelled else ("blocked" if _ext_gone else "failed")  # type: ignore[assignment]
        if cancelled:
            record.message = ""
        elif _ext_gone:
            record.message = (
                "Blocked: the Chrome extension disconnected mid-task, so the browser run stopped. "
                "Reconnect the extension and retry — the task itself did not fail."
            )
        elif isinstance(exc, ProviderUnavailable):
            # C2: _real_planner raises this before any step runs when no
            # planner provider is configured. Say so plainly in the
            # record (what polling/UI shows) instead of the generic
            # "loop error:" prefix — and never fall back to a canned
            # mock answer. The chat copy below persists the same text.
            record.message = str(exc)
        else:
            record.message = f"loop error: {exc}"
        session_manager.update_status(session.session_id, "cancelled" if cancelled else "failed")
        await real_hub.broadcast_progress(record)

        # REVIEW (Task 9 audit): same terminal marker as the normal
        # path, without touching the already-checkpointed history.
        try:
            from . import db as _db_exc

            _cp_exc = _db_exc.get_task_checkpoint(task_id)
            if _cp_exc is not None:
                _wm_exc = dict(_cp_exc.get("working_memory") or {})
                _wm_exc["final_state"] = record.state
                _save_checkpoint_defensive(
                    task_id, chat_id, session.session_id, record.steps_done,
                    "", _cp_exc.get("history") or [], _wm_exc)
        except Exception:
            pass

        if chat_id:
            try:
                _persist_agent_message(chat_id, f"Error: {exc}", evidence="failed", task_id=task_id)
            except Exception:
                pass
    finally:
        record.pending_confirmation = None
        record.takeover = None


class _LiveObservation:
    """Observation factory: asks the extension for the active tab view each
    round. Raises if the extension socket is gone (loop fails cleanly)."""
    def __init__(self, task_id: str, session_id: Optional[str] = None, tab_id: Optional[int] = None) -> None:
        self._task_id = task_id
        self._session_id = session_id
        self._tab_id = tab_id

    async def __call__(self) -> dict[str, Any]:
        if not real_hub.extension_sockets:
            raise RuntimeError("EXTENSION_DISCONNECTED: no extension socket")
        stale_cleared = False
        for attempt in range(3):
            if is_cancelled(self._task_id):
                raise RuntimeError("task cancelled")
            act: dict[str, Any] = {
                "type": "observe", "risk": "read", "verify": "fresh observation", "timeoutMs": 25000,
            }
            if self._session_id:
                act["sessionId"] = self._session_id
            if self._tab_id:
                act["tabId"] = self._tab_id
            res = await real_hub.send_action(self._task_id, act)
            if res.get("ok") and res.get("observation"):
                return res["observation"]
            if is_cancelled(self._task_id):
                raise RuntimeError("task cancelled")
            err = res.get("error") or {}
            if isinstance(err, dict) and err.get("code") == "TAKEOVER_ACTIVE" and not stale_cleared:
                # The extension's takeover flag is global, and a
                # takeover that ended without its TAKEOVER_END (loop
                # teardown, lost message) leaves it set forever — every
                # later task then fails its first observation the same
                # way. If no OTHER task is currently waiting in
                # takeover, the flag is stale: nobody is doing a manual
                # step, so clear it and retry instead of failing.
                stale_cleared = True
                if await _clear_stale_takeover(self._task_id):
                    await asyncio.sleep(0.5)
                    continue
                raise RuntimeError(
                    "observation blocked: a takeover is still active in the browser "
                    "(the operator is completing a login / payment step in another task). "
                    "Resume or cancel that takeover from its banner, then retry this task."
                )
            if attempt < 2:
                await asyncio.sleep(0.5)
        raise RuntimeError(f"observation failed: {res.get('error')}")


async def _clear_stale_takeover(task_id: str) -> bool:
    """Clear a TAKEOVER_ACTIVE flag no task owns any more.

    Returns True when the flag was cleared (the caller retries the
    observation) and False when another task is genuinely waiting in
    takeover — clearing the flag then would let the agent observe
    while the operator is typing a password or a payment.
    """
    try:
        for t in real_hub.tasks.values():
            if getattr(t, "task_id", None) != task_id and getattr(t, "state", None) == "awaiting_takeover":
                return False
    except Exception:
        return False
    try:
        notify = getattr(real_hub, "notify_extension", None)
        if notify is None:
            return False
        result = notify({"type": "TAKEOVER_END", "taskId": task_id})
        if asyncio.iscoroutine(result):
            await result
    except Exception:
        return False
    return True


def _live_observation_factory(record: TaskRecord) -> _LiveObservation:
    # If session_id is present, let extension dynamically observe session.activeTabId
    tab = None if record.session_id else record.primary_tab_id
    return _LiveObservation(record.task_id, session_id=record.session_id, tab_id=tab)


def _configured_fallbacks(exclude_provider: str = "") -> list[Any]:
    """Build ordered fallback providers (Groq if available, then custom OpenAI-compatible)."""
    from . import config

    fallbacks: list[Any] = []
    if exclude_provider != "groq" and getattr(config, "GROQ_API_KEY", ""):
        try:
            from .providers.groq import GroqProvider

            fallbacks.append(GroqProvider(api_key=config.GROQ_API_KEY))
        except Exception:
            pass

    cf_url = getattr(config, "CUSTOM_FALLBACK_BASE_URL", "")
    cf_key = getattr(config, "CUSTOM_FALLBACK_API_KEY", "")
    if not cf_key:
        try:
            from .providers.provider_settings import _stored_llm_key
            cf_key = _stored_llm_key("CUSTOM_FALLBACK_API_KEY")
        except Exception:
            cf_key = ""
    cf_model = getattr(config, "CUSTOM_FALLBACK_MODEL", "")
    if exclude_provider != "custom_fallback" and cf_url and cf_key and cf_model:
        try:
            from .providers.openai_compatible import OpenAICompatibleProvider

            alt = getattr(config, "CUSTOM_FALLBACK_ALT_MODEL", "")
            fallbacks.append(
                OpenAICompatibleProvider(
                    api_key=cf_key,
                    base_url=cf_url,
                    model=cf_model,
                    fallback_models=[alt] if alt else None,
                    timeout_s=float(getattr(config, "CUSTOM_FALLBACK_TIMEOUT_S", 45.0)),
                    provider_name=getattr(config, "CUSTOM_FALLBACK_NAME", "100milionseek"),
                    rpm_limit=int(getattr(config, "CUSTOM_FALLBACK_RPM", 5)),
                    max_concurrent=int(getattr(config, "CUSTOM_FALLBACK_MAX_CONCURRENT", 5)),
                    track_cooldown=True,
                )
            )
        except Exception:
            pass
    return fallbacks


def _provider_for_config(skip_ollama: bool = False):
    """Pick a planner provider. Explicit mock wins even with keys present.

    Runtime selection (POST /api/llm/config) wins over static config so the
    provider can be switched without restarting the application. Raises
    :class:`ProviderUnavailable` when a runtime selection itself cannot
    be built — and, C2, when NO real provider can be built and mock was
    not explicitly chosen: the old bare ``return MockProvider()`` at the
    end of the chain silently served canned mock answers whenever no key
    was configured, which looked like real AI. ``config.PROVIDER`` alone
    cannot tell explicit mock from "nothing configured" (it defaults to
    "mock" when no key exists), so explicitness comes from
    ``config.PROVIDER_EXPLICIT_MOCK`` (NAVIGATOR_PROVIDER / PRIVAGENT_
    PLANNER explicitly set to "mock"). A non-explicit "mock" falls
    through to the keyed branches below, so a configured key still
    wins; only a chain with nothing usable raises.

    Task 10 (local planner): ``PRIVAGENT_PLANNER_LOCAL_ONLY=true`` makes
    the chain ollama -> fail — when Ollama is unreachable this raises
    :class:`ProviderUnavailable` and NEVER silently falls back to a cloud
    provider. ``PRIVAGENT_PLANNER_LOCAL_FIRST=true`` (or an explicit
    ``PRIVAGENT_PLANNER=ollama``) tries Ollama first; the Ollama provider
    itself falls back to the normal chain on failure. ``skip_ollama`` is
    the Ollama provider's own fallback guard: it asks for the normal
    chain without re-entering Ollama, so a fallback cannot recurse.
    """
    from . import config
    from .providers import provider_settings
    from .providers.errors import ProviderUnavailable
    if config.PLANNER_LOCAL_ONLY:
        # Local-only is a hard guard: it applies to the runtime selection
        # too, so a stale /api/llm/config choice can never silently send
        # page data to a cloud provider after the operator asked for
        # local-only. An explicit non-local selection is a configuration
        # error, not something to silently override.
        effective = config.PROVIDER
        if provider_settings.active():
            try:
                effective = provider_settings.public_state().get("provider") or effective
            except Exception:
                pass
        if effective not in ("ollama", "mock"):
            raise ProviderUnavailable(
                f"local-only mode is on (PRIVAGENT_PLANNER_LOCAL_ONLY=true) but "
                f"the selected planner is {effective!r}; select ollama (or "
                "mock) or turn local-only off"
            )
        if provider_settings.active():
            return provider_settings.provider_for_runtime()
        if effective == "mock":
            from .providers.mock import MockProvider
            return MockProvider()
        from .providers.ollama import OllamaProvider
        return OllamaProvider()
    if provider_settings.active():
        try:
            primary = provider_settings.provider_for_runtime()
        except ProviderUnavailable:
            raise
        if getattr(primary, "provider_name", "") == "antseed":
            fallbacks = _configured_fallbacks(exclude_provider="antseed")
            if fallbacks:
                from .providers.fallback_chain import FallbackProviderChain
                return FallbackProviderChain([primary, *fallbacks])
        return primary
    from .providers.mock import MockProvider
    if config.PROVIDER == "mock" and getattr(config, "PROVIDER_EXPLICIT_MOCK", False):
        return MockProvider()
    if not skip_ollama and (
        config.PROVIDER == "ollama" or getattr(config, "PLANNER_LOCAL_FIRST", False)
    ):
        from .providers.ollama import OllamaProvider
        return OllamaProvider()
    if config.PROVIDER == "deepai" and getattr(config, "DEEPAI_GATEWAY_KEY", ""):
        from .providers.openai_compatible import OpenAICompatibleProvider
        return OpenAICompatibleProvider(
            api_key=config.DEEPAI_GATEWAY_KEY,
            base_url=config.DEEPAI_GATEWAY_BASE_URL,
            model=config.DEEPAI_GATEWAY_MODEL or "deepseek-v4.1-flash",
            provider_name="deepai",
        )
    if config.PROVIDER == "antseed" and config.ANTSEED_API_KEY_ENV:
        from .providers.openai_compatible import OpenAICompatibleProvider
        primary = OpenAICompatibleProvider(
            api_key=config.ANTSEED_API_KEY_ENV,
            base_url=config.ANTSEED_BASE_URL,
            model=config.ANTSEED_MODEL or None,
            provider_name="antseed",
            track_cooldown=True,
        )
        fallbacks = _configured_fallbacks(exclude_provider="antseed")
        if fallbacks:
            from .providers.fallback_chain import FallbackProviderChain
            return FallbackProviderChain([primary, *fallbacks])
        return primary
    if config.PROVIDER == "groq" and config.GROQ_API_KEY:
        from .providers.groq import GroqProvider
        return GroqProvider(api_key=config.GROQ_API_KEY)
    if config.PROVIDER == "gemini" and config.GEMINI_API_KEY:
        from .providers.gemini import GeminiProvider
        return GeminiProvider(api_key=config.GEMINI_API_KEY)
    if getattr(config, "DEEPAI_GATEWAY_KEY", ""):
        from .providers.openai_compatible import OpenAICompatibleProvider
        return OpenAICompatibleProvider(
            api_key=config.DEEPAI_GATEWAY_KEY,
            base_url=config.DEEPAI_GATEWAY_BASE_URL,
            model=config.DEEPAI_GATEWAY_MODEL or "deepseek-v4.1-flash",
            provider_name="deepai",
        )
    if config.GROQ_API_KEY:
        from .providers.groq import GroqProvider
        return GroqProvider(api_key=config.GROQ_API_KEY)
    if config.GEMINI_API_KEY:
        from .providers.gemini import GeminiProvider
        return GeminiProvider(api_key=config.GEMINI_API_KEY)
    custom_only = _configured_fallbacks(exclude_provider="antseed")
    if custom_only:
        if len(custom_only) > 1:
            from .providers.fallback_chain import FallbackProviderChain
            return FallbackProviderChain(custom_only)
        return custom_only[0]
    # C2: no real provider could be built and mock was not explicitly
    # chosen — fail loudly instead of silently serving canned mock
    # answers. The message names the fix; callers surface it as a
    # failed task (browser path: _run_task_impl except; chat path:
    # conversational except; research path: _run_research_http), never
    # as a mock reply. Explicit mock (NAVIGATOR_PROVIDER=mock, or a
    # runtime mock selection) still returns MockProvider above.
    raise ProviderUnavailable(
        "No planner provider is configured: no LLM API key is set "
        "(DEEPAI_GATEWAY_KEY, GROQ_API_KEY, GEMINI_API_KEY, or "
        "ANTSEED_API_KEY) and no provider was explicitly selected. "
        "Configure a real provider in Settings → Provider, or set "
        "NAVIGATOR_PROVIDER=mock explicitly to use the mock provider "
        "for tests. No canned mock answer was given."
    )


def _real_planner(record: TaskRecord):
    instruction = record.instruction
    provider = _provider_for_config()

    def planner(_instr: str, payload: Any, history: list[dict[str, Any]], working_memory: Optional[dict[str, Any]] = None):
        from .planner import plan_from_observation
        from .privacy import PrivacyFilteredPayload
        pf = PrivacyFilteredPayload(**payload) if isinstance(payload, dict) else payload
        # Stream D (§8 / Phase 2 H1): the planner must see the live
        # extension state, not plan browser steps blind. Read the socket
        # set now (a copy of working_memory — the caller's dict is never
        # mutated) so build_prompt states it as a trusted directive.
        wm = dict(working_memory or {})
        wm["extension_connected"] = bool(getattr(real_hub, "extension_sockets", None))
        # Stream 1 (B1): the retrieval legs for this task, selected
        # now from the task's objective + live capability state
        # (availability verified at selection time — an unavailable
        # leg is never selected as if available). A browser task
        # selects the extension leg only; a disconnected extension
        # selects nothing, and plan_from_observation then refuses
        # any browser-action plan. Computed here (not left to
        # plan_from_observation's fallback) so the selection is the
        # one made at the start of the turn, from this record.
        try:
            from .adaptive_retrieval import select_methods_for_task

            _methods, _avail = select_methods_for_task(
                instruction=instruction,
                url=getattr(pf, "url", "") or None,
                interactive=bool(getattr(record, "is_browser_task", False)),
            )
            wm["retrieval_methods"] = [m.value for m in _methods]
            wm["retrieval_availability"] = _avail
        except Exception:
            pass
        # exclude_none keeps the WebSocket payload aligned with the TS contract:
        # unset optional params are omitted, never serialized as JSON null.
        res = plan_from_observation(instruction=instruction, payload=pf, provider=provider, history=history, working_memory=wm, allowed_domains=(working_memory or {}).get("allowed_domains")).model_dump(by_alias=True, exclude_none=True)
        from .providers.limits import provider_logger as _prov_logger
        _prov_logger.info(
            "PLANNER_PROVIDER task_id=%s provider=%s model=%s",
            record.task_id,
            getattr(provider, "last_provider", None) or (provider.name() if hasattr(provider, "name") else type(provider).__name__),
            getattr(provider, "last_model", "") or getattr(provider, "_model", "") or "unknown",
        )
        return res

    return planner
