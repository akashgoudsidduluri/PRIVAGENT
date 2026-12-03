"""Privacy layer — redacts sensitive values BEFORE any model payload exists.

Fail-closed: internal redactors raise through; classify_and_redact wraps only
the assembly step so a crash anywhere yields PrivacyViolation, never a
partially-redacted payload.

Data minimization covers more than form values: URLs and page titles routinely
carry session tokens, emails and API keys in query strings. Those are scrubbed
here too, and screenshots are withheld unless explicitly opted in.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import IntEnum
from threading import Lock
from collections import deque
import logging
import time
from typing import Any, Optional
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from pydantic import BaseModel

from . import config
from .contracts import AxNode, BrowserObservation, InteractiveElement, PrivacyDecision, PrivacyViolation

logger = logging.getLogger("navigator.privacy")

import re

MAX_NAME_LEN = 120
MAX_TITLE_LEN = 200
MAX_URL_LEN = 2048
REDACTED = "[REDACTED]"
_privacy_lock = Lock()
_privacy_counts = {"observations": 0, "redactedObservations": 0, "screenshotsWithheld": 0}
_privacy_events: deque[dict[str, Any]] = deque(maxlen=100)


def privacy_counters() -> dict[str, int]:
    with _privacy_lock:
        return dict(_privacy_counts)


def privacy_events() -> list[dict[str, Any]]:
    with _privacy_lock:
        return list(reversed(_privacy_events))


class Sensitivity(IntEnum):
    PUBLIC = 0
    INTERNAL = 1
    RESTRICTED_PII = 2
    CREDENTIAL = 3


_PRIVATE_KEY = re.compile(r"(?:password|passwd|secret|token|api[_-]?key|cookie|authorization|credential|otp|cvv|ssn|aadhaar|account[_-]?number|screenshot|base64|raw[_-]?html)", re.I)
_PII_VALUE = re.compile(r"\b(?:[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}|\+?\d[\d -]{8,}\d)\b")


def classify_sensitivity(value: str, key: str = "") -> Sensitivity:
    """Conservative pattern classification for persistence decisions."""
    if _PRIVATE_KEY.search(key) or any(PATTERNS[name].search(value) for name in
                                   ("api_key", "jwt", "aws_key", "slack_token", "private_key", "sensitive_kv")):
        return Sensitivity.CREDENTIAL
    if _PII_VALUE.search(value) or PATTERNS["credit_card"].search(value) or PATTERNS["ssn"].search(value):
        return Sensitivity.RESTRICTED_PII
    return Sensitivity.INTERNAL if value.strip() else Sensitivity.PUBLIC


def scrub_persistent(value: Any, key: str = "", depth: int = 0) -> Any:
    """Fail closed for known sensitive fields and redact PII in episodic records.

    Stream C: also masks bare 6-digit runs (OTP/PIN-shaped, R5-02)
    OUTSIDE URLs — a bare OTP in a task message, a chat reply, or a
    working-context label must not persist plaintext. URLs are held
    out first so a 6-digit order/product id in a path still works.
    """
    if depth > 15:
        raise ValueError("persistent payload nesting exceeds privacy limit")
    if _PRIVATE_KEY.search(key):
        return REDACTED
    if isinstance(value, dict):
        return {str(k): scrub_persistent(v, str(k), depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_persistent(item, key, depth + 1) for item in value[:1000]]
    if isinstance(value, str):
        return _redact_bare_otp_outside_urls(
            _PII_VALUE.sub(REDACTED, _redact_text(redact_text_urls(value), 100_000))
        )
    if value is None or isinstance(value, (int, float, bool)):
        return value
    raise ValueError("unsupported persistent payload type")


def _redact_bare_otp_outside_urls(text: str) -> str:
    """Mask standalone 6-digit runs, leaving URLs untouched."""
    if not text:
        return text
    parts = URL_IN_TEXT_RE.split(text)
    urls = URL_IN_TEXT_RE.findall(text)
    out = [_redact_bare_otp_codes(p) for p in parts]
    result = out[0]
    for url, piece in zip(urls, out[1:]):
        result += url + piece
    return result

SENSITIVE_INPUT_TYPES = {"password", "hidden"}
SENSITIVE_NAME_PATTERNS = re.compile(
    r"\b("
    r"password|passwd|pwd|token|secret|api[_\s]?key|apikey|"
    r"credit[_\s]?card|creditcard|card[_\s]?number|cvv|cvc|ssn|social[_\s]?security|"
    r"pin|pincode|auth|authentication|bearer|private[_\s]?key|otp|one[_\s-]?time|session[_\s]?id|"
    r"cookie|authorization|security[_\s]?code|routing[_\s]?number|iban|"
    r"bank[_\s]?account|upi[_\s]?id"
    r")\b",
    re.IGNORECASE,
)


def _is_sensitive_name(name: Optional[str]) -> bool:
    if not name:
        return False
    return bool(SENSITIVE_NAME_PATTERNS.search(name))

# Query-string keys whose values must never leave the host.
SENSITIVE_QUERY_KEYS = re.compile(
    r"^(?:"
    r"(?:access|id|refresh|session|auth|user|csrf|xsrf|verification)_?token|"
    r"token|api_?(?:key|secret)|key|secret|client_?secret|"
    r"password|passwd|pwd|auth|authorization|session|session_?id|sid|"
    r"sig|signature|code|otp|email|user|username|login|"
    r"card|cc|pan|cvv|cvc|ssn|pin"
    r")$",
    re.IGNORECASE,
)

_SAFE_SCREENSHOT_RE = re.compile(
    r"^data:image/(?:jpeg|jpg|png|webp|gif);base64,[A-Za-z0-9+/=\s]+$",
    re.IGNORECASE,
)
URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)

PATTERNS = {
    "credit_card": re.compile(r"\b(?:\d[ -]*?){13,16}\b"),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "api_key": re.compile(
        r"(?:bearer\s+[a-zA-Z0-9_\-\.]{16,}"
        r"|(?:ghp|gho|glpat|sk_live_|sk_test_|rk_live_|AIza)[a-zA-Z0-9_\-\.]{12,}"
        r"|\bsk-[a-zA-Z0-9_\-\.]{16,})",
        re.IGNORECASE,
    ),
    "jwt": re.compile(r"\beyJ[a-zA-Z0-9_\-]+\.[a-zA-Z0-9_\-]+\.[a-zA-Z0-9_\-]+\b"),
    "aws_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    "private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "email": re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    # Phone numbers. A phone is PII: it must never reach the planner or
    # the cloud. The country-code branches REQUIRE the "+" (or a
    # separator after the code) — a bare 11-13 digit run is an order
    # ID or a UUID tail, not a phone. The bare-10-digit branch is
    # scoped to mobiles (area code 2-9); the planner never needs the
    # digits (only that a phone exists). The credit-card pattern above
    # already covers 13-16 digit runs, so this does not overlap it.
    "phone": re.compile(
        r"\+\d{1,3}[\s\-]?\d{5}[\s\-]\d{5}"          # +91 98765 43210
        r"|\+\d{1,3}\d{10}\b"                        # +919876543210
        r"|\b\d{1,3}[\s\-]\d{5}[\s\-]\d{5}\b"        # 91 98765 43210
        r"|\(?\d{3}\)?[\s\-]\d{3}[\s\-]\d{4}"        # (555) 123-4567
        r"|\b\d{5}[\s\-]\d{5}\b"                     # 98765 43210
        r"|\b[2-9]\d{9}\b",                          # bare mobile
    ),
    "sensitive_kv": re.compile(
        r"(?i)\b((?:session|auth|access|refresh|id|user|csrf|xsrf)_?token|client_?secret|api_?key|password|passwd|secret)\s*(?:[:=]|\bis\b)\s*([a-zA-Z0-9_\-\.]{8,})"
    ),
    # Stream C: Aadhaar in its spaced/dashed form (4-4-4 with a
    # separator) was missing from PATTERNS. The CONTINUOUS 12-digit
    # form is deliberately NOT here: it also matches a UUID tail
    # ("...-426614174000") and pure-digit order IDs, which
    # test_benign_long_values_survive requires to survive. (Email
    # bodies keep the continuous form in email_intelligence/privacy —
    # a 12-digit run in mail is far more likely an Aadhaar/account
    # number than a UUID tail.)
    "aadhaar": re.compile(r"\b\d{4}[\s\-]\d{4}[\s\-]\d{4}\b"),
    # Continuous 15-16 digit card number (no spaces/dashes).
    "card_continuous": re.compile(r"\b\d{15,16}\b"),
    # Labelled secret with a bare space separator ("Password
    # hunter2-9x7q"). sensitive_kv needs ":" / "=" / "is" between the
    # label and the value, so a space-separated token slipped through
    # — found 2026-11-27 by the live OCR test, where tesseract read
    # "Password hunter2-9x7q" off the pixels and it reached the
    # planner unredacted. The token must be 8+ chars AND contain a
    # digit: "Password requirements" / "Password reset" are words, not
    # secrets, and must survive. The label is kept, the token is
    # redacted (see _redact_text's special case below).
    "labelled_secret": re.compile(
        r"(?i)\b((?:password|passwd|pwd|secret|api[_\s-]?key|auth[_\s-]?token|access[_\s-]?token|client[_\s-]?secret))"
        r"\b[\s:=\-]{0,3}(?=[A-Za-z0-9_\-+/=]*\d)([A-Za-z0-9_\-+/=]{8,})"
    ),
    # R5-02: labelled one-time codes. sensitive_kv needs an 8+ char
    # value, so a 6-digit OTP next to "OTP"/"verification code" slipped
    # through. The label + the 4-8 digit code are redacted together.
    "otp_labelled": re.compile(
        r"(?i)\b(?:otp|one[_\s-]?time(?:\s+pass)?code|verification\s+code)\b[^0-9]{0,24}?\d{4,8}\b"
    ),
    # R5-02: postal street addresses ("221B Baker Street, London
    # NW1 6XE"). A street number + name + suffix, with an optional
    # trailing ", city postcode" tail, is address-shaped even with no
    # label. False positives (a street mentioned in prose) are
    # acceptable: the planner never needs the exact address.
    "postal_address": re.compile(
        r"\b\d{1,5}[A-Za-z]?\s+[A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+){0,2}\s+"
        r"(?:Street|St\.?|Road|Rd\.?|Avenue|Ave\.?|Lane|Ln\.?|Drive|Dr\.?|"
        r"Court|Ct\.?|Place|Pl\.?|Boulevard|Blvd\.?|Way|Close|Square|Sq\.?)"
        r"\b(?:\s*,[^,\n]{0,80})?"
    ),
    # R5-02: UK-style postcodes ("NW1 6XE") are location PII on their
    # own, even when the street part was not matched above.
    "uk_postcode": re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b"),
}


def _has_sensitive_value(val: str) -> bool:
    for pattern in PATTERNS.values():
        if pattern.search(val):
            return True
    return False


# A bare secret with no label and no known prefix: one whitespace-free
# token, 24+ chars, at least two character classes among lower / upper /
# digit. UUIDs are structured identifiers, not secrets; pure digits and
# single-class strings are words or IDs, not keys. This is used ONLY for
# element values, where dropping the value costs the planner nothing
# (the element stays actionable) — never for free page text, where the
# same shape is a git SHA, an MD5 checksum, or a record ID.
_BARE_SECRET_RE = re.compile(r"^[A-Za-z0-9_\-+/=]{24,}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _looks_like_bare_secret(value: str) -> bool:
    v = (value or "").strip()
    if not _BARE_SECRET_RE.match(v) or _UUID_RE.match(v):
        return False
    classes = sum((
        any(c.islower() for c in v),
        any(c.isupper() for c in v),
        any(c.isdigit() for c in v),
    ))
    return classes >= 2


# R5-02: a bare 6-digit run in free text is OTP-shaped. Years are 4
# digits, prices group differently, phone/card runs are longer — a
# standalone 6-digit number on a page is far more often a one-time
# code (or a PIN code, which is location PII) than a value the planner
# needs exactly. Fail closed: mask it. This is deliberately NOT part
# of PATTERNS/_redact_text: that path also redacts URLs, and a 6-digit
# segment in a URL path (an order/product id) must survive so the link
# still works. Apply this helper only to page text, OCR text and
# element values — never to URLs or element names.
_BARE_OTP_RE = re.compile(r"\b\d{6}\b")

# Field names that mark a value as a one-time code / PIN even when the
# digits themselves carry no label.
_OTP_FIELD_NAME_RE = re.compile(
    r"\b(?:otp|one[_\s-]?time|verification|auth(?:entication)?|security)"
    r"(?:\s*(?:code|pin|number))?\b|\b(?:code|pin)\b",
    re.IGNORECASE,
)


def _redact_bare_otp_codes(text: str) -> str:
    """Mask standalone 6-digit runs (bare OTPs / PIN codes) in text."""
    if not text:
        return text
    return _BARE_OTP_RE.sub(REDACTED, text)


def _is_otp_like_value(name: Optional[str], value: str) -> bool:
    """True when *value* is a short all-digit code in an OTP/PIN/code
    field — a one-time code even though no pattern names the digits."""
    v = (value or "").strip()
    if not re.fullmatch(r"\d{4,8}", v):
        return False
    return bool(name and _OTP_FIELD_NAME_RE.search(name))


def _redact_text(value: str, max_len: int) -> str:
    """Mask known secret patterns in free text, then truncate.

    Credential placeholders (``{{CREDENTIAL:domain:kind:label}}``) are
    protected: they are the *only* form a vault credential ever takes
    in a planner payload, so redacting them would break vault
    substitution and teach the planner to invent values instead. The
    placeholder itself carries no secret — only a domain, a kind and
    a label.
    """
    from .vault import CREDENTIAL_PLACEHOLDER_RE

    out = value
    placeholders: list[str] = []

    def _hold(match: "re.Match[str]") -> str:
        placeholders.append(match.group(0))
        return f"\x00CREDENTIAL_PLACEHOLDER_{len(placeholders) - 1}\x00"

    out = CREDENTIAL_PLACEHOLDER_RE.sub(_hold, out)
    for name, pattern in PATTERNS.items():
        if name == "sensitive_kv":
            out = pattern.sub(r"\1: " + REDACTED, out)
        elif name == "labelled_secret":
            out = pattern.sub(r"\1 " + REDACTED, out)
        else:
            out = pattern.sub(REDACTED, out)
    for index, original in enumerate(placeholders):
        out = out.replace(f"\x00CREDENTIAL_PLACEHOLDER_{index}\x00", original)
    return out[:max_len]


def _sensitive_query_key(key: str) -> bool:
    """Match a query key even when it is URL-encoded or array-suffixed."""
    k = unquote_plus(key).strip().lower()
    k = re.sub(r"\[[^\]]*\]$", "", k)  # token[] / token[0]
    return bool(SENSITIVE_QUERY_KEYS.match(k))


def redact_url(url: str) -> str:
    """Strip URL userinfo and mask sensitive query/fragment values.

    Falls back to pattern redaction for unparsable URLs — never returns the
    original unfiltered string.
    """
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return _redact_text(url, MAX_URL_LEN)

    # tel: / sms: URLs exist ONLY to carry a phone number. The digits
    # are the PII, and the planner never needs them — it only needs to
    # know the link is a phone link. Redact the whole number.
    if parts.scheme in ("tel", "sms"):
        return f"{parts.scheme}:{REDACTED}"

    netloc = parts.netloc
    if "@" in netloc:
        # userinfo may be "user:password" — keep only the host.
        netloc = REDACTED + "@" + netloc.rsplit("@", 1)[1]

    def _render_query(raw: str) -> str:
        pairs: list[str] = []
        for piece in raw.split("&"):
            if not piece:
                continue
            key, sep, value = piece.partition("=")
            if not sep:
                pairs.append(key)
                continue
            decoded = unquote_plus(value)
            if _sensitive_query_key(key) or _has_sensitive_value(decoded):
                pairs.append(f"{key}={REDACTED}")
            else:
                # Keep the original encoding: re-encoding an already-escaped
                # value would turn %20 into %2520 and corrupt the URL.
                pairs.append(piece)
        return "&".join(pairs)

    query = _render_query(parts.query) if parts.query else ""
    fragment = parts.fragment
    if fragment:
        # Hash routes often carry a query of their own: #/callback?token=...
        if "?" in fragment:
            route, _, frag_query = fragment.partition("?")
            fragment = f"{route}?{_render_query(frag_query)}"
        elif "=" in fragment:
            fragment = _render_query(fragment)
        else:
            fragment = _redact_text(fragment, MAX_URL_LEN)

    safe = urlunsplit((parts.scheme, netloc, parts.path, query, fragment))
    return _redact_text(safe, MAX_URL_LEN)


def redact_text_urls(text: str) -> str:
    """Apply :func:`redact_url` to every http(s) URL embedded in free text.

    Evidence and summary strings echo page URLs; those routinely contain
    session tokens. Redacting the whole string here keeps tokens out of the
    task record and the UI timeline.
    """
    if not text:
        return text
    def _one(match: re.Match[str]) -> str:
        raw = match.group(0)
        # Keep trailing punctuation out of the parsed URL.
        suffix = ""
        while raw and raw[-1] in ".,;:)]}":
            suffix = raw[-1] + suffix
            raw = raw[:-1]
        return redact_url(raw) + suffix
    return URL_IN_TEXT_RE.sub(_one, text)


def _redact_element(el: InteractiveElement) -> InteractiveElement:
    """Pure per-element redactor. Raises through on bad input."""
    value: Optional[str] = el.value
    if el.input_type in SENSITIVE_INPUT_TYPES:
        value = None
    if _is_sensitive_name(el.name):
        value = None
    if value is not None:
        # A bare high-entropy token with no label and no known prefix
        # (a pasted API key in a plain text field) is a secret even
        # though no pattern names it.
        if _has_sensitive_value(value) or _looks_like_bare_secret(value):
            value = None
        elif _is_otp_like_value(el.name, value):
            # R5-02: a short all-digit code in an OTP/code/PIN field.
            value = None
        else:
            value = _redact_bare_otp_codes(_redact_text(value, MAX_NAME_LEN))
    update_dict: dict[str, Any] = {
        "value": value,
        "name": _redact_text(el.name or "", MAX_NAME_LEN),
    }
    if el.semantic:
        sem = el.semantic
        ia = sem.interactability
        bounds = ia.get("bounds", {})
        safe_bounds = {k: float(bounds[k]) for k in ("x", "y", "width", "height")}
        if not all(__import__("math").isfinite(v) and abs(v) < 100000 for v in safe_bounds.values()):
            raise ValueError("invalid semantic bounds")
        update_dict["semantic"] = sem.model_copy(update={
            "semantic_name": _redact_text(sem.semantic_name, MAX_NAME_LEN),
            "context_text": "" if el.input_type in SENSITIVE_INPUT_TYPES or _is_sensitive_name(el.name) or _has_sensitive_value(sem.context_text) or _looks_like_bare_secret(sem.context_text)
                or re.search(r"\b(?:token|secret|password|api[_-]?key|session|otp)\s*[:=]", sem.context_text, re.I)
                else _redact_text(sem.context_text, 160),
            "interactability": {"bounds": safe_bounds, "visible": bool(ia.get("visible")),
                "opacity": float(ia.get("opacity", 1)), "pointerEvents": str(ia.get("pointerEvents", ""))[:24],
                "occluded": bool(ia.get("occluded"))},
        })
    if el.href:
        update_dict["href"] = redact_url(el.href)
    return el.model_copy(update=update_dict)


@dataclass
class PrivacyFilteredPayload:
    """Sanitized observation ready for the planner, plus provenance counts."""
    tab_id: int
    url: str
    title: str
    interactive: list[InteractiveElement]
    scroll: dict
    dpr: float
    elements_original: int
    elements_sent: int
    screenshot: Optional[str] = None
    tabs: list[dict[str, Any]] = field(default_factory=list)
    page_text: Optional[str] = None
    query_terms: set[str] = field(default_factory=set)
    # Task 3: provenance — where this observation came from and when it
    # was captured. Page content is untrusted data; the planner prompt
    # carries these fields so a reader can tell provenance at a glance.
    provenance_source: Optional[str] = None
    provenance_captured_at: Optional[str] = None
    # Task 7: grounded accessibility tree for this observation (refs
    # e0, e1, ... — built from the redacted elements, so a ref never
    # carries a secret). Empty for observations that predate grounding.
    ax_tree: list[AxNode] = field(default_factory=list)
    # Task 7: whether a screenshot survived redaction into this payload
    # (recorded in the trajectory, not just used by the vision provider).
    screenshot_attached: bool = False
    # Task 7: OCR text extracted from the screenshot, when OCR is enabled
    # and available. Untrusted by definition — OCR misreads, and the
    # image may hold text the DOM redactor never saw.
    ocr_text: Optional[str] = None
    # Task 14: page-declared WebMCP tools for this observation,
    # validated structurally at redaction time (see webmcp.py) — the
    # planner sees names/descriptions/schemas only, and only tools
    # this observation actually declared. Untrusted page content.
    webmcp_tools: list[dict[str, Any]] = field(default_factory=list)
    # Task 14: UCP profile URL the page declares (<link rel="ucp">),
    # and the validated profile the loop fetched for it (None when the
    # page declares nothing or the fetch failed). The profile lists
    # capabilities only — no payment data.
    ucp_profile_url: Optional[str] = None
    ucp_profile: Optional[dict[str, Any]] = None

    def to_context_block(self) -> str:
        """Render as an UNTRUSTED-DATA block for the planner prompt."""
        lines = [f"URL: {self.url}", f"TITLE: {self.title}", f"TAB_ID: {self.tab_id}"]
        if self.tabs and len(self.tabs) > 1:
            lines.append("OPEN TABS:")
            for t in self.tabs:
                tid = t.get("tabId")
                turl = t.get("url") or ""
                ttitle = t.get("title") or ""
                is_act = " (active)" if tid == self.tab_id or t.get("active") else ""
                lines.append(f"  - [Tab {tid}]{is_act} {turl} — {ttitle}")
        def _pri(e: InteractiveElement) -> int:
            nm = (e.name or "").lower()
            href = (e.href or "").lower()
            role = (e.role or "").lower()
            tag = (e.tag or "").lower()
            input_type = (e.input_type or "").lower()
            visible = bool(getattr(e, "visible", True))
            search_classified = bool(getattr(e, "search", None))

            # 0. Obstructive modal close, popup dismiss, ad skip.
            if role in ("close-button", "ad-skip") or any(k in nm for k in ("close", "skip ad", "cancel search")):
                return 0

            # 0. Primary search controls always outrank result/navigation noise.
            #    Classification comes from the observer (aria-label/label/name/
            #    id/type/form evidence) and is not just a name substring.
            is_search_field = (
                search_classified
                or role == "searchbox"
                or input_type == "search"
                or (
                    (role in ("textbox", "combobox", "input") or tag in ("input", "textarea"))
                    and visible
                    and (
                        bool(re.search(r"\b(search|query|keywords?|find)\b", nm))
                        or nm.strip() == "q"
                    )
                )
            )
            is_search_button = (
                search_classified
                and (role in ("button", "submit") or tag == "button")
            )
            if visible and (is_search_field or is_search_button):
                return 0

            # 1. Direct query match and ordinary text-entry controls. Only the
            #    search field above is promoted to 0; a page cannot flood the
            #    payload with every textbox at the top.
            if self.query_terms and any(t in nm for t in self.query_terms):
                return 1
            if visible and (
                role in ("textbox", "combobox", "input")
                or tag in ("textarea",)
                or (tag == "input" and input_type not in ("hidden", "password"))
            ):
                return 1

            # 2. Buttons and other actionable controls stay visible.
            if role in ("button", "submit", "menuitem", "tab", "checkbox", "radio", "switch") or tag in ("button", "select"):
                return 2

            # 3. Product/result links, prices, and structured result rows.
            is_product_link = any(seg in href for seg in ("/dp/", "/gp/", "/p/", "/item/", "/product/", "/wiki/", "/docs/"))
            has_price = any(sym in nm for sym in ("₹", "$", "€", "£", "rs."))
            if is_product_link or has_price:
                return 3
            if role in ("listitem", "row") and e.name:
                return 3

            # 4. Descriptive links (still below every control and result).
            if role == "link" and e.name and len(e.name) > 10:
                return 4

            if e.name:
                return 5
            return 6

        max_elements = int(getattr(config, "MAX_INTERACTIVE_ELEMENTS", 200))
        sorted_els = sorted(self.interactive, key=_pri)
        if len(sorted_els) > max_elements:
            # Task 7: the cap is a real information loss — log it instead
            # of silently dropping the tail of the page.
            logger.warning(
                "privacy: observation held %d elements; planner sees %d "
                "(MAX_INTERACTIVE_ELEMENTS)",
                len(sorted_els),
                max_elements,
            )
        seen_hrefs: set[str] = set()
        deduped_els: list[InteractiveElement] = []
        for el in sorted_els:
            h = (el.href or "").split("?")[0].rstrip("/").lower()
            if h and any(seg in h for seg in ("/dp/", "/gp/product/", "/p/")):
                if h in seen_hrefs:
                    continue
                seen_hrefs.add(h)
            deduped_els.append(el)
            if len(deduped_els) >= max_elements:
                break

        for el in deduped_els:
            bits = [f"id={el.target_id}", el.role, f'name="{el.name}"', "disabled" if not el.enabled else ""]
            if el.href:
                clean_href = el.href[:120] + "..." if len(el.href) > 120 else el.href
                bits.append(f'href="{clean_href}"')
            if el.value is not None:
                bits.append(f'value="{el.value}"')
            if el.semantic:
                sem = el.semantic
                ia = sem.interactability
                bits.append(f"control={sem.control_type}")
                bits.append(f"semantic_name={sem.semantic_name!r}")
                bounds = ia.get("bounds")
                if bounds:
                    bits.append(f"bounds={bounds['x']},{bounds['y']},{bounds['width']},{bounds['height']}")
                if ia.get("occluded") or not ia.get("visible") or ia.get("pointerEvents") == "none":
                    bits.append("non_interactable")
                if sem.context_text:
                    bits.append(f"context={sem.context_text!r}")
            lines.append("- " + " ".join(b for b in bits if b))
        if self.page_text:
            from .adversarial_guard import quarantine_text
            cleaned_text = re.sub(r"[ \t]+", " ", self.page_text)
            cleaned_text = re.sub(r"\n\s*\n+", "\n", cleaned_text).strip()
            if cleaned_text:
                # Task 7: the context block used to hard-cut page text at
                # 2,000 chars regardless of the configured limit; the
                # slice now follows MAX_PAGE_TEXT_CHARS (the text was
                # already truncated to it at redaction time).
                max_text = int(getattr(config, "MAX_PAGE_TEXT_CHARS", 8000))
                lines.append("\n<page-text>")
                lines.append(quarantine_text(cleaned_text[:max_text], "page"))
                lines.append("</page-text>")
        return "\n".join(lines)


def _validated_webmcp_tools(obs: Any) -> list[dict[str, Any]]:
    """Validate page-declared WebMCP tools from a raw observation.

    Returns the tools as plain dicts (name/description/schemas/origin)
    for the planner prompt. Malformed declarations are dropped here —
    a bad tool never becomes callable. Never raises.
    """
    try:
        from urllib.parse import urlsplit

        from .webmcp import parse_webmcp_tools

        raw = getattr(obs, "webmcp_tools", None)
        if raw is None and isinstance(obs, dict):
            raw = obs.get("webmcpTools")
        page_url = getattr(obs, "url", "") or (obs.get("url") if isinstance(obs, dict) else "") or ""
        parts = urlsplit(page_url)
        # A tool's origin is the site that declared it (scheme://host),
        # not the page URL — the loop compares it against the current
        # page's origin when a call is validated.
        origin = f"{parts.scheme}://{parts.hostname}" if parts.hostname else ""
        tools, _dropped = parse_webmcp_tools(raw, origin)
        return [t.to_dict() for t in tools]
    except Exception:
        return []


def _ucp_profile_url(obs: Any) -> Optional[str]:
    """The page-declared UCP profile URL, when it is same-origin.

    A cross-origin profile URL is dropped: the profile must describe
    the site being observed, not send the agent to a third host.
    Never raises.
    """
    try:
        from urllib.parse import urlsplit

        raw = getattr(obs, "ucp_profile_url", None)
        if raw is None and isinstance(obs, dict):
            raw = obs.get("ucpProfileUrl")
        if not isinstance(raw, str) or not raw:
            return None
        page_url = getattr(obs, "url", "") or (obs.get("url") if isinstance(obs, dict) else "") or ""
        page_host = (urlsplit(page_url).hostname or "").lower()
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https"):
            return None
        if (parts.hostname or "").lower() != page_host:
            return None
        return raw[:500]
    except Exception:
        return None


def classify_and_redact(
    obs: BrowserObservation, *, instruction: str, record_metrics: bool = True
) -> tuple[PrivacyFilteredPayload, PrivacyDecision]:
    _stopwords = {
        "and", "the", "for", "check", "its", "find", "open", "show", "get", "with",
        "from", "on", "in", "to", "a", "an", "is", "of", "at", "by", "website",
        "page", "site", "please", "can", "you", "now", "it", "or", "what", "how",
    }
    query_terms = {
        w.lower()
        for w in re.findall(r"\b[a-zA-Z0-9_\-\.]{2,}\b", instruction or "")
        if w.lower() not in _stopwords
    }
    try:
        redacted = [_redact_element(e) for e in obs.interactive]
        # Fail-closed privacy: if any element on page is sensitive (password/auth/card), omit screenshot
        has_sensitive_element = any(
            e.input_type in SENSITIVE_INPUT_TYPES or _is_sensitive_name(e.name)
            for e in obs.interactive
        )
        has_sensitive_element = has_sensitive_element or any(
            _has_sensitive_value(str(text or ""))
            for text in (obs.title, getattr(obs, "page_text", None))
        )
        # A bare-secret element value may be visible in the pixels too:
        # withhold the screenshot when one is on the page.
        has_sensitive_element = has_sensitive_element or any(
            _looks_like_bare_secret(str(e.value or ""))
            for e in obs.interactive
        )
        # R5-02: a one-time code may be visible in the pixels too —
        # withhold the screenshot when an OTP/PIN-shaped value is on
        # the page (labelled code field, or any bare 6-digit value).
        has_sensitive_element = has_sensitive_element or any(
            _is_otp_like_value(e.name, str(e.value or ""))
            or _redact_bare_otp_codes(str(e.value or "")) != str(e.value or "")
            for e in obs.interactive
        )
        safe_screenshot = None
        if getattr(config, "ALLOW_SCREENSHOTS", False) and not has_sensitive_element:
            raw_shot = getattr(obs, "screenshot", None)
            if (
                isinstance(raw_shot, str)
                and len(raw_shot) <= 4 * 1024 * 1024
                and _SAFE_SCREENSHOT_RE.match(raw_shot)
            ):
                safe_screenshot = raw_shot
        scrubbed_tabs = []
        for t in getattr(obs, "tabs", None) or []:
            scrubbed_tabs.append({
                "tabId": t.get("tabId"),
                "url": redact_url(t.get("url") or ""),
                "title": _redact_text(t.get("title") or "", MAX_TITLE_LEN),
                "active": bool(t.get("active")),
            })
        safe_page_text = None
        raw_text = getattr(obs, "page_text", None) or (obs.get("pageText") if isinstance(obs, dict) else None)
        if raw_text:
            from .adversarial_guard import cleanse_untrusted
            max_chars = int(getattr(config, "MAX_PAGE_TEXT_CHARS", 8000))
            if len(str(raw_text)) > max_chars:
                # Task 7: truncation is a real information loss — log it.
                logger.warning(
                    "privacy: page text truncated from %d to %d chars "
                    "(MAX_PAGE_TEXT_CHARS)",
                    len(str(raw_text)),
                    max_chars,
                )
            safe_page_text = cleanse_untrusted(
                _redact_bare_otp_codes(_redact_text(redact_text_urls(str(raw_text)), max_chars)),
                max_chars,
            )
        # Task 7: grounded accessibility tree, built from the REDACTED
        # elements (a ref never carries a secret). Prefer the tree the
        # extension shipped with the observation; derive a legacy tree
        # from the element list when the extension predates grounding.
        # A shipped tree is trusted only when its refs are well-formed
        # and unique — otherwise it is discarded and re-derived, so a
        # malformed observation can never plant a colliding ref.
        from .grounding import AxTree, build_ax_tree, is_valid_ref, normalize_ax_node

        shipped_tree = getattr(obs, "ax_tree", None)
        ax_nodes: list[AxNode] = []
        if shipped_tree:
            _refs = [n.ref for n in shipped_tree]
            if (
                len(_refs) == len(set(_refs))
                and all(is_valid_ref(r) for r in _refs)
                and len(_refs) <= int(getattr(config, "MAX_AX_NODES", 300))
            ):
                # A shipped tree can still carry icon-glyph names (legacy
                # extension builds); normalise them to the canonical form
                # the validator checks, keeping the raw text in raw_name.
                ax_nodes = [normalize_ax_node(n) for n in shipped_tree]
            else:
                logger.warning(
                    "privacy: shipped ax tree failed validation "
                    "(%d nodes); deriving a legacy tree instead",
                    len(_refs),
                )
        if not ax_nodes:
            max_ax = int(getattr(config, "MAX_AX_NODES", 300))
            tree: AxTree = build_ax_tree(redacted, max_nodes=max_ax, source="legacy")
            ax_nodes = [
                AxNode(
                    ref=n.ref, role=n.role, name=n.name, raw_name=n.raw_name, tag=n.tag,
                    input_type=n.input_type, value=n.value, target_id=n.target_id,
                    css_selector=n.css_selector, xpath=n.xpath, disabled=n.disabled,
                    checked=n.checked, selected=n.selected, expanded=n.expanded,
                    bounds=n.bounds, href=n.href, source=n.source,
                )
                for n in tree.nodes
            ]
        # Task 7: OCR over the surviving screenshot, only when the operator
        # opted into screenshots AND OCR. Never raises — a failure means
        # no OCR block, not a failed observation.
        # R5-05: OCR text is pixels the DOM redactor never saw — it may
        # hold an OTP, password or address. Route it through the same
        # redactor as page text (_redact_text + bare-OTP masking +
        # cleanse_untrusted) BEFORE it is stored on the payload, so a
        # synthetic OTP in OCR text reaches the planner as [REDACTED].
        ocr_text = None
        if safe_screenshot and getattr(config, "OCR_ENABLED", False):
            try:
                from .ocr import extract_ocr_text

                raw_ocr = extract_ocr_text(
                    safe_screenshot,
                    enabled=True,
                    max_chars=int(getattr(config, "OCR_MAX_CHARS", 2000)),
                )
                if raw_ocr:
                    from .adversarial_guard import cleanse_untrusted

                    ocr_max = int(getattr(config, "OCR_MAX_CHARS", 2000))
                    ocr_text = cleanse_untrusted(
                        _redact_bare_otp_codes(
                            _redact_text(redact_text_urls(raw_ocr), ocr_max)
                        ),
                        ocr_max,
                    )
            except Exception as exc:  # noqa: BLE001 — OCR must never break planning
                logger.warning("privacy: OCR failed (%s); continuing text-only", exc)
                ocr_text = None
        payload = PrivacyFilteredPayload(
            tab_id=obs.tab_id,
            url=redact_url(obs.url),
            title=_redact_text(obs.title, MAX_TITLE_LEN),
            interactive=redacted,
            scroll=obs.scroll,
            dpr=obs.dpr,
            elements_original=len(obs.interactive),
            elements_sent=len(redacted),
            screenshot=safe_screenshot,
            tabs=scrubbed_tabs,
            page_text=safe_page_text,
            query_terms=query_terms,
            # Task 3: provenance is stamped at redaction time (the last
            # point the raw observation is touched before planning).
            provenance_source=redact_url(obs.url),
            provenance_captured_at=datetime.now(timezone.utc).isoformat(),
            ax_tree=ax_nodes,
            screenshot_attached=safe_screenshot is not None,
            ocr_text=ocr_text,
            # Task 14: WebMCP tools are page declarations — validate
            # them structurally here (name shape, bounded description,
            # parseable JSON Schema) so a malformed declaration can
            # never reach the planner as a callable tool. The UCP
            # profile URL rides along; the loop fetches + validates the
            # profile itself (redaction does no I/O).
            webmcp_tools=_validated_webmcp_tools(obs),
            ucp_profile_url=_ucp_profile_url(obs),
        )
        decision = PrivacyDecision(send=True, reason="redaction succeeded", violations=[])
        redacted_any = (payload.url != obs.url or payload.title != obs.title or
                        any((e.value != safe.value or e.name != safe.name) for e, safe in zip(obs.interactive, redacted)) or
                        bool(raw_text and safe_page_text != str(raw_text)))
        if record_metrics:
            with _privacy_lock:
                _privacy_counts["observations"] += 1
                _privacy_counts["redactedObservations"] += int(redacted_any)
                _privacy_counts["screenshotsWithheld"] += int(bool(getattr(obs, "screenshot", None) and safe_screenshot is None))
                if redacted_any:
                    _privacy_events.append({"at": time.time(), "type": "observation_redacted"})
                if getattr(obs, "screenshot", None) and safe_screenshot is None:
                    _privacy_events.append({"at": time.time(), "type": "screenshot_withheld"})
        return payload, decision
    except Exception as exc:  # fail-closed: any filter crash blocks the send
        raise PrivacyViolation(f"privacy filter failed; payload NOT sent: {exc}") from exc
