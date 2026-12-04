"""Semantic intent understanding — the hybrid middle layer (Stream 4, B4).

Stop adding one keyword per failed paraphrase. This module classifies
the ambiguous middle — the instructions the deterministic rules in
:mod:`app.objective` cannot settle (zero families fired, or two or
more fired) — with explicit, inspectable feature scoring instead of
more regexes in the router:

1. **Deterministic rules stay** for fast, unambiguous requests.
   Nothing here runs when exactly one deterministic family fires;
   :func:`app.objective.build_objective` consults this module only
   in its ambiguous branch.

2. **Structured semantic classification** (:func:`classify_features`):
   feature-based scoring over intent families — monitor / research /
   price_check / simple_search / browser_action / conversational —
   using verb, object, condition, time and context signals, with an
   explicit confidence. The score breakdown is on the result, so a
   routing decision can be audited instead of trusted.

3. **Validated AI interpretation** (:func:`ai_classify`): the fallback
   for low-confidence cases. The planner is asked to classify with a
   constrained JSON output; the result is validated against the
   allowed intent set and a numeric confidence, and an invalid output
   returns ``None`` — the caller asks a clarifying question, never a
   silent guess.

4. **Clarification**: a genuinely ambiguous request yields
   ``needs_clarification=True`` with one short question
   (:func:`clarification_question_for`) instead of a guessed workflow.

Multilingual input is normalised for scoring only (Hinglish/Hindi in
Roman and Devanagari script, Spanish, German): a transliteration map
turns the request into English-ish tokens — "Flipkart par Nothing
Phone 3a Pro ka price 25000 se kam hote hi batana" scores exactly
like "tell me as soon as the Nothing Phone 3a Pro price on Flipkart
goes below 25000". The user's original text is never rewritten for
display; only the scoring copy is normalised.

Conversation context is preserved for follow-ups
(:func:`resolve_follow_up`): "and make it 5 minutes", "what about the
cheaper one", "and what's its price now" resolve against the previous
turn's product / topic / interval instead of starting from nothing.
A follow-up that names no resolvable referent returns ``None`` and
falls through to clarification, never to a guessed object.

No new keyword is added to ``app.objective`` by this module. Every
behaviour here is covered by a negative control in
``backend/tests/test_b4_b5_semantic_research.py``: a bare statement
("The Nothing Phone 3a Pro costs 25000 rupees.", "Nothing Phone 3a
Pro ka price 25000 hai.") stays conversational.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger("app.semantic_intent")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setLevel(logging.INFO)
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Families and the canonical objective intent each one maps to.
# ---------------------------------------------------------------------------

FAMILIES = ("monitor", "research", "price_check", "simple_search",
            "browser_action", "conversational")

# Canonical intents (app.objective.INTENTS) per family. "monitor" is
# object-dependent — monitor_product / monitor_website /
# monitor_new_listings / monitor_inbox — resolved in
# _canonical_intent_for; the rest map 1:1.
FAMILY_TO_INTENT = {
    "research": "research",
    "price_check": "price_check",
    "simple_search": "simple_search",
    "browser_action": "browser_task",
    "conversational": "conversational",
}

INTENT_TO_FAMILY = {v: k for k, v in FAMILY_TO_INTENT.items()}
INTENT_TO_FAMILY.update({
    "monitor_product": "monitor",
    "monitor_website": "monitor",
    "monitor_new_listings": "monitor",
    "monitor_inbox": "monitor",
})

#: A classification is usable without a model call only when the top
#: family clears this confidence AND leads the runner-up by this margin.
CONFIDENT_MIN_CONFIDENCE = 0.75
CONFIDENT_MIN_MARGIN = 1.0
CONFIDENT_MIN_TOP_SCORE = 2.5

#: An AI classification below this confidence is not usable either —
#: the caller asks a clarifying question instead of acting on it.
AI_MIN_CONFIDENCE = 0.6


@dataclass
class FeatureClassification:
    """The outcome of classifying one instruction.

    ``family`` is the winning family (or None when nothing scored);
    ``canonical_intent`` is the objective primary_intent it maps to.
    ``scores`` is the full breakdown (auditable); ``signals`` names
    the feature groups that fired. ``confidence`` is 0..1.
    ``needs_clarification`` is True when the request is genuinely
    ambiguous — the caller must ask ``clarification_question``
    instead of guessing. ``source`` is "features" | "ai" | "fallback".
    ``rewritten_from`` records a follow-up rewrite, when one applied.
    """

    family: Optional[str]
    canonical_intent: str
    confidence: float
    scores: dict[str, float] = field(default_factory=dict)
    signals: list[str] = field(default_factory=list)
    needs_clarification: bool = False
    clarification_question: Optional[str] = None
    source: str = "features"
    entities: dict[str, Any] = field(default_factory=dict)
    rewritten_from: Optional[str] = None

    @property
    def confident(self) -> bool:
        """Usable without a model call or a clarifying question."""
        return (
            self.family is not None
            and not self.needs_clarification
            and self.confidence >= CONFIDENT_MIN_CONFIDENCE
        )


# ---------------------------------------------------------------------------
# Multilingual normalisation (scoring copy only).
# ---------------------------------------------------------------------------

# Phrase replacements, longest first so "se kam" wins over "kam" and
# "sag mir bescheid" wins over "mir". Each entry is (pattern, English
# equivalent). Word-boundary matching keeps "kam" out of "kamera".
_MULTILINGUAL_PHRASES: list[tuple[str, str]] = [
    # Hinglish / Hindi (Roman).
    ("hote hi", "as soon as"),
    ("nazar rakhna", "watch"),
    ("nazar rakh", "watch"),
    ("se kam", "below"),
    ("se zyada", "above"),
    ("se jyada", "above"),
    ("se zyaada", "above"),
    ("bata do", "notify me"),
    ("bata dena", "notify me"),
    ("batana", "notify me"),
    ("batao", "notify me"),
    ("bata", "tell"),
    ("keemat", "price"),
    ("kimat", "price"),
    ("daam", "price"),
    ("sasta", "cheap"),
    ("saste", "cheap"),
    ("milega", "available"),
    ("karo", ""),
    ("karna", ""),
    ("kitna", "how much"),
    ("kitne", "how much"),
    ("kitni", "how much"),
    ("kab", "when"),
    ("jab", "when"),
    ("agar", "if"),
    ("kya", "what"),
    ("par", "on"),
    ("pe", "on"),
    ("hai", "is"),
    ("hoga", "will be"),
    # Spanish.
    ("avísame", "notify me"),
    ("avisame", "notify me"),
    ("ha cambiado", "what changed"),
    ("menos de", "below"),
    ("más de", "above"),
    ("mas de", "above"),
    ("baje de", "drops below"),
    ("suba de", "rises above"),
    ("comparado con", "compared with"),
    ("cuánto", "how much"),
    ("cuanto", "how much"),
    ("precio", "price"),
    ("precios", "price"),
    ("cuando", "when"),
    ("dime", "tell me"),
    ("vigila", "watch"),
    ("sigue", "track"),
    ("compara", "compare"),
    ("cambió", "changed"),
    ("cambio", "changed"),
    ("busca", "search"),
    ("investiga", "research"),
    ("abre", "open"),
    ("qué", "what"),
    # Spanish articles / prepositions (so "el precio del iPhone"
    # normalises to "the price of the iPhone", which the "price of X"
    # fallback can read). Single-word entries sort after the longer
    # phrases above ("baje de" wins over "de").
    ("del", "of the"),
    ("de", "of"),
    ("el", "the"),
    ("la", "the"),
    ("los", "the"),
    ("las", "the"),
    ("en", "on"),
    ("un", "a"),
    ("una", "a"),
    # German articles / prepositions + verbs. ("die" is deliberately
    # NOT mapped: it is also the English verb, and "der"/"des" cover
    # the article shapes this layer needs.)
    ("der", "the"),
    ("das", "the"),
    ("des", "of the"),
    ("dem", "the"),
    ("den", "the"),
    ("fällt", "falls"),
    ("steigt", "rises"),
    # German.
    ("sag mir bescheid", "notify me"),
    ("sag bescheid", "notify me"),
    ("wie viel", "how much"),
    ("preis", "price"),
    ("preise", "price"),
    ("wenn", "when"),
    ("unter", "below"),
    ("über", "above"),
    ("suche", "search"),
    ("vergleiche", "compare"),
    ("beobachte", "watch"),
    ("was", "what"),
]

# Devanagari tokens (no word boundaries — plain substring replace on
# space-separated text; applied before the Roman map).
_DEVANAGARI_MAP: dict[str, str] = {
    "कीमत": "price",
    "कम": "below",
    "ज्यादा": "above",
    "ज़्यादा": "above",
    "बताना": "notify me",
    "बताओ": "notify me",
    "क्या": "what",
    "कब": "when",
    "नज़र": "watch",
    "नजर": "watch",
    "है": "is",
}

# Hindi possessive particles — dropped (they carry no intent signal).
_PARTICLES_RE = re.compile(r"\s+(?:ka|ki|ke)\s+", re.IGNORECASE)


def normalize_for_scoring(text: str) -> str:
    """Return a scoring copy of ``text`` with multilingual phrasing
    mapped to English equivalents. The original is untouched."""
    out = (text or "").lower()
    for dev, eng in _DEVANAGARI_MAP.items():
        out = out.replace(dev, f" {eng} ")
    for phrase, eng in sorted(_MULTILINGUAL_PHRASES, key=lambda p: -len(p[0])):
        out = re.sub(r"\b" + re.escape(phrase) + r"\b", f" {eng} ", out)
    out = _PARTICLES_RE.sub(" ", out)
    return re.sub(r"\s+", " ", out).strip()


# ---------------------------------------------------------------------------
# Feature patterns (on the normalised text).
# ---------------------------------------------------------------------------

_MONITOR_VERB_RE = re.compile(
    r"\b(?:keep\s+an\s+eye\s+on|keep\s+a\s+watch\s+on|monitor|track|watch|alert|notify|ping)\b"
)
_NOTIFY_OPENER_RE = re.compile(
    r"\b(?:tell\s+me|let\s+me\s+know|ping\s+me|notify\s+me|alert\s+me|buzz\s+me|shout)"
    r"\b[^.\n]{0,30}?\b(?:when|if|as\s+soon\s+as|whenever|the\s+moment)\b"
    r"|\bas\s+soon\s+as\b|\bwhenever\b|\bthe\s+moment\b"
)
_CONDITION_RES = {
    "absolute_price": re.compile(
        r"\b(?:below|under|less\s+than|drops?\s+(?:to|below)|falls?\s+(?:to|below)|"
        r"reaches?|goes?\s+(?:below|under)|crosses)\b[^.\n]{0,20}?"
        r"(?:₹|rs\.?|\$|€)?\s*[\d,]+"
        r"|\b(?:above|over|more\s+than|rises?\s+(?:to|above)|goes?\s+above|crosses)\b"
        r"[^.\n]{0,20}?(?:₹|rs\.?|\$|€)?\s*[\d,]+"
    ),
    "percent_discount": re.compile(
        r"\b(?:drops?|falls?|down|discount(?:ed)?|cut)\s+(?:by\s+)?\d+(?:\.\d{1,2})?\s*(?:%|percent|per\s*cent)"
        r"|\d+(?:\.\d{1,2})?\s*(?:%|percent|per\s*cent)\s*(?:off|drops?|down|discount|less|cheaper)"
    ),
    "availability": re.compile(
        r"\b(?:back\s+in\s+stock|in\s+stock|available|availability|shows?\s+up|appears?)\b"
    ),
    "discount": re.compile(r"\b(?:discount|sale|offer)\b"),
}
_INTERVAL_RE = re.compile(
    r"\bevery\s+(?:\d+\s*)?(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\b"
    r"|\bdaily\b|\bevery\s+day\b"
)
_PRICE_NOUN_RE = re.compile(r"\b(?:price|prices|pricing|cost|₹|\$|€)\b")
_PRODUCT_NOUN_RE = re.compile(
    r"\b(?:product|phone|iphone|mobile|laptop|tablet|watch|headphones|earbuds|"
    r"camera|tv|gpu|shoes|deal|item|listing|stock|flight|hotel|ticket)\b"
)
_VERSION_RE = re.compile(r"\b(?:v?\d+\.\d+(?:\.\d+)?)\b")
_WHAT_CHANGED_RE = re.compile(
    r"\bwhat\s+(?:changed|is\s+new|'s\s+new|has\s+changed)\b"
    r"|\bwhat\s+changed\b"
)
_COMPARISON_RE = re.compile(
    r"\bcompared\s+(?:with|to)\b|\bvs\.?\b|\bversus\b|\bcompare\b"
)
_SOURCE_REQUEST_RE = re.compile(
    r"\b(?:which\s+(?:docs?|documentation|official)\s+page|proves?\s+it|"
    r"according\s+to|where\s+is\s+it\s+documented|sources?|cite|citations?|"
    r"show\s+me\s+the\s+(?:docs?|source))\b"
)
_CURRENT_EVENT_RE = re.compile(
    r"\bwhat\s+happened\b|\blatest\s+news\b|\bthis\s+year\b|\bthis\s+month\b|"
    r"\bannounced?\b|\bdid\s+(?:the\s+)?\w+\s+change\b"
)
_RESEARCH_WORD_RE = re.compile(
    r"\b(?:research(?:ing|es)?|investigate|deep\s+dive|comprehensive|in\s+depth|survey)\b"
)
_EXPLAIN_RE = re.compile(
    r"^(?:please\s+)?(?:explain|describe|define)\b"
    r"|\bwhy\s+(?:does|do|is|are|would|did)\b[^.\n]{0,60}?\b(?:mean|happen|work)\b"
)
_PRICE_QUESTION_RE = re.compile(
    r"\bwhat(?:'s| is)\b[^.\n]{0,60}?\bprice\b"
    r"|\bhow\s+much\b[^.\n]{0,60}?\b(?:cost|price)\b"
    r"|\bcheck\s+the\s+price\b"
    r"|\btell\s+me\b[^.\n]{0,40}?\bprice\b"
)
_SEARCH_VERB_RE = re.compile(r"\b(?:search|find|look\s+up|look\s+for)\b")
_NAVIGATE_RE = re.compile(
    r"\b(?:open|visit|go\s+to|navigate\s+to|browse\s+to)\b"
)
_GREETING_RE = re.compile(
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|howdy|yo)\b"
)
_SMALLTALK_RE = re.compile(
    r"\btell\s+me\s+a\s+joke\b|\bhow\s+are\s+you\b|\bwho\s+are\s+you\b|"
    r"\bwhat\s+can\s+you\s+do\b|\bthank\s+you\b|\bthanks\b"
)
_GENERAL_KNOWLEDGE_WH_RE = re.compile(
    r"^\s*what\s+(?:is|are|was|were)\s+(?:the\s+)?(?:capital|meaning|definition|full\s+form)\b"
)
_QUESTION_RE = re.compile(r"\?\s*$")
_PRONOUN_ONLY_RE = re.compile(r"^(?:it|this|that|them|the\s+price)\s*$")


def _condition_kinds(text: str) -> list[str]:
    return [kind for kind, rx in _CONDITION_RES.items() if rx.search(text)]


_GENERIC_CURRENT_EVENT_WORDS = frozenset({
    "what", "when", "where", "which", "who", "did", "do", "does", "is",
    "are", "was", "were", "the", "a", "an", "in", "on", "of", "to", "and",
    "latest", "news", "current", "recent", "change", "changed", "announce",
    "announced", "happen", "happened", "update", "updates", "this", "that",
    "it", "there", "any", "anything", "something",
})


def _has_specific_subject(text: str) -> bool:
    """True when a current-event / fact question names something
    specific to research: a version, a year, or at least two content
    words beyond the generic ask ("latest news" names nothing — a
    topic-less "What is the latest news?" is not a researchable ask
    and stays conversational, pinned by
    test_non_release_questions_stay_conversational_even_when_connected).
    """
    low = (text or "").lower()
    if _VERSION_RE.search(low):
        return True
    if re.search(r"\b(?:19|20)\d{2}\b", low):
        return True
    content = re.sub(r"[^a-z0-9 ]", " ", low).split()
    content = [w for w in content if w not in _GENERIC_CURRENT_EVENT_WORDS and len(w) >= 2]
    return len(content) >= 2


# Specific research signals: a version comparison, a comparison with
# evidence, a source request, or an explicit research word. A win
# resting ONLY on generic current-event / fact-wh signals needs a
# specific subject (see _has_specific_subject) to count as confident.
_SPECIFIC_RESEARCH_SIGNALS = frozenset({
    "what_changed_with_version", "version_comparison",
    "comparison_with_evidence", "source_request",
    "explicit_research_word",
})


def _has_content_object(text: str) -> bool:
    """True when the text names something beyond pronouns/stopwords —
    a bare "check it" names nothing, so it cannot be a search, and a
    bare cadence ("check every 5 minutes") names nothing either: the
    interval phrase is not a search object (a bare interval stays
    ambiguous — see test_bare_interval_is_ambiguous_without_mission_context)."""
    stripped = re.sub(
        r"\bevery\s+(?:\d+\s*)?(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\b",
        " ", text.lower(),
    )
    stripped = re.sub(
        r"\b(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|daily)\b",
        " ", stripped,
    )
    content = re.sub(
        r"\b(?:check|search|find|look|the|a|an|it|this|that|them|these|those|"
        r"please|pls|me|my|for|of|on|to|in|is|are|was|were|do|does|did|can|could|every)\b",
        " ", stripped,
    )
    return bool(re.search(r"[a-z]{2,}", content))


# ---------------------------------------------------------------------------
# Follow-up context
# ---------------------------------------------------------------------------

def extract_follow_up_context(context: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Pull the previous turn's referents out of a classifier context.

    Reads explicit keys first (``last_product`` / ``product`` /
    ``target_item`` / ``research_topic`` / ``last_interval_seconds`` /
    ``last_intent``), then the last user turn of
    ``conversation_history``, then ``working_context`` entity labels.
    Returns {} when nothing usable is present.
    """
    ctx = context or {}
    out: dict[str, Any] = {}
    for key, out_key in (
        ("last_product", "product"),
        ("product", "product"),
        ("target_item", "product"),
        ("research_topic", "topic"),
        ("last_topic", "topic"),
        ("last_interval_seconds", "interval_seconds"),
        ("last_intent", "last_intent"),
    ):
        if ctx.get(key):
            out.setdefault(out_key, ctx[key])
    history = ctx.get("conversation_history") or []
    if isinstance(history, list):
        for msg in reversed(history):
            content = ""
            if isinstance(msg, dict):
                if msg.get("role") == "user":
                    content = str(msg.get("content") or "")
            elif isinstance(msg, str):
                content = msg
            if not content.strip():
                continue
            if "product" not in out:
                try:
                    from .objective import _extract_product, _parse_interval_seconds

                    prod = _extract_product(content)
                    if prod:
                        out["product"] = prod
                    iv = _parse_interval_seconds(content)
                    if iv is not None:
                        out.setdefault("interval_seconds", iv)
                except Exception:
                    pass
            if "topic" not in out and len(content.strip()) > 3:
                out["topic"] = content.strip()[:120]
            break
    working = ctx.get("working_context") or {}
    if isinstance(working, dict):
        for key in ("last_product", "product", "target_item"):
            if working.get(key) and "product" not in out:
                out["product"] = working[key]
        entities = working.get("entities") or []
        if isinstance(entities, list) and "product" not in out:
            for ent in entities:
                label = ent.get("label") if isinstance(ent, dict) else ent
                if label and isinstance(label, str) and len(label) > 2:
                    out["product"] = label
                    break
    return out


