"""Intelligent Email Classification using LLM inference with fail-closed safety guards."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from .models import EmailClassificationResult, EmailItem
from .privacy import prepare_sanitized_email_context

logger = logging.getLogger(__name__)

# Strict protected category heuristic matchers for fail-closed safety overrides
FINANCIAL_PATTERNS = re.compile(
    r"\b(?:bank|credit\s*card|debit\s*card|transaction|txn|statement|balance|wire\s*transfer|"
    r"deposit|withdrawal|payment\s*received|invoice|receipt|hdfc|sbi|icici|chase|wells\s*fargo|"
    r"paypal|stripe|tax|irs)\b",
    re.IGNORECASE,
)
SECURITY_PATTERNS = re.compile(
    r"\b(?:security\s*alert|password\s*reset|unauthorized|new\s*login|sign-in\s*from|2-step|"
    r"two-factor|verification\s*code|suspicious\s*activity|account\s*recovery|compromised)\b",
    re.IGNORECASE,
)
EDUCATION_PATTERNS = re.compile(
    r"\b(?:university|college|semester|exam(?:ination)?|curriculum|registrar|dean|bursar|"
    r"grade|transcript|admission|academic|faculty|enrollment|degree)\b|\.edu\b",
    re.IGNORECASE,
)
RECRUITMENT_PATTERNS = re.compile(
    r"\b(?:recruiter|recruitment|interview|internship|job\s*opportunity|offer\s*letter|"
    r"job\s*offer|offer\s*of\s*employment|"
    r"application\s*status|hiring|talent\s*acquisition|assessment\s*link|coding\s*test|"
    r"shortlist(?:ed|ing|s)?)\b",
    re.IGNORECASE,
)
PERSONAL_PATTERNS = re.compile(
    r"\b(?:dad|mom|sister|brother|friend|family|hey\s+there|how\s+are\s+you|coffee|dinner|"
    r"handover|catch\s*up|personal)\b",
    re.IGNORECASE,
)
DEADLINE_PATTERNS = re.compile(
    r"\b(?:deadline|due\s+date|before|by|closes\s+on|until|expires\s+on|"
    r"scheduled\s+(?:for|on)|interview\s+on|starts?\s+(?:on|at))\s*[:=]?\s*"
    r"([a-zA-Z0-9\s,–\-:]+?(?:am|pm|midnight|\d{4}|tomorrow|friday|monday|tuesday|wednesday|thursday|saturday|sunday))",
    re.IGNORECASE,
)


def _detect_protected_subcategory(sender: str, subject: str, snippet: str) -> Optional[tuple[str, str]]:
    """Return (subcategory, reason) if content strictly falls into a protected class."""
    combined = f"{sender} {subject} {snippet}"
    if FINANCIAL_PATTERNS.search(combined):
        return ("financial", "Financial or banking communication (protected).")
    if SECURITY_PATTERNS.search(combined):
        return ("security", "Account security or authentication alert (protected).")
    # Recruitment BEFORE education: a recruitment mail that merely
    # mentions "college" ("your college internship policy and NOC"
    # in the HackerRank screen invite) must not be mislabelled
    # education. A pure academic mail has no recruitment words, so it
    # still lands on education below.
    if RECRUITMENT_PATTERNS.search(combined):
        return ("recruitment", "Recruitment, job opportunity, or interview invitation (protected).")
    if EDUCATION_PATTERNS.search(combined):
        return ("education", "Educational or university announcement (protected).")
    if PERSONAL_PATTERNS.search(combined):
        return ("personal", "Direct personal or team communication (protected).")
    return None


def _extract_deadline(text: str) -> Optional[str]:
    """Extract a deadline phrase. Stream C: callers pass subject +
    snippet + the locally-redacted body (``local_body``) — a deadline
    that exists ONLY in the body must still be found. The text here
    is already redacted/quarantined on-device; it never goes to the LLM."""
    match = DEADLINE_PATTERNS.search(text)
    if match:
        extracted = match.group(0).strip()
        # Clean up punctuation
        extracted = re.sub(r"[\.\,\;]+$", "", extracted)
        return extracted[:60]
    return None


def _local_text(sanitized: dict[str, Any]) -> str:
    """On-device text for local detection: subject + LLM excerpt +
    redacted body. NEVER interpolated into a prompt."""
    return (
        f"{sanitized.get('subject', '')} "
        f"{sanitized.get('snippet', '')} "
        f"{sanitized.get('local_body', '')}"
    )


CLASSIFIER_PROMPT = """You are PrivAgent's Email Intelligence Classifier.
Analyze the following email metadata and categorize it into ONE of three categories:
1. "unnecessary": Promotional campaigns, marketing newsletters, repetitive automated notifications, bulk marketing, unwanted subscriptions.
2. "important": University/college communication, job opportunities/recruitment, interview invitations, assessment deadlines, internship updates, banking/financial statements, security alerts, personal communication, messages requiring user response or containing deadlines.
3. "uncertain": Unknown senders, ambiguous content, or insufficient context.

