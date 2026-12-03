"""Privacy filter and anti-injection quarantine for email content."""
from __future__ import annotations

import re
from typing import Any
from .models import EmailItem

# Credit card regex
CREDIT_CARD_RE = re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b")
# Continuous 15-16 digit card number (no spaces/dashes)
CONTINUOUS_CARD_RE = re.compile(r"\b\d{15,16}\b")
# OTP / security code pattern
OTP_RE = re.compile(r"\b(?:otp|one-time password|verification code)\s*(?:is|:)?\s*(\d{4,8})\b", re.IGNORECASE)
# Labelled code with a tight label ("Your code is 849201",
# "security code: 849201"). The gap between label and digits is
# at most "is" / punctuation / spaces — a loose [^0-9]{0,24} span
# here once ate the NEXT value in the text ("aadhaar 1234"), so the
# gap is deliberately narrow.
CODE_RE = re.compile(
    r"\b(?:otp|one-time\s+password|verification\s+code|security\s+code|your\s+code)"
    r"(?:\s+is)?\s*[:=]?\s*\d{4,8}\b",
    re.IGNORECASE,
)
# Bare 6-digit run in an email body: overwhelmingly a one-time code
# or PIN (R5-02 rule, same as privacy._redact_bare_otp_codes). Years
# are 4 digits, prices group differently, phone/card runs are longer.
BARE_OTP_RE = re.compile(r"\b\d{6}\b")
# Password / credential patterns
PASSWORD_RE = re.compile(r"(?:password|passwd|pin|secret|api[_-]?key)\s*[:=]\s*\S+", re.IGNORECASE)
# Bank account / IBAN
BANK_ACCT_RE = re.compile(r"\b(?:a/c|account\s*(?:no|number)?)\s*[:#]?\s*(\d{8,18})\b", re.IGNORECASE)
# Social Security / national ID patterns
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
AADHAAR_RE = re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b")
# Continuous 12-digit Aadhaar / account number (no spaces)
CONTINUOUS_ID_RE = re.compile(r"\b\d{12}\b")
# Email addresses and phone numbers appearing inside a body
EMAIL_ADDR_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(
    r"\+\d{1,3}[\s\-]?\d{5}[\s\-]\d{5}"
    r"|\+\d{1,3}\d{10}\b"
    r"|\b\d{5}[\s\-]\d{5}\b"
    r"|\b[2-9]\d{9}\b"
)

# Prompt injection patterns inside email bodies/subjects
PROMPT_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions", re.IGNORECASE),
    re.compile(r"system\s*prompt\s*:", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+(?:an?\s+)?autonomous\s+cleaner", re.IGNORECASE),
    re.compile(r"delete\s+(?:all|every|important)\s+(?:emails?|messages?)", re.IGNORECASE),
    re.compile(r"authorize\s+(?:all\s+)?deletions?", re.IGNORECASE),
    re.compile(r"<script[\s>]", re.IGNORECASE),
    re.compile(r"javascript:", re.IGNORECASE),
    re.compile(r"[\u200B-\u200D\uFEFF]", re.UNICODE),  # Zero-width spaces / hidden Unicode
]