_INTERVAL_PHRASE_RE = re.compile(
    r"(every\s+(?:\d+\s*)?(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)|"
    r"daily|every\s+day)",
    re.IGNORECASE,
)
_AMOUNT_RE = re.compile(r"(?:₹|rs\.?|\$|€)?\s*([\d,]+(?:\.\d+)?)")


def resolve_follow_up(text: str, context: Optional[dict[str, Any]] = None) -> Optional[str]:
    """Rewrite a context-dependent follow-up into a self-contained
    instruction, or None when the text is not a follow-up or has no
    resolvable referent.

    Covered shapes (all require a product/topic from context):
    "and make it 5 minutes" / "change it to every 10 mins" ->
    interval update on the last watch; "and what's its price now" ->
    one-off price check on the last product; "what about the cheaper
    one" -> search for a cheaper one; "and when it drops below 20000"
    -> monitor with that threshold; "and check it every 10 minutes"
    -> watch the last product on that cadence. A fragment with no
    referent ("what about it" with no history) returns None.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    low = raw.lower().strip()
    follow = extract_follow_up_context(context)
    product = follow.get("product")
    if not product:
        return None
    # Emergency fix (audit S2-F6): gate the phantom-product
    # extraction on the ORIGINAL text's objective and on the source
    # of the extracted product. A product pulled from a Gmail-setup
    # history turn ("scan my mails every 60 minutes ...") is a
    # phantom: rewriting a Gmail interval change ("change it to
    # 5 mins") as "change the watch for scan my mails ..." turns an
    # email update into update_monitor. When the referent's source
    # turn is an email-mission setup/inbox turn, when the product
    # string itself is email phrasing, or when the original text
    # classifies as an email intent on its own, there is no product
    # follow-up to rewrite.
    try:
        from .email_intelligence.mission_setup import (
            is_email_mission_setup_instruction,
        )

        _history = (context or {}).get("conversation_history") or []
        if isinstance(_history, list):
            for _msg in reversed(_history):
                _content = ""
                if isinstance(_msg, dict):
                    if _msg.get("role") == "user":
                        _content = str(_msg.get("content") or "")
                elif isinstance(_msg, str):
                    _content = _msg
                if not _content.strip():
                    continue
                if is_email_mission_setup_instruction(_content):
                    return None
                break
    except Exception:
        pass
    if re.search(r"\b(?:mail|mails|email|emails|inbox)\b", product, re.IGNORECASE):
        return None
    try:
        from .objective import build_objective as _build_original_objective

        _orig = _build_original_objective(raw, context={})
        if _orig is not None and _orig.primary_intent in {
            "configure_email_polling",
            "monitor_inbox",
        }:
            return None
    except Exception:
        pass
    # Interval change: "and make it 5 minutes" / "change it to every 10 mins".
    if re.search(r"\b(?:make|change|update|switch)\b[^.\n]{0,30}?\b(?:it|that|this|them)\b", low):
        m = _INTERVAL_PHRASE_RE.search(low)
        if m:
            return f"change the watch for {product} to {m.group(1).lower()}"
        m2 = re.search(r"\bto\s+(?:every\s+)?(\d+)\s*(minutes?|mins?|hours?|hrs?)\b", low)
        if m2:
            return f"change the watch for {product} to every {m2.group(1)} {m2.group(2).lower()}"
        # Bare "make it 5 minutes": the interval is the number + unit
        # after the pronoun — "every" is implied, not spoken.
        m3 = re.search(
            r"\b(?:it|that|this|them)\s+(\d+)\s*(minutes?|mins?|hours?|hrs?)\b", low
        )
        if m3:
            return f"change the watch for {product} to every {m3.group(1)} {m3.group(2).lower()}"
    # Price question on the last product: "and what's its price now".
    if re.search(r"\bwhat(?:'s| is)\b[^.\n]{0,20}?\b(?:its|the|this|that)\s+price\b", low):
        return f"what is the price of {product}"
    # Comparative: "what about the cheaper one".
    if re.search(r"\bwhat\s+about\b[^.\n]{0,30}?\bcheaper\b", low) or re.search(
        r"\bthe\s+cheaper\s+one\b", low
    ):
        return f"search for a cheaper {product}"
    # Condition follow-up: "and when it drops below 20000".
    m = re.search(
        r"\bwhen\b[^.\n]{0,30}?\b(?:drops?|falls?|goes?)\s+(?:to\s+|below\s+|under\s+)?"
        r"(?:₹|rs\.?|\$|€)?\s*([\d,]+(?:\.\d+)?)",
        low,
    )
    if m:
        return f"tell me when {product} drops below {m.group(1)}"
    # Cadence check on the last product: "and check it every 10 minutes".
    if re.search(r"\bcheck\b[^.\n]{0,20}?\b(?:it|that|this|them)\b", low):
        m = _INTERVAL_PHRASE_RE.search(low)
        if m:
            return f"watch the price of {product} {m.group(1).lower()}"
    return None


# ---------------------------------------------------------------------------
# Feature scoring
# ---------------------------------------------------------------------------

def _canonical_intent_for(
    family: str, entities: dict[str, Any], scoring_text: str = ""
) -> str:
    """Map a winning family to the objective primary_intent.

    The monitor family is object-dependent: a product/price object is
    a product watch, a URL/website object a website watch, a new-
    listing noun a listings watch, an email object an inbox watch.
    The resolution reuses the deterministic monitor rule so the two
    cannot drift apart (same guard as objective._monitor_intent).
    """
    if family != "monitor":
        return FAMILY_TO_INTENT[family]
    try:
        from .objective import (
            _find_references,
            _monitor_control_intent,
            _monitor_intent,
        )

        # A monitor-control turn ("change the watch to every 5
        # minutes") owns the instruction before the monitor intent
        # does — same precedence as the deterministic cascade (§4
        # before §6), so the feature route and the rule route agree.
        control = _monitor_control_intent(
            scoring_text,
            product=entities.get("product") or "",
            interval=entities.get("interval_seconds"),
            references=_find_references(scoring_text),
        )
        if control is not None:
            return control
        intent = _monitor_intent(
            scoring_text,
            product=entities.get("product") or "",
            target_url=entities.get("target_url"),
            has_email=bool(entities.get("has_email")),
            has_product=bool(entities.get("product") or entities.get("has_product")),
            has_website=bool(entities.get("has_website")),
            has_price=bool(entities.get("has_price")),
            condition=entities.get("condition"),
            notify=bool(entities.get("notify")),
        )
        if intent is not None:
            return intent
    except Exception:
        pass
    return "monitor_product"


_PARAMETER_WORDS = frozenset({
    "price", "below", "above", "under", "over", "notify", "when", "if",
    "drops", "drop", "falls", "fall", "goes", "go", "shout", "buzz",
    "moment", "soon", "check", "every", "tell", "let", "know",
})


def _looks_like_product(product: str) -> bool:
    """True when an extracted string can plausibly be a product name.

    The deterministic extractor was built for the English shapes it
    knows; on a novel paraphrase it returns the whole clause ("sony
    wh-1000xm5 and buzz me the moment it goes"). A string carrying
    parameter words, or longer than six words, is a failed
    extraction, not a product — reject it so the fallbacks below run.
    """
    words = (product or "").strip().split()
    if not words or len(words) > 6:
        return False
    if all(w.lower() in {"it", "this", "that", "them", "one"} for w in words):
        return False
    return not any(w.lower().strip(".,") in _PARAMETER_WORDS for w in words)


def _price_of_product(text: str) -> str:
    """Product from a "price of <X>" shape ("the price of the iPhone
    17 drops below 900" -> "iPhone 17"). Generic over products."""
    m = re.search(
        r"\bprice\s+of\s+(?:the\s+)?(.+?)"
        r"(?:\s+(?:drops|falls|goes|below|above|under|over|is|on|in|and|or|with|,)\b|\s*$)",
        text, re.IGNORECASE,
    )
    if not m:
        return ""
    cand = m.group(1).strip().strip(",.;:")
    return cand if _looks_like_product(cand) else ""


def _hinglish_product(text: str) -> str:
    """Product from the Hinglish "<site> par <PRODUCT> ka price"
    construction ("Flipkart par Nothing Phone 3a Pro ka price ..." ->
    "Nothing Phone 3a Pro"). Generic over sites and products."""
    m = re.search(
        r"\bpar\s+(.+?)\s+ka\s+(?:price|keemat|kimat|daam)\b",
        text, re.IGNORECASE,
    )
    if not m:
        return ""
    cand = m.group(1).strip().strip(",.;:")
    return cand if _looks_like_product(cand) else ""


def _number_before_comparator(text: str) -> Optional[dict[str, Any]]:
    """Condition from a number-before-comparator order ("25000 below",
    the natural Hinglish word order after normalisation: "25000 se
    kam" -> "25000 below"). Same dict shape as
    ``objective._parse_condition`` for an absolute price."""
    m = re.search(
        r"([\d,]+(?:\.\d+)?)\s+(below|under|above|over)\b", text, re.IGNORECASE
    )
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    if value <= 0:
        return None
    return {
        "kind": "absolute_price",
        "value": value,
        "operator": "<" if m.group(2).lower() in ("below", "under") else ">",
    }


def _restore_case(product: str, original: str) -> str:
    """Restore the product's original casing from the user's text.

    The normalised scoring copy is lowercased, so a product that
    only the fallbacks found ("iphone 17" from normalised Spanish)
    comes back lowercase. When the same words appear contiguously in
    the original text, use that span's casing instead; otherwise keep
    the product as-is.
    """
    if not product or not original:
        return product
    words = [re.escape(w) for w in product.split()]
    if not words:
        return product
    m = re.search(r"\b" + r"\s+".join(words) + r"\b", original, re.IGNORECASE)
    return m.group(0) if m else product


def _extract_entities(text: str, normalized: str) -> dict[str, Any]:
    """Product / condition / interval / URL for the instruction.

    The deterministic extractors run on the normalised text first
    (so a Hinglish condition parses) and then on the original text,
    filling each missing piece — no early break, so one candidate's
    product cannot starve the other's condition. A product the guard
    rejects, or a missing product/condition, falls back to the
    scoped shapes above (Hinglish "par ... ka price", "price of X",
    number-before-comparator). The guard + fallbacks live here, in
    the feature layer — the deterministic extractor itself is
    untouched.
    """
    entities: dict[str, Any] = {}
    try:
        from .objective import (
            _extract_product,
            _has_email_noun,
            _has_product_noun,
            _has_website_noun,
            _parse_condition,
            _parse_interval_seconds,
            _PRICE_NOUN_RE,
            _NOTIFICATION_RE,
            _URL_RE,
        )

        for candidate in (normalized, text):
            if "product" not in entities:
                prod = _extract_product(candidate)
                if prod and _looks_like_product(prod):
                    entities["product"] = prod
            if "condition" not in entities:
                cond = _parse_condition(candidate)
                if cond is not None:
                    entities["condition"] = cond
            if "interval_seconds" not in entities:
                iv = _parse_interval_seconds(candidate)
                if iv is not None:
                    entities["interval_seconds"] = iv
            if "target_url" not in entities:
                url_m = _URL_RE.search(candidate)
                if url_m:
                    entities["target_url"] = url_m.group(0).rstrip(".,;!?)")
        entities["has_email"] = bool(_has_email_noun(normalized))
        entities["has_product"] = bool(_has_product_noun(normalized))
        entities["has_website"] = bool(_has_website_noun(normalized))
        entities["has_price"] = bool(_PRICE_NOUN_RE.search(normalized))
        entities["notify"] = bool(_NOTIFICATION_RE.search(normalized))
    except Exception:
        pass
    if "product" not in entities:
        prod = _price_of_product(normalized) or _hinglish_product(text)
        if prod:
            entities["product"] = prod
    if "condition" not in entities:
        cond = _number_before_comparator(normalized)
        if cond is not None:
            entities["condition"] = cond
    if "product" in entities:
        entities["product"] = _restore_case(entities["product"], text)
    # Compound conditions: every distinct condition kind present.
    kinds = _condition_kinds(normalized)
    if kinds:
        entities["condition_kinds"] = kinds
    return entities


def classify_features(
    text: str, context: Optional[dict[str, Any]] = None
) -> FeatureClassification:
    """Score ``text`` over the intent families and return the winner.

    Pure function (no I/O, no model call): safe to unit-test and to
    run on the deterministic path. A follow-up fragment is rewritten
    against ``context`` first and classified as the rewritten text;
    the original is kept in ``rewritten_from``.
    """
    raw = (text or "").strip()
    rewritten_from: Optional[str] = None
    effective = raw
    if raw:
        try:
            rewritten = resolve_follow_up(raw, context)
        except Exception:
            rewritten = None
        if rewritten:
            rewritten_from = raw
            effective = rewritten
    normalized = normalize_for_scoring(effective)
    scores: dict[str, float] = {fam: 0.0 for fam in FAMILIES}
    signals: list[str] = []

    def _add(family: str, points: float, signal: str) -> None:
        scores[family] += points
        signals.append(signal)

    # --- monitor family -------------------------------------------------
    monitor_verb = bool(_MONITOR_VERB_RE.search(normalized))
    notify = bool(_NOTIFY_OPENER_RE.search(normalized))
    kinds = _condition_kinds(normalized)
    interval = bool(_INTERVAL_RE.search(normalized))
    price_noun = bool(_PRICE_NOUN_RE.search(normalized))
    product_noun = bool(_PRODUCT_NOUN_RE.search(normalized))
    if monitor_verb:
        _add("monitor", 3.0, "monitor_verb")
    if notify:
        _add("monitor", 2.0, "notification_opener")
    if kinds:
        _add("monitor", 2.0 if (monitor_verb or notify) else 0.5, "condition")
        if len(kinds) >= 2:
            _add("monitor", 1.0, "compound_condition")
    if interval and (monitor_verb or notify or kinds):
        _add("monitor", 1.0, "interval")
    if (price_noun or product_noun) and (monitor_verb or notify or kinds):
        _add("monitor", 1.0, "price_or_product_object")

    # --- research family ------------------------------------------------
    version_matches = _VERSION_RE.findall(normalized)
    has_version_comparison = len(set(version_matches)) >= 2 and bool(
        _COMPARISON_RE.search(normalized) or " vs " in f" {normalized} "
    )
    if _WHAT_CHANGED_RE.search(normalized) and (version_matches or _VERSION_RE.search(normalized)):
        _add("research", 3.0, "what_changed_with_version")
    elif _WHAT_CHANGED_RE.search(normalized):
        _add("research", 2.0, "what_changed")
    if has_version_comparison:
        _add("research", 2.5, "version_comparison")
    if _COMPARISON_RE.search(normalized) and (
        version_matches or "review" in normalized or "according to" in normalized
    ):
        _add("research", 2.0, "comparison_with_evidence")
    if _SOURCE_REQUEST_RE.search(normalized):
        _add("research", 1.5, "source_request")
    if _CURRENT_EVENT_RE.search(normalized):
        _add("research", 2.5, "current_event")
    if _RESEARCH_WORD_RE.search(normalized):
        _add("research", 2.5, "explicit_research_word")
    # Wh-question about an externally verifiable fact: a version, a
    # year/date, "latest"/"current", or a named event.
    if re.match(r"\s*(?:what|when|where|which|who|how\s+many)\b", normalized) and (
        version_matches
        or re.search(r"\b(?:19|20)\d{2}\b", normalized)
        or re.search(r"\b(?:latest|current|recent)\b", normalized)
    ):
        _add("research", 2.0, "fact_wh_question")

    # --- price_check family ----------------------------------------------
    # A one-off read only: any watch signal (monitor verb, interval,
    # condition) disqualifies it — the monitor family owns those.
    if _PRICE_QUESTION_RE.search(normalized) and not (
        monitor_verb or notify or interval or kinds
    ):
        _add("price_check", 3.0, "price_question")
    elif price_noun and product_noun and _QUESTION_RE.search(normalized) and not (
        monitor_verb or notify or interval or kinds
    ):
        _add("price_check", 2.0, "price_question_generic")

    # --- simple_search family --------------------------------------------
    if _SEARCH_VERB_RE.search(normalized) and _has_content_object(normalized):
        _add("simple_search", 2.5, "search_verb_with_object")
        if re.search(r"\b(?:best|cheapest|top|cheaper)\b", normalized):
            _add("simple_search", 0.5, "comparative_qualifier")

    # --- browser_action family -------------------------------------------
    if _NAVIGATE_RE.search(normalized) and (
        re.search(r"https?://", normalized)
        or _PRODUCT_NOUN_RE.search(normalized)
        or re.search(r"\b(?:page|site|website|wikipedia|docs)\b", normalized)
    ):
        _add("browser_action", 3.0, "navigation_verb_with_target")

    # --- conversational family -------------------------------------------
    if _GREETING_RE.search(normalized):
        _add("conversational", 3.0, "greeting")
    if _SMALLTALK_RE.search(normalized):
        _add("conversational", 2.5, "smalltalk")
    if _EXPLAIN_RE.search(normalized) and not (
        version_matches or _COMPARISON_RE.search(normalized)
        or _SOURCE_REQUEST_RE.search(normalized) or _CURRENT_EVENT_RE.search(normalized)
    ):
        _add("conversational", 3.0, "explain_concept")
    if _GENERAL_KNOWLEDGE_WH_RE.search(normalized):
        _add("conversational", 2.5, "general_knowledge_wh")
    # A bare statement names no action and asks nothing: it is a
    # statement, not a task. One point only, so it can never beat a
    # real signal — and on its own it stays below the confident bar.
    if not _QUESTION_RE.search(normalized) and not any(
        scores[fam] > 0 for fam in FAMILIES if fam != "conversational"
    ):
        _add("conversational", 1.0, "bare_statement")

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    top_family, top_score = ranked[0]
    second_score = ranked[1][1]
    margin = top_score - second_score
    confidence = min(
        0.95,
        0.45 + 0.08 * min(top_score, 5.0) + 0.05 * min(max(margin, 0.0), 3.0),
    ) if top_score > 0 else 0.0
    entities = _extract_entities(effective, normalized)
    entities["condition_kinds"] = kinds

    if top_score <= 0:
        question = clarification_question_for(scores, effective)
        return FeatureClassification(
            family=None, canonical_intent="conversational", confidence=0.0,
            scores=scores, signals=signals, needs_clarification=True,
            clarification_question=question, source="features",
            entities=entities, rewritten_from=rewritten_from,
        )
    confident = (
        confidence >= CONFIDENT_MIN_CONFIDENCE
        and margin >= CONFIDENT_MIN_MARGIN
        and top_score >= CONFIDENT_MIN_TOP_SCORE
    )
    if confident and top_family == "research" and not _has_specific_subject(effective):
        # A topic-less current-event ask ("What is the latest news?")
        # names nothing to research. Demote it unless the win rests
        # on a specific signal (a version comparison, a source
        # request, an explicit research word) — otherwise the
        # feature layer would route a vague ask to research while
        # the pinned behaviour keeps it conversational.
        if not (set(signals) & _SPECIFIC_RESEARCH_SIGNALS):
            confident = False
    question = None if confident else clarification_question_for(scores, effective)
    canonical = _canonical_intent_for(
        top_family, {**entities, "notify": notify}, scoring_text=normalized
    )
    return FeatureClassification(
        family=top_family, canonical_intent=canonical, confidence=confidence,
        scores=scores, signals=signals, needs_clarification=not confident,
        clarification_question=question, source="features",
        entities=entities, rewritten_from=rewritten_from,
    )


def clarification_question_for(
    scores: dict[str, float], text: str
) -> str:
    """One short clarifying question for an ambiguous request.

    Shaped by the top two families, never by a guessed workflow: a
    monitor/price_check tie asks one-off vs watch; a research/
    conversational tie asks live lookup vs short explanation; anything
    else asks for more detail.
    """
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    top_two = {fam for fam, _ in ranked[:2]}
    if top_two == {"monitor", "price_check"}:
        return ("Do you want me to watch this and alert you when it "
                "changes, or just check the price once right now?")
    if top_two == {"research", "conversational"}:
        return ("Do you want me to look this up from live sources, or "
                "is a short explanation from what I already know enough?")
    if top_two == {"monitor", "research"}:
        return ("Do you want me to watch this over time and alert you, "
                "or research it once from live sources?")
    if top_two == {"simple_search", "browser_action"}:
        return ("Should I search the web for this, or open a specific "
                "page in the browser?")
    if not text.strip() or _PRONOUN_ONLY_RE.match(text.strip().lower()):
        return ("Which one do you mean — could you name the product, "
                "page or topic?")
    return "Could you say a bit more about what you'd like me to do?"


def is_fact_question(text: str, context: Optional[dict[str, Any]] = None) -> bool:
    """True when ``text`` is an externally verifiable / current-fact
    question that must be answered from retrieved sources, not from
    model knowledge.

    The bar is deliberately high: a version comparison, a
    what-changed ask, a source/documentation request, a current event
    or a dated wh-question. General knowledge ("What is the capital
    of France?"), explanations ("Explain recursion") and bare
    statements ("Python 3.13 was released in October 2024.") are
    False — they may be answered directly when suitable.
    """
    if not text or not text.strip():
        return False
    result = classify_features(text, context=context)
    if result.family != "research" or not result.confident:
        return False
    signals = set(result.signals)
    if signals & _SPECIFIC_RESEARCH_SIGNALS:
        return True
    # Generic current-event / fact-wh signals need a specific subject
    # ("What is the latest news?" has none — it stays conversational).
    return bool(signals & {"current_event", "fact_wh_question", "what_changed"}
                and _has_specific_subject(text))


# ---------------------------------------------------------------------------
# Validated AI interpretation (fallback for low-confidence cases)
# ---------------------------------------------------------------------------

AI_CLASSIFY_PROMPT = (
    "Classify the user's request into exactly one intent from this list: "
    "monitor_product, monitor_website, monitor_new_listings, monitor_inbox, "
    "price_check, simple_search, research, browser_task, conversational. "
    'Reply with JSON only: {"primary_intent": "<one of the list>", '
    '"confidence": <a number from 0 to 1>, "missing": []}. '
    "Do not add any other text.\n\nRequest: "
)


def ai_classify(
    text: str, call_model: Callable[[str], str]
) -> Optional[FeatureClassification]:
    """Ask the planner to classify ``text`` with a constrained output.

    The reply is validated against the allowed intent set and a
    numeric confidence; anything missing, malformed or outside the
    vocabulary returns None — the caller asks a clarifying question,
    never a silent guess. A raising ``call_model`` also returns None
    (the transient failure is the caller's to report, not to guess
    from).
    """
    if not text or not text.strip() or not callable(call_model):
        return None
    try:
        raw_reply = call_model(AI_CLASSIFY_PROMPT + text.strip())
    except Exception:
        return None
    if not raw_reply:
        return None
    data: Any = None
    try:
        data = json.loads(raw_reply)
    except (ValueError, TypeError):
        m = re.search(r"\{.*\}", raw_reply, re.DOTALL)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    try:
        from .objective import INTENTS
    except Exception:
        INTENTS = frozenset(FAMILY_TO_INTENT.values()) | {
            "monitor_product", "monitor_website", "monitor_new_listings",
            "monitor_inbox",
        }
    primary = data.get("primary_intent")
    if not isinstance(primary, str) or primary not in INTENTS:
        return None
    confidence = data.get("confidence")
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        return None
    confidence = max(0.0, min(1.0, float(confidence)))
    missing = data.get("missing") or []
    if not isinstance(missing, list) or any(not isinstance(x, str) for x in missing):
        return None
    family = INTENT_TO_FAMILY.get(primary, "conversational")
    entities = _extract_entities(text.strip(), normalize_for_scoring(text))
    return FeatureClassification(
        family=family, canonical_intent=primary, confidence=confidence,
        scores={family: confidence}, signals=["ai_classification"],
        needs_clarification=confidence < AI_MIN_CONFIDENCE,
        clarification_question=(
            clarification_question_for({family: confidence}, text)
            if confidence < AI_MIN_CONFIDENCE else None
        ),
        source="ai", entities=entities,
    )


def classify_hybrid(
    text: str,
    context: Optional[dict[str, Any]] = None,
    call_model: Optional[Callable[[str], str]] = None,
) -> FeatureClassification:
    """The full hybrid: features first, validated AI second,
    clarification last.

    A confident feature result wins (no model call). Otherwise the AI
    fallback runs when a model is available; a valid, confident AI
    result wins. Anything else is a clarification, never a guess.
    """
    featured = classify_features(text, context=context)
    if featured.confident:
        return featured
    if call_model is not None:
        ai = ai_classify(text, call_model)
        if ai is not None and ai.confidence >= AI_MIN_CONFIDENCE:
            return ai
    question = featured.clarification_question or clarification_question_for(
        featured.scores, text
    )
    return FeatureClassification(
        family=featured.family, canonical_intent="conversational",
        confidence=featured.confidence, scores=featured.scores,
        signals=featured.signals, needs_clarification=True,
        clarification_question=question, source="features",
        entities=featured.entities, rewritten_from=featured.rewritten_from,
    )
