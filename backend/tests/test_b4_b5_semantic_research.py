"""Stream 4 (B4 / B5 / M2 / M1 / M7) — semantic intent, research routing,
source-citation contract, stale-price honesty, memory honesty.

Every paraphrase below was invented for this file; none is copied from
an existing test. The monitor/research/conversational paraphrases are
the "previously unseen wording" the feature layer must settle without
a new keyword in app.objective and without a model call.

Labels: UNIT unless a test says otherwise. The localhost-fixture
pipeline test is FIXTURE (real HTTP to a local server, real harvest);
no test here claims a live provider or a live retailer.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.agent_memory import (
    PRICE_TTL_S,
    AgentMemory,
    learn_from_observation,
    recall_fast_path,
    seed_store,
)
from app.intent_router import classify_intent, resolve_dispatch
from app.objective import build_objective
from app.research.models import (
    EvidenceClassification,
    EvidenceItem,
    ResearchClaim,
    ResearchKnowledgePackage,
    ResearchTopic,
    SourceReference,
)
from app.research.pipeline import (
    enforce_claim_source_contract,
    format_sourced_answer,
    format_sources_section,
    run_http_research_pipeline,
)
from app.semantic_intent import (
    ai_classify,
    classify_features,
    classify_hybrid,
    is_fact_question,
    resolve_follow_up,
)
from app.task_types import classify_task_type
from app.verification_labels import VerificationLabel, label_result

T2 = ("What changed in Python 3.13's asyncio TaskGroup error handling "
      "compared with 3.11, and which docs page proves it?")
T3 = ("Explain in two sentences, for a non-technical friend, why a 503 "
      "error from Flipkart doesn't mean the product is gone.")

NOW = 1_800_000_000.0


@pytest.fixture()
def store(tmp_path):
    return seed_store(tmp_path / "agent_memory.json", now=NOW)


# ---------------------------------------------------------------------------
# B4 — previously unseen paraphrases: feature scoring, no new keywords.
# ---------------------------------------------------------------------------

# (wording, expected family, expected canonical intent)
MONITOR_PARAPHRASES = [
    ("Keep an eye on the Sony WH-1000XM5 and buzz me the moment it goes under 20000.",
     "monitor", "monitor_product"),
    # Required Hinglish example (task wording).
    ("Flipkart par Nothing Phone 3a Pro ka price 25000 se kam hote hi batana",
     "monitor", "monitor_product"),
    ("Avísame cuando el precio del iPhone 17 baje de 900 euros en Amazon.",
     "monitor", "monitor_product"),
    ("Sag mir Bescheid, wenn der Preis des iPhone 17 unter 900 Euro fällt.",
     "monitor", "monitor_product"),
    ("Watch the price of the Logitech MX Master 3S and shout if it ever crosses 9000.",
     "monitor", "monitor_product"),
    ("Let me know as soon as the PS5 is back in stock on Amazon India.",
     "monitor", "monitor_product"),
    ("Track the Samsung Galaxy S25 and tell me if it drops by 15%.",
     "monitor", "monitor_product"),
]

RESEARCH_PARAPHRASES = [
    ("What is new in TypeScript 5.6 compared with 5.5, and where is it documented?",
     "research", "research"),
    ("Did the RBI change repo rates this year, and what did they announce?",
     "research", "research"),
    ("Compare the battery life of the Pixel 9 and the iPhone 16 according to reviews.",
     "research", "research"),
    ("What happened in the 2026 FIFA World Cup final?",
     "research", "research"),
]

CONVERSATIONAL_PARAPHRASES = [
    ("Explain in two sentences why a 503 error does not mean the site is down.",
     "conversational", "conversational"),
    ("Tell me a joke about programmers.",
     "conversational", "conversational"),
    ("What is the capital of France?",
     "conversational", "conversational"),
]

OTHER_PARAPHRASES = [
    ("What is the price of the Sony WH-1000XM5 on Flipkart right now?",
     "price_check", "price_check"),
    ("Search for the best wireless mouse under 2000 rupees.",
     "simple_search", "simple_search"),
    ("Open the Wikipedia page for Ada Lovelace.",
     "browser_action", "browser_task"),
]


@pytest.mark.parametrize(
    "wording,family,intent",
    MONITOR_PARAPHRASES + RESEARCH_PARAPHRASES + CONVERSATIONAL_PARAPHRASES + OTHER_PARAPHRASES,
)
def test_b4_unseen_paraphrase_classifies_without_a_model_call(wording, family, intent):
    # The feature layer settles it: no model call, no new keyword.
    feat = classify_features(wording)
    assert feat.confident, (wording, feat.scores, feat.signals)
    assert feat.family == family, (wording, feat.scores)
    assert feat.canonical_intent == intent, wording
    assert feat.needs_clarification is False
    # And the production router agrees end to end (no classifier).
    obj = build_objective(wording)
    assert obj.primary_intent == intent, (wording, obj)
    # Label: UNIT — pure in-process classification, no I/O. (The
    # wording itself is NOT in the evidence: it names real sites,
    # which the labeller would read as external retrieval.)
    rec = label_result(method="in-process feature scoring + objective build",
                       evidence=f"unseen paraphrase -> {intent}")
    assert rec.label == VerificationLabel.UNIT


def test_b4_hinglish_monitor_carries_product_and_threshold():
    obj = build_objective(
        "Flipkart par Nothing Phone 3a Pro ka price 25000 se kam hote hi batana"
    )
    assert obj.primary_intent == "monitor_product"
    assert obj.entities.get("product") == "Nothing Phone 3a Pro"
    assert obj.condition == {"kind": "absolute_price", "value": 25000.0, "operator": "<"}
    assert classify_task_type(obj).task_type.value == "watch_management"


def test_b4_spanish_monitor_carries_product_and_threshold():
    obj = build_objective(
        "Avísame cuando el precio del iPhone 17 baje de 900 euros en Amazon."
    )
    assert obj.primary_intent == "monitor_product"
    assert obj.entities.get("product") == "iPhone 17"
    assert obj.condition == {"kind": "absolute_price", "value": 900.0, "operator": "<"}


# ---------------------------------------------------------------------------
# B4 — compound conditions.
# ---------------------------------------------------------------------------

def test_b4_compound_condition_stock_and_price():
    feat = classify_features(
        "Ping me if the Nothing Phone 3a Pro is in stock and under 24000."
    )
    assert feat.confident and feat.family == "monitor"
    assert set(feat.entities.get("condition_kinds") or []) >= {
        "availability", "absolute_price"}
    obj = build_objective(
        "Ping me if the Nothing Phone 3a Pro is in stock and under 24000."
    )
    assert obj.primary_intent == "monitor_product"
    assert obj.entities.get("product") == "Nothing Phone 3a Pro"
    assert obj.condition == {"kind": "absolute_price", "value": 24000.0, "operator": "<"}


def test_b4_compound_condition_price_or_discount():
    feat = classify_features(
        "Tell me when the MacBook Air drops below 90000 or a student discount appears."
    )
    assert feat.confident and feat.family == "monitor"
    assert len(feat.entities.get("condition_kinds") or []) >= 2
    obj = build_objective(
        "Tell me when the MacBook Air drops below 90000 or a student discount appears."
    )
    assert obj.primary_intent == "monitor_product"


# ---------------------------------------------------------------------------
# B4 — negative controls: a bare statement stays conversational.
# No new keyword may be added to objective.py without these passing.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("wording", [
    "The Nothing Phone 3a Pro costs 25000 rupees.",
    "Nothing Phone 3a Pro ka price 25000 hai.",
    "Python 3.13 was released in October 2024.",
    "The iPhone 17 is expensive.",
])
def test_b4_bare_statement_stays_conversational(wording):
    obj = build_objective(wording)
    assert obj.primary_intent == "conversational", (wording, obj)
    assert obj.primary_intent != "monitor_product"
    assert obj.primary_intent != "price_check"
    assert obj.primary_intent != "research"


def test_b4_bare_interval_stays_ambiguous():
    # Pinned by test_objective_routing: "check every 5 minutes" with
    # no mission context is ambiguous — the feature layer must not
    # invent a search object out of the interval phrase.
    obj = build_objective("check every 5 minutes")
    assert obj.primary_intent == "conversational"
    assert "intent_ambiguous" in obj.missing


# ---------------------------------------------------------------------------
# B4 — context-dependent follow-ups.
# ---------------------------------------------------------------------------

_HISTORY = [{"role": "user",
             "content": "watch the price of the Nothing Phone 3a Pro every 10 minutes"}]


def test_b4_follow_up_interval_change():
    assert resolve_follow_up("and make it 5 minutes",
                             {"conversation_history": _HISTORY}) == (
        "change the watch for Nothing Phone 3a Pro to every 5 minutes")
    obj = build_objective("and make it 5 minutes",
                          {"conversation_history": _HISTORY})
    assert obj.primary_intent == "update_monitor", obj
    assert obj.interval_seconds == 300


def test_b4_follow_up_price_question():
    obj = build_objective("and what's its price now",
                          {"conversation_history": _HISTORY})
    assert obj.primary_intent == "price_check", obj
    assert obj.entities.get("product") == "Nothing Phone 3a Pro"


def test_b4_follow_up_cheaper_one():
    obj = build_objective("what about the cheaper one",
                          {"conversation_history": _HISTORY})
    assert obj.primary_intent == "simple_search", obj


def test_b4_follow_up_condition():
    obj = build_objective("and when it drops below 20000",
                          {"conversation_history": _HISTORY})
    assert obj.primary_intent == "monitor_product", obj
    assert obj.condition == {"kind": "absolute_price", "value": 20000.0, "operator": "<"}


def test_b4_follow_up_without_referent_is_not_guessed():
    # No history, no product: the fragment resolves to nothing and
    # the turn stays honestly ambiguous instead of guessing an object.
    assert resolve_follow_up("and make it 5 minutes", {}) is None
    assert resolve_follow_up("what about it", {"conversation_history": _HISTORY}) is None
    obj = build_objective("and make it 5 minutes")
    assert obj.primary_intent == "conversational"
    assert "intent_ambiguous" in obj.missing


def test_b4_follow_up_explicit_product_key():
    obj = build_objective("and make it 5 minutes",
                          {"last_product": "Sony WH-1000XM5"})
    assert obj.primary_intent == "update_monitor", obj
    assert obj.interval_seconds == 300


# ---------------------------------------------------------------------------
# B4 — clarification, and the validated AI fallback.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("wording", ["the price"])
def test_b4_genuinely_ambiguous_asks_instead_of_guessing(wording):
    feat = classify_features(wording)
    assert feat.needs_clarification is True, (wording, feat.scores)
    assert feat.clarification_question, wording
    assert len(feat.clarification_question) < 160
    # The production fallback carries the same question.
    obj = build_objective(wording)
    assert obj.primary_intent == "conversational"
    assert obj.clarification_question, wording


def test_b4_check_it_is_ambiguous_to_the_feature_layer():
    # "check it" names no object, so the feature layer asks instead
    # of guessing. (The deterministic cascade still routes the bare
    # "check" verb to simple_search — pre-existing behaviour, out of
    # this stream's scope — so no build_objective assertion here.)
    feat = classify_features("check it")
    assert feat.needs_clarification is True, (feat.scores, feat.signals)
    assert feat.clarification_question


def test_b4_hybrid_uses_features_first_without_a_model_call():
    calls: list[str] = []

    def spy(prompt: str) -> str:
        calls.append(prompt)
        return json.dumps({"primary_intent": "research", "confidence": 0.9, "missing": []})

    out = classify_hybrid(T2, call_model=spy)
    assert out.family == "research" and out.confident
    assert calls == [], "a confident feature result must not spend a model call"


def test_b4_ai_fallback_validates_output():
    def good(prompt: str) -> str:
        return json.dumps({"primary_intent": "research", "confidence": 0.85, "missing": []})

    out = ai_classify("hmm, what about that thing", good)
    assert out is not None and out.canonical_intent == "research"
    assert out.source == "ai"

    # Invalid output — an intent outside the vocabulary, malformed
    # JSON, a non-numeric confidence — is None, never a guess.
    for bad in (
        lambda p: json.dumps({"primary_intent": "teleport_the_phone", "confidence": 0.9}),
        lambda p: "not json at all",
        lambda p: json.dumps({"primary_intent": "research", "confidence": "high"}),
        lambda p: "",
    ):
        assert ai_classify("hmm, what about that thing", bad) is None


def test_b4_ai_fallback_invalid_goes_to_clarification_not_a_guess():
    def bad(prompt: str) -> str:
        return json.dumps({"primary_intent": "teleport_the_phone", "confidence": 0.9})

    out = classify_hybrid("hmm, what about that thing", call_model=bad)
    assert out.needs_clarification is True
    assert out.clarification_question
    assert out.canonical_intent == "conversational"


def test_b4_hybrid_no_model_still_asks():
    out = classify_hybrid("hmm, what about that thing")
    assert out.needs_clarification is True
    assert out.clarification_question


# ---------------------------------------------------------------------------
# B5 / M2 — fact questions route to research with sources.
# ---------------------------------------------------------------------------

def test_b5_t2_routes_to_research_end_to_end():
    obj = build_objective(T2)
    assert obj.primary_intent == "research"
    assert obj.source == "semantic"
    assert classify_task_type(obj).task_type.value == "research"
    # Both layers now agree it is research: the legacy classifier
    # routes fact questions to RESEARCH_TASK (step 9d) and the
    # semantic objective says research, so dispatch lands on the HTTP
    # research path instead of the conversational sink.
    cls = classify_intent(T2)
    assert cls.objective is not None and cls.objective.primary_intent == "research"
    decision = resolve_dispatch(cls, task_id="t2-test")
    assert decision.effective_intent.value == "RESEARCH_TASK"


def test_b5_t3_stays_conversational():
    assert build_objective(T3).primary_intent == "conversational"
    assert classify_task_type(build_objective(T3)).task_type.value == "conversational"
    assert is_fact_question(T3) is False


@pytest.mark.parametrize("wording,expected", [
    (T2, True),
    ("What is new in TypeScript 5.6 compared with 5.5, and where is it documented?", True),
    ("What happened in the 2026 FIFA World Cup final?", True),
    ("Did the RBI change repo rates this year, and what did they announce?", True),
    ("What is the capital of France?", False),
    ("Explain recursion.", False),
    ("What is 2+2?", False),
    ("Python 3.13 was released in October 2024.", False),
    ("Tell me a joke about programmers.", False),
])
def test_b5_is_fact_question_bar(wording, expected):
    assert is_fact_question(wording) is expected, wording


def _fake_pkg(*, sourced: bool, unsourced: bool) -> ResearchKnowledgePackage:
    pkg = ResearchKnowledgePackage(
        package_id="pkg_test",
        topic=ResearchTopic(title="TaskGroup", objective="test",
                            subtopics=[]),
    )
    pkg.sources["src_1"] = SourceReference(
        source_id="src_1",
        url="https://docs.python.org/3/library/asyncio-task.html",
        domain="docs.python.org", title="asyncio TaskGroup docs",
    )
    pkg.sources["src_memory"] = SourceReference(
        source_id="src_memory", url="memory://agent_memory",
        domain="agent_memory", title="Agent memory entry",
    )
    if sourced:
        pkg.evidence["ev_1"] = EvidenceItem(
            evidence_id="ev_1", source_id="src_1",
            quote="TaskGroup gathers tasks and propagates errors.")
        pkg.claims["clm_1"] = ResearchClaim(
            claim_id="clm_1",
            statement="TaskGroup propagates the first error to the caller.",
            classification=EvidenceClassification.SINGLE_SOURCE,
            subtopic_id="sub_1", primary_source_id="src_1",
            supporting_source_ids=["src_1"], evidence_item_ids=["ev_1"],
            confidence=0.8,
        )
    if unsourced:
        # clm_2: a real evidence item, but its source is the memory://
        # pseudo-URL — not a retrieved source, so the contract must
        # relabel it. (A SINGLE_SOURCE claim with no evidence items
        # would already be UNVERIFIED by the model's own validator at
        # construction, which would not exercise this function.)
        pkg.evidence["ev_2"] = EvidenceItem(
            evidence_id="ev_2", source_id="src_memory",
            quote="TaskGroup is built on AsyncExitStack internally.")
        pkg.claims["clm_2"] = ResearchClaim(
            claim_id="clm_2",
            statement="TaskGroup is built on AsyncExitStack internally.",
            classification=EvidenceClassification.SINGLE_SOURCE,
            subtopic_id="sub_1", primary_source_id="src_memory",
            supporting_source_ids=["src_memory"], evidence_item_ids=["ev_2"],
            confidence=0.8,
        )
        pkg.claims["clm_3"] = ResearchClaim(
            claim_id="clm_3",
            statement="TaskGroup was added in Python 3.11 for structured concurrency.",
            classification=EvidenceClassification.OBSERVED,
            subtopic_id="sub_1", primary_source_id=None,
            supporting_source_ids=[], evidence_item_ids=[],
            confidence=0.9,
        )
    return pkg


def test_b5_claim_without_source_is_labelled_unverified():
    pkg = _fake_pkg(sourced=True, unsourced=True)
    report = enforce_claim_source_contract(pkg)
    assert report["total"] == 3
    assert report["sourced"] == ["clm_1"]
    assert set(report["unsourced"]) == {"clm_2", "clm_3"}
    assert report["downgraded"] == 2
    # The sourced claim keeps its classification; the unsourced ones
    # are UNVERIFIED with capped confidence — never presented as fact.
    assert pkg.claims["clm_1"].classification == EvidenceClassification.SINGLE_SOURCE
    assert pkg.claims["clm_2"].classification == EvidenceClassification.UNVERIFIED
    assert pkg.claims["clm_3"].classification == EvidenceClassification.UNVERIFIED
    assert pkg.claims["clm_2"].confidence <= 0.4
    # A memory:// pseudo-source is not a retrieved source.
    assert all(pkg.claims[c].primary_source_id == "src_1"
               for c in report["sourced"])


def test_b5_sources_section_lists_retrieved_urls_only():
    pkg = _fake_pkg(sourced=True, unsourced=True)
    section = format_sources_section(pkg, [
        {"url": "https://docs.python.org/3/library/asyncio-task.html",
         "title": "asyncio TaskGroup docs"},
    ])
    assert "https://docs.python.org/3/library/asyncio-task.html" in section
    assert "memory://" not in section
    assert "unverified" in section.lower()
    assert format_sources_section(pkg, []) == "" or "docs.python.org" in format_sources_section(pkg, [])


def test_b5_format_sourced_answer_never_invents_sources():
    pkg = _fake_pkg(sourced=True, unsourced=False)
    pkg.topic.findings_summary = "TaskGroup propagates errors."
    from app.research.pipeline import ResearchRunResult

    result = ResearchRunResult(
        ok=True, pkg=pkg, sources=[
            {"url": "https://docs.python.org/3/library/asyncio-task.html",
             "title": "asyncio TaskGroup docs"}],
    )
    answer = format_sourced_answer(result)
    assert "Sources (retrieved):" in answer
    assert "https://docs.python.org/3/library/asyncio-task.html" in answer
    assert "unverified" in answer.lower()
    # No double-append when the summary already carries the block.
    assert format_sourced_answer(result).count("Sources (retrieved):") == 1


# --- Fixture: a docs-shaped page the pipeline can retrieve locally. ---
_TASKGROUP_HTML = """<html><head><title>asyncio TaskGroup</title></head><body>
<h1>TaskGroup</h1>
<p>TaskGroup is a context manager for structured concurrency in asyncio.</p>
<p>TaskGroup was introduced in Python 3.11 and changed error handling in Python 3.13.</p>
<p>When a task in a TaskGroup fails, the TaskGroup cancels the remaining tasks.</p>
<p>The overview of TaskGroup error handling covers cancellation and exception groups.</p>
<p>TaskGroup strengths include clear ownership of child tasks and deterministic cleanup.</p>
<p>TaskGroup limitations include the need to await every task inside the context.</p>
</body></html>"""


class _DocsHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        data = _TASKGROUP_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


@pytest.fixture(scope="module")
def docs_base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DocsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_b5_pipeline_appends_sources_block(monkeypatch, docs_base):
    """FIXTURE: the HTTP pipeline run against a local docs page ends
    with its retrieved URL listed in the answer — the citation
    contract, enforced by the pipeline itself, not by a caller."""
    import app.research.pipeline as pipe

    url = f"{docs_base}/taskgroup"
    monkeypatch.setattr(
        pipe, "_discover",
        lambda objective, budget, log, queries=None: [
            {"url": url, "title": "asyncio TaskGroup docs"}],
    )
    result = run_http_research_pipeline(
        task_id="t2-pipe", instruction=T2 + " Use 1 credible source.",
        topic=None, provider=None,
    )
    assert result.ok, result.error
    assert "Sources (retrieved):" in (result.pkg.topic.findings_summary or "")
    assert url in (result.pkg.topic.findings_summary or "")
    contract = (result.pkg.metadata.get("pipeline") or {}).get("claim_source_contract")
    assert contract is not None
    assert contract["unsourced"] == [] or all(
        pkg_claim_unsourced(result.pkg, cid) for cid in contract["unsourced"]
    )
    rec = label_result(method="run_http_research_pipeline against localhost fixture",
                       evidence="T2 pipeline run, sources block lists fixture URL",
                       target=url)
    assert rec.label == VerificationLabel.FIXTURE


def pkg_claim_unsourced(pkg, claim_id: str) -> bool:
    claim = (pkg.claims or {}).get(claim_id)
    return claim is not None and claim.classification == EvidenceClassification.UNVERIFIED


# ---------------------------------------------------------------------------
# M1 — the stale-price note must not promise a re-check.
# ---------------------------------------------------------------------------

def _seed_price(store, *, age_s, price=8_999.0, item="Amazfit Helio Strap",
                source="verified_live_observation"):
    return learn_from_observation(
        store, kind="price", key=item, item=item,
        summary=f"price of {item} seen at ₹{price:,.0f} on amazon.in",
        url="https://www.amazon.in/dp/B0F8HJCB47",
        price=price, currency="INR", task_id="t_price_1",
        source=source, now=NOW - age_s,
    )


def test_m1_stale_price_note_promises_no_recheck(store):
    _seed_price(store, age_s=PRICE_TTL_S + 60)
    result = recall_fast_path("check price of Amazfit Helio Strap", store, now=NOW)
    assert result is not None and result["kind"] == "price_stale"
    assert "NOT current" in result["answer"]
    assert "Re-checking" not in result["answer"]
    assert result["fallback_to_live"] is True


def test_m1_fresh_price_still_served(store):
    _seed_price(store, age_s=30 * 60)
    result = recall_fast_path("check price of Amazfit Helio Strap", store, now=NOW)
    assert result is not None and result["kind"] == "price"
    assert result["fresh"] is True


# ---------------------------------------------------------------------------
# M7 — price freshness needs last_verified_at; model knowledge is
# labelled in the chat text.
# ---------------------------------------------------------------------------

def test_m7_price_never_verified_is_stale_even_when_just_written(store):
    # A price episode written 10 minutes ago but never live-verified
    # (last_verified_at null): write time is not verification time.
    entry = learn_from_observation(
        store, kind="price", key="Amazfit Helio Strap",
        item="Amazfit Helio Strap",
        summary="price of Amazfit Helio Strap seen at ₹8,999 on amazon.in",
        url="https://www.amazon.in/dp/B0F8HJCB47",
        price=8_999.0, currency="INR", task_id="t_price_2",
        source="model_knowledge", now=NOW - 600,
    )
    assert entry.get("last_verified_at") is None
    result = recall_fast_path("check price of Amazfit Helio Strap", store, now=NOW)
    assert result is not None and result["kind"] == "price_stale"
    assert "never live-verified" in result["answer"]
    assert "NOT current" in result["answer"]


def test_m7_price_verified_recently_is_fresh(store):
    _seed_price(store, age_s=600)
    result = recall_fast_path("check price of Amazfit Helio Strap", store, now=NOW)
    assert result is not None and result["kind"] == "price"
    assert "never live-verified" not in result["answer"]


def test_m7_seeded_model_knowledge_labelled_in_chat_text(store):
    site = recall_fast_path("LeetCode", store, now=NOW)
    assert site is not None and site["kind"] == "site"
    assert site["source"] == "model_knowledge"
    assert site["confidence"] == 0.6
    assert "from built-in knowledge, unverified" in site["answer"].lower()
    assert "not a live check" in site["answer"]

    topic = recall_fast_path("explain recursion", store, now=NOW)
    assert topic is not None and topic["kind"] == "topic"
    assert topic["source"] == "model_knowledge"
    assert "from built-in knowledge, unverified" in topic["answer"].lower()
    # Seeded entries are never presented as verified facts.
    assert "verified live fact" not in topic["answer"]


def test_m7_verified_answer_carries_no_unverified_label(store):
    _seed_price(store, age_s=600)
    result = recall_fast_path("check price of Amazfit Helio Strap", store, now=NOW)
    assert result is not None and result["kind"] == "price"
    assert "from built-in knowledge, unverified" not in result["answer"]