Rules:
- Protected categories (banking, security, university, jobs, personal, deadlines) must NEVER be marked "unnecessary".
- If unsure, choose "uncertain".

Respond strictly with valid JSON conforming to this schema:
{
  "category": "unnecessary" | "important" | "uncertain",
  "subcategory": "promotional" | "newsletter" | "notification" | "recruitment" | "interview" | "education" | "financial" | "security" | "personal" | "unknown",
  "importance_score": float between 0.0 and 1.0,
  "unnecessary_confidence": float between 0.0 and 1.0,
  "reasoning": "concise explanation of classification",
  "deadline": "extracted deadline string or null",
  "required_action": "required user response/action or null",
  "recommended_action": "recommended next step"
}

EMAIL TO CLASSIFY:
Sender: {sender}
Subject: {subject}
Snippet: {snippet}
"""


def _invoke_llm_provider(prompt: str) -> str | None:
    """Call the LLM provider once for classification.

    Returns ``None`` when the LLM path is deliberately not attempted
    (the pytest deterministic stub — ``PYTEST_CURRENT_TEST`` set or
    ``pytest`` imported). Any other outcome means the LLM *was*
    attempted: a (possibly empty) raw reply string. A provider
    failure raises here; the caller treats that as a degraded
    classification, never as a silent skip. Tests exercise the real
    parse/fallback path by monkeypatching this function — the stub
    above is bypassed entirely when it is patched.
    """
    import os, sys
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return None  # Deterministic test mode: no LLM attempted.
    from app.providers import get_provider
    provider = get_provider()
    if hasattr(provider, "chat_call"):
        return provider.chat_call(
            prompt,
            system_prompt="You are a strict, precise JSON email classification engine.")
    if hasattr(provider, "chat"):
        return provider.chat(prompt)
    if hasattr(provider, "generate_text"):
        return provider.generate_text(prompt)
    return ""


def _parse_llm_json(raw_response: str) -> dict[str, Any] | None:
    """Extract and parse the JSON object from one LLM reply.

    Returns the parsed dict when it carries a ``category`` key, else
    ``None``. A greeting (\"Hello! How can I help?\") or any other
    non-JSON reply returns ``None`` — the caller decides whether to
    retry or degrade; nothing here falls back silently.
    """
    try:
        json_str = (raw_response or "").strip()
        if "```json" in json_str:
            json_str = json_str.split("```json", 1)[1].split("```", 1)[0].strip()
        elif "```" in json_str:
            json_str = json_str.split("```", 1)[1].split("```", 1)[0].strip()
        elif "{" in json_str:
            start = json_str.find("{")
            end = json_str.rfind("}")
            if start != -1 and end != -1:
                json_str = json_str[start : end + 1]
        parsed = json.loads(json_str)
        if isinstance(parsed, dict) and "category" in parsed:
            return parsed
        return None
    except Exception:
        return None


# M5: the second-chance prompt after a non-JSON reply. The live
# failure was a greeting instead of JSON; telling the model, plainly,
# that only JSON is wanted recovers most of those turns without
# paying for a third attempt.
_JSON_ONLY_REPROMPT = (
    "\n\nYour previous reply was not valid JSON. Reply with JSON only — "
    "no greeting, no explanation, no markdown fences, just the JSON object."
)


def _classify_with_llm_or_fallback(sanitized: dict[str, Any]) -> dict[str, Any]:
    """Call the LLM provider to classify the email, with robust JSON parsing.

    The prompt carries ONLY the LLM view (sender / subject / redacted
    excerpt <= 600 chars). The redacted body (``local_body``) is used
    solely by the deterministic fallback below, on-device.

    H6 — degraded classification is NEVER trash-eligible. Every
    dict this function returns carries ``classifier_degraded``:
    True when the LLM was attempted and did not yield a usable
    classification (provider failure, empty reply, or a non-JSON
    reply such as a greeting). A degraded result's *unnecessary*
    verdicts are capped to ``uncertain`` right here in the
    fallback branches (and again in :func:`classify_email` as a
    belt-and-braces cap), so no caller — including
    ``cleanup_executor.evaluate_and_execute_cleanup``, which only
    trashes ``category == "unnecessary"`` with confidence >= 0.80
    — can trash a mail on a degraded verdict. The deterministic
    (non-degraded) fallback keeps its verdicts: a promo the
    keyword path identifies with no LLM involved is still
    ``unnecessary``. The protected-category branch is NOT capped:
    it is deterministic keyword matching, not LLM output, and
    ``classify_email``'s protected fast path returns ``important``
    for the same mail before the LLM is ever consulted.
    """
    prompt = (
        CLASSIFIER_PROMPT
        .replace("{sender}", str(sanitized.get("sender", "")))
        .replace("{subject}", str(sanitized.get("subject", "")))
        .replace("{snippet}", str(sanitized.get("snippet", "")))
    )

    # Degraded when the LLM was attempted and produced no usable
    # classification. NOT degraded when the LLM was never attempted
    # (pytest deterministic stub returns None) — that is the
    # pinned deterministic-fallback mode, not a production failure.
    degraded = False
    raw_response: str | None = None
    parsed: dict[str, Any] | None = None
    try:
        raw_response = _invoke_llm_provider(prompt)
    except Exception as exc:
        logger.warning("LLM classification failed: %s; using deterministic safety fallback", exc)
        degraded = True

    if raw_response:
        parsed = _parse_llm_json(raw_response)
        if parsed is None:
            # M5: one retry with a "JSON only" re-prompt. A greeting
            # (the live failure) is a parse failure, not a verdict —
            # retry once before degrading, so one hiccup does not
            # throw the mail to the keyword fallback.
            logger.warning(
                "LLM classification reply was not usable JSON; retrying once "
                "with a JSON-only re-prompt (raw=%.100s)", raw_response)
            retry_raw: str | None = None
            try:
                retry_raw = _invoke_llm_provider(prompt + _JSON_ONLY_REPROMPT)
            except Exception as exc:
                logger.warning("LLM classification retry failed: %s", exc)
            if retry_raw:
                parsed = _parse_llm_json(retry_raw)
            if parsed is None:
                degraded = True
        if parsed is not None:
            parsed["classifier_degraded"] = False
            return parsed
    elif raw_response is not None:
        # LLM was attempted but replied with nothing usable.
        logger.warning("LLM classification returned an empty reply; using deterministic safety fallback")
        degraded = True

    # Deterministic fallback if LLM is unavailable or unparseable.
    # Detection runs over the locally-redacted body as well as the
    # excerpt, so a protected topic / deadline that exists ONLY in the
    # body is still caught. This text never leaves the device.
    combined = _local_text(sanitized)
    protected = _detect_protected_subcategory(
        sanitized["sender"], sanitized["subject"],
        f"{sanitized['snippet']} {sanitized.get('local_body', '')}",
    )
    if protected:
        subcat, reason = protected
        deadline = _extract_deadline(combined)
        return {
            "category": "important",
            "subcategory": subcat,
            "importance_score": 0.90,
            "unnecessary_confidence": 0.0,
            "reasoning": f"Identified as {subcat}: {reason}",
            "deadline": deadline,
            "required_action": "Review and respond" if subcat in ("recruitment", "interview", "personal") else None,
            "recommended_action": "Review important message",
            "classifier_degraded": degraded,
        }

    # H6: a degraded LLM reply must never produce a trash-eligible
    # verdict. The promo / CI branches below are keyword guesses
    # made because the LLM failed — cap them at uncertain (low
    # importance, zero unnecessary-confidence, "Review"), so the
    # cleanup executor's category + confidence gates both refuse.
    # Non-degraded (deterministic-mode) promos keep their
    # unnecessary verdict — see the module note above.
    if degraded:
        return {
            "category": "uncertain",
            "subcategory": "unknown",
            "importance_score": 0.50,
            "unnecessary_confidence": 0.0,
            "reasoning": "Classification degraded: the LLM did not return a usable reply, "
                         "so no trash-eligible verdict is given; user review required.",
            "deadline": _extract_deadline(combined),
            "required_action": None,
            "recommended_action": "Review",
            "classifier_degraded": True,
        }

    # Check for promotional / newsletter. H6: bare "offer" was
    # removed from this pattern — it fires on "job offer" /
    # "offer letter" mails too, and those are caught by the
    # protected recruitment guard above, but a bare "offer" with no
    # sale/discount context must not look promotional at all. An
    # offer is promo only with sale / discount / % off / deal /
    # promotion / promo wording present.
    if re.search(r"\b(?:sale|discount|\d+%\s*off|newsletter|digest|unsubscribe|deals?|promotion|promo)\b", combined, re.IGNORECASE):
        return {
            "category": "unnecessary",
            "subcategory": "promotional" if "sale" in combined.lower() or "off" in combined.lower() else "newsletter",
            "importance_score": 0.05,
            "unnecessary_confidence": 0.95,
            "reasoning": "Automated marketing campaign or promotional newsletter.",
            "deadline": None,
            "required_action": None,
            "recommended_action": "Eligible for Trash cleanup",
            "classifier_degraded": False,
        }

    # Check for repetitive automated CI/pipeline
    if re.search(r"\b(?:pipeline|build\s*passed|build\s*failed|ci/cd|commit\s*by|gitlab|github\s*action)\b", combined, re.IGNORECASE):
        return {
            "category": "unnecessary",
            "subcategory": "notification",
            "importance_score": 0.10,
            "unnecessary_confidence": 0.90,
            "reasoning": "Repetitive automated CI/CD pipeline notification.",
            "deadline": None,
            "required_action": None,
            "recommended_action": "Eligible for Trash cleanup",
            "classifier_degraded": False,
        }

    # Default to uncertain
    return {
        "category": "uncertain",
        "subcategory": "unknown",
        "importance_score": 0.50,
        "unnecessary_confidence": 0.0,
        "reasoning": "Ambiguous sender or insufficient context to determine importance safely.",
        "deadline": None,
        "required_action": None,
        "recommended_action": "User review recommended",
        "classifier_degraded": degraded,
    }


_CLASSIFICATION_CACHE: dict[str, EmailClassificationResult] = {}


def classify_email(email: EmailItem) -> EmailClassificationResult:
    """Classify an email with strict fail-closed safety guards against false deletions."""
    # Cache key includes a body fingerprint: two mails with the same
    # subject/snippet but different bodies must not share a verdict.
    import hashlib

    _body_fp = hashlib.sha256((email.body_text or "").encode("utf-8", "ignore")).hexdigest()[:12]
    cache_key = f"{email.id}::{email.sender}::{email.subject}::{email.snippet[:100]}::{_body_fp}"
    if cache_key in _CLASSIFICATION_CACHE:
        return _CLASSIFICATION_CACHE[cache_key]

    sanitized = prepare_sanitized_email_context(email)

    # 1. Adversarial Injection Guard: Fail-closed to uncertain if injection detected
    if sanitized.get("is_adversarial"):
        res = EmailClassificationResult(
            category="uncertain",
            subcategory="security",
            importance_score=0.95,
            unnecessary_confidence=0.0,
            reasoning="Quarantined: Email content contains suspected prompt injection instructions.",
            deadline=None,
            required_action="Inspect email safely; agent commands in email body were blocked.",
            recommended_action="Inspect with caution (do not execute untrusted commands)",
        )
        _CLASSIFICATION_CACHE[cache_key] = res
        return res

    # 1.5 Fast-Path Protected Category Safeguard:
    # If content strictly matches protected classes (financial, security, education, recruitment, personal),
    # immediately classify as important without incurring a 3-second remote LLM call per email.
    # Stream C: the check runs over the locally-redacted BODY too —
    # a recruitment/interview mail whose keywords live only in the
    # body must not slip past this guard.
    _local = _local_text(sanitized)
    protected_early = _detect_protected_subcategory(
        sanitized["sender"], sanitized["subject"],
        f"{sanitized['snippet']} {sanitized.get('local_body', '')}",
    )
    if protected_early:
        prot_subcat, prot_reason = protected_early
        deadline = _extract_deadline(_local)
        res = EmailClassificationResult(
            category="important",
            subcategory=prot_subcat,
            importance_score=0.92,
            unnecessary_confidence=0.0,
            reasoning=f"Protected category safeguard ({prot_subcat}): {prot_reason}",
            deadline=deadline,
            required_action="Review and respond" if prot_subcat in ("recruitment", "interview", "personal") or deadline else None,
            recommended_action="Review important message",
        )
        _CLASSIFICATION_CACHE[cache_key] = res
        return res

    # 2. Run LLM or high-fidelity fallback classifier
    raw_result = _classify_with_llm_or_fallback(sanitized)

    cat = str(raw_result.get("category", "uncertain")).lower()
    if cat not in ("unnecessary", "important", "uncertain"):
        cat = "uncertain"
    # H6: True when _classify_with_llm_or_fallback's LLM attempt
    # produced no usable classification (provider failure, empty
    # reply, non-JSON greeting). The flag lives on the internal
    # dict only — EmailClassificationResult (models.py, owned
    # elsewhere) has no such field, so the degraded signal is
    # surfaced here as the capped verdict + reasoning text.
    degraded = bool(raw_result.get("classifier_degraded"))

    subcat = str(raw_result.get("subcategory", "unknown")).lower()
    imp_score = max(0.0, min(1.0, float(raw_result.get("importance_score", 0.0))))
    unnec_conf = max(0.0, min(1.0, float(raw_result.get("unnecessary_confidence", 0.0))))
    reasoning = str(raw_result.get("reasoning", "")).strip() or "Standard classification."
    deadline = raw_result.get("deadline")
    req_action = raw_result.get("required_action")
    rec_action = str(raw_result.get("recommended_action", "Review email")).strip()

    # Deadline auto-detection fallback if not extracted by LLM
    # (runs over the locally-redacted body too).
    combined_text = _local_text(sanitized)
    if not deadline:
        deadline = _extract_deadline(combined_text)

    # 3. CRITICAL FAIL-CLOSED SAFETY GUARD: Zero False Deletions
    # If content matches protected categories, it CANNOT be unnecessary!
    # (Body-aware: the protected check includes the redacted body.)
    protected = _detect_protected_subcategory(
        sanitized["sender"], sanitized["subject"],
        f"{sanitized['snippet']} {sanitized.get('local_body', '')}",
    )
    if protected:
        prot_subcat, prot_reason = protected
        if cat == "unnecessary":
            logger.warning(
                "FAIL-CLOSED OVERRIDE: Email '%s' was predicted unnecessary but matches protected category %s. Overriding to important.",
                sanitized["subject"][:50],
                prot_subcat,
            )
            cat = "important"
            subcat = prot_subcat
            imp_score = max(imp_score, 0.85)
            unnec_conf = 0.0
            reasoning = f"[Safety override: Protected category] {prot_reason}"

    # If confidence in unnecessary is below 0.80, fail-closed to uncertain
    if cat == "unnecessary" and unnec_conf < 0.80:
        cat = "uncertain"
        reasoning = f"Confidence {unnec_conf:.2f} is below 0.80 threshold; classified as uncertain."

    # H6 belt-and-braces cap: a degraded verdict (LLM attempted, no
    # usable reply) can never be trash-eligible, whatever fallback
    # branch produced it. _classify_with_llm_or_fallback already
    # caps degraded unnecessary verdicts at uncertain; this second
    # cap covers any future fallback branch that returns
    # unnecessary while degraded. Placed before the deadline guard
    # so a degraded verdict is never promoted to important either.
    if degraded and cat == "unnecessary":
        cat = "uncertain"
        unnec_conf = 0.0
        imp_score = min(imp_score, 0.50)
        rec_action = "Review"
        reasoning = f"[Degraded classification: LLM gave no usable reply] {reasoning}"

    # If it has a deadline or required response, it must be important —
    # EXCEPT for marketing mail: a sale that "ends by Friday" carries
    # an auto-detected "deadline" that is a promo end date, not a user
    # deadline, and flipping it to important spams deadline alerts for
    # adverts (verified live in probe: promo "ends by Friday" came out
    # important/promotional). Promos stay unnecessary — still
    # fail-closed, since only >=80% confidence promos are deletable
    # and protected categories can never be unnecessary (guard above).
    if (deadline or req_action) and cat == "unnecessary" and subcat not in ("promotional", "newsletter"):
        cat = "important"
        unnec_conf = 0.0
        reasoning = f"[Safety override: Contains deadline/action] {deadline or req_action}"

    result = EmailClassificationResult(
        category=cat,
        subcategory=subcat,  # type: ignore[arg-type]
        importance_score=imp_score,
        unnecessary_confidence=unnec_conf,
        reasoning=reasoning,
        deadline=deadline,
        required_action=req_action,
        recommended_action=rec_action,
        # M5: the degraded flag survives onto the result (and from
        # there onto the persisted classification record) — a capped
        # uncertain verdict that looks identical to a confident one
        # would hide the LLM failure from every later reader.
        classifier_degraded=degraded,
    )
    _CLASSIFICATION_CACHE[cache_key] = result
    return result