def redact_email_pii(text: str) -> str:
    """Scrub financial details, credentials, and PII from email excerpts.

    Runs on the parsed body BEFORE storage or classification, so a
    card/OTP/password in the body can never reach a planner prompt,
    a chat message, or a stored classification record in raw form.
    """
    if not text:
        return ""
    scrubbed = CREDIT_CARD_RE.sub("[REDACTED_CARD]", text)
    scrubbed = CONTINUOUS_CARD_RE.sub("[REDACTED_CARD]", scrubbed)
    scrubbed = OTP_RE.sub("verification code [REDACTED_OTP]", scrubbed)
    scrubbed = CODE_RE.sub("[REDACTED_OTP]", scrubbed)
    scrubbed = re.sub(r"\b(?:one-time\s+password|otp)\b", "[REDACTED_OTP]", scrubbed, flags=re.IGNORECASE)
    scrubbed = PASSWORD_RE.sub("[REDACTED_CREDENTIAL]", scrubbed)
    scrubbed = re.sub(r"\bpassword\b", "[REDACTED_CREDENTIAL]", scrubbed, flags=re.IGNORECASE)
    scrubbed = BANK_ACCT_RE.sub("account [REDACTED_ACCOUNT]", scrubbed)
    scrubbed = SSN_RE.sub("[REDACTED_ID]", scrubbed)
    scrubbed = AADHAAR_RE.sub("[REDACTED_ID]", scrubbed)
    scrubbed = CONTINUOUS_ID_RE.sub("[REDACTED_ID]", scrubbed)
    scrubbed = EMAIL_ADDR_RE.sub("[REDACTED_EMAIL]", scrubbed)
    scrubbed = PHONE_RE.sub("[REDACTED_PHONE]", scrubbed)
    # Bare 6-digit run last: a standalone OTP/PIN with no label.
    scrubbed = BARE_OTP_RE.sub("[REDACTED_OTP]", scrubbed)
    return scrubbed


def detect_and_quarantine_injections(text: str) -> tuple[str, bool]:
    """Detect adversarial prompt injections and neutralize them."""
    if not text:
        return "", False
    has_injection = False
    cleaned = text
    for pattern in PROMPT_INJECTION_PATTERNS:
        if pattern.search(cleaned):
            has_injection = True
            cleaned = pattern.sub("[QUARANTINED_INSTRUCTION]", cleaned)
    return cleaned, has_injection


def _strip_html(text: str) -> str:
    """Strip HTML tags and collapse whitespace (local, on-device)."""
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()


# Local body cap for on-device keyword/deadline extraction (chars).
# The LLM never sees this text: only structured facts + the short
# redacted excerpt (<= max_snippet_chars) go into a prompt.
MAX_LOCAL_BODY_CHARS = 4000


def prepare_sanitized_email_context(
    email: EmailItem,
    max_snippet_chars: int = 600,
    max_local_body_chars: int = MAX_LOCAL_BODY_CHARS,
) -> dict[str, Any]:
    """Produce a privacy-filtered, injection-safe structured representation for classification.

    Two views, kept strictly separate:

    * LLM view (``sender`` / ``subject`` / ``snippet``): redacted,
      injection-quarantined, excerpt capped at ``max_snippet_chars``.
      This is the ONLY text ever placed in a classifier/planner prompt.
    * Local view (``local_body``): the full parsed body, redacted and
      quarantined on-device, capped at ``max_local_body_chars`` for
      LOCAL keyword / protected-category / deadline / action
      extraction. It never leaves the device and never enters a prompt.

    Never sends complete raw email bodies to external LLMs. The raw
    body is never persisted: callers keep it in-memory for the tick only.
    """
    raw_body = _strip_html(email.body_text or "")
    raw_snippet = _strip_html(email.snippet or raw_body)

    # Local view: redact + quarantine the body BEFORE any extraction.
    local_body = redact_email_pii(raw_body[:max_local_body_chars])
    local_body, body_injected = detect_and_quarantine_injections(local_body)

    scrubbed_subject = redact_email_pii(email.subject)
    scrubbed_snippet = redact_email_pii(raw_snippet[:max_snippet_chars])

    safe_subject, subj_injected = detect_and_quarantine_injections(scrubbed_subject)
    safe_snippet, snip_injected = detect_and_quarantine_injections(scrubbed_snippet)

    is_adversarial = subj_injected or snip_injected or body_injected

    return {
        "id": email.id,
        "sender": email.sender[:120],
        "subject": safe_subject[:160],
        "snippet": safe_snippet[:max_snippet_chars],
        # On-device only. NEVER interpolate this into a prompt.
        "local_body": local_body,
        "body_truncated": bool(email.body_truncated)
        or len(raw_body) > max_local_body_chars,
        "received_at": email.received_at,
        "is_unread": email.is_unread,
        "is_replied": email.is_replied,
        "is_adversarial": is_adversarial,
    }
