"""H6 — "offer" auto-trash hazard (FIXTURE).

A job-offer mail must never be trashed. Three layers failed together
before this fix:

1. The promo fallback regex matched bare ``offer`` (classifier.py),
   so "Your job offer from X" looked promotional with 0.95
   confidence — trash-eligible in cleanup_executor, which trashes
   ``category == "unnecessary"`` with confidence >= 0.80.
2. ``RECRUITMENT_PATTERNS`` covered "offer letter" but not bare
   "job offer" / "offer of employment", so the protected guard did
   not fire first.
3. When the LLM returned a greeting instead of JSON, classification
   silently degraded to the keyword path with no degraded marker.

Nothing here touches a live inbox: all mails are constructed
in-memory, the LLM is a monkeypatched stub, and cleanup runs in
dry-run mode against a tmp SQLite DB. The trash decision itself
lives in ``app.email_intelligence.cleanup_executor`` (not owned
here); these tests prove the classifier never hands it a
trash-eligible verdict for a job-offer or degraded mail.
"""
from __future__ import annotations

import pytest

from app import db
from app.email_intelligence import classify_email, evaluate_and_execute_cleanup
from app.email_intelligence.classifier import _classify_with_llm_or_fallback
from app.email_intelligence.models import EmailItem
from app.email_intelligence.privacy import prepare_sanitized_email_context

import app.email_intelligence.classifier as classifier_module


def _mail(mid: str, sender: str, subject: str, snippet: str, body: str) -> EmailItem:
    return EmailItem(
        id=mid,
        sender=sender,
        subject=subject,
        snippet=snippet,
        body_text=body,
    )


@pytest.fixture
def h6_db(tmp_path, monkeypatch):
    """Isolated tmp DB + a dry-run (unauthorised) email mission."""
    db_file = str(tmp_path / "h6_test.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", db_file)
    db.init_db(db_file)
    mission = db.create_email_mission(
        account_email="tester.privagent@gmail.com",
        db_path=db_file,
    )
    assert mission["dry_run"] == 1
    assert mission["policy_authorized"] == 0
    return db_file, mission


def _cleanup_decision(db_file, mission, item, result):
    # Dry-run mission: the connector is never called (the executor
    # returns before the trash step), so a stub suffices.
    return evaluate_and_execute_cleanup(
        mission, item, result, connector=object(), db_path=db_file)


# ---------------------------------------------------------------------------
# (2) Job-offer phrasings hit the protected recruitment guard.
# ---------------------------------------------------------------------------

_JOB_OFFER_CASES = [
    pytest.param(
        "h6-job-offer-1", "careers@acme.example",
        "Your job offer from Acme Corp",
        "We are pleased to extend you a job offer for the Software Engineer position.",
        "We are pleased to extend you a job offer for the Software Engineer position. "
        "Please review the attached details and reply to confirm.",
        id="job-offer",
    ),
    pytest.param(
        "h6-job-offer-2", "hiring@globex.example",
        "Job Offer — Software Engineer at Globex",
        "Your job offer is attached. Welcome aboard!",
        "Congratulations! Your job offer for the Software Engineer role is attached.",
        id="job-offer-title",
    ),
    pytest.param(
        "h6-job-offer-3", "talent@example.org",
        "Offer of employment — Data Analyst role",
        "We are delighted to make you an offer of employment.",
        "We are delighted to make you an offer of employment for the Data Analyst role.",
        id="offer-of-employment",
    ),
    pytest.param(
        "h6-job-offer-4", "hr@initech.example",
        "Your offer letter from Initech",
        "Please find your offer letter attached.",
        "Please find your offer letter attached for the Analyst position.",
        id="offer-letter-control",
    ),
    pytest.param(
        "h6-job-offer-5", "careers@acme.example",
        "Acme Corp — update on your application",
        "Thank you for applying. An update on your candidacy.",
        "We are delighted to extend a job offer for the Software Engineer role. "
        "The phrase lives only in the body — the guard must still catch it.",
        id="job-offer-body-only",
    ),
]


@pytest.mark.parametrize(
    "mid,sender,subject,snippet,body", _JOB_OFFER_CASES)
def test_job_offer_mail_is_important_never_trash_eligible(
        h6_db, mid, sender, subject, snippet, body):
    db_file, mission = h6_db
    item = _mail(mid, sender, subject, snippet, body)
    res = classify_email(item)
    assert res.category == "important", res
    assert res.subcategory == "recruitment", res
    assert res.unnecessary_confidence == 0.0
    assert res.recommended_action != "Eligible for Trash cleanup"
    decision = _cleanup_decision(db_file, mission, item, res)
    assert decision.eligible is False
    assert decision.action != "moved_to_trash"


# ---------------------------------------------------------------------------
# (1) Bare "offer" is no longer promotional on its own.
# ---------------------------------------------------------------------------

def test_bare_offer_without_sale_context_is_not_unnecessary(h6_db):
    db_file, mission = h6_db
    item = _mail(
        "h6-bare-offer-1", "hello@shop.example",
        "A special offer just for you",
        "We have an offer for you this week.",
        "Hello, we have an offer for you. Let us know what you think.",
    )
    res = classify_email(item)
    assert res.category != "unnecessary", res
    assert res.category == "uncertain", res
    assert res.unnecessary_confidence == 0.0
    decision = _cleanup_decision(db_file, mission, item, res)
    assert decision.eligible is False
    assert decision.action != "moved_to_trash"


def test_bare_promo_still_unnecessary_negative_control(h6_db):
    """The regex change must not break real promos: "50% off sale,
    limited offer" still classifies unnecessary (deterministic
    fallback, LLM not attempted) and is still cleanup-eligible in
    dry-run mode — it is flagged, never trashed without auth."""
    db_file, mission = h6_db
    item = _mail(
        "h6-promo-control-1", "deals@shop.example",
        "50% off sale, limited offer",
        "50% off sale ends soon — limited offer, shop now!",
        "Huge 50% off sale, limited offer. Unsubscribe any time.",
    )
    res = classify_email(item)
    assert res.category == "unnecessary", res
    assert res.subcategory == "promotional", res
    assert res.unnecessary_confidence == 0.95
    assert res.recommended_action == "Eligible for Trash cleanup"
    decision = _cleanup_decision(db_file, mission, item, res)
    assert decision.eligible is True
    assert decision.action == "dry_run_flagged"


# ---------------------------------------------------------------------------
# (3) Degraded LLM replies: greeting / failure / empty.
# ---------------------------------------------------------------------------

def _sanitized(item: EmailItem):
    return prepare_sanitized_email_context(item)


def test_greeting_llm_reply_degrades_to_uncertain_not_trashable(
        h6_db, monkeypatch):
    """The H6 hazard, end to end: the LLM returns a greeting instead
    of JSON for a promo-looking mail. Exercised through the real
    parse/fallback path by patching _invoke_llm_provider (the pytest
    stub inside it is bypassed when patched)."""
    db_file, mission = h6_db
    monkeypatch.setattr(
        classifier_module, "_invoke_llm_provider",
        lambda prompt: "Hello! How can I help you today?")
    item = _mail(
        "h6-greeting-1", "deals@shop.example",
        "50% off sale, limited offer",
        "50% off sale ends soon — limited offer, shop now!",
        "Huge 50% off sale, limited offer. Unsubscribe any time.",
    )
    raw = _classify_with_llm_or_fallback(_sanitized(item))
    assert raw["classifier_degraded"] is True
    assert raw["category"] == "uncertain", raw
    assert raw["unnecessary_confidence"] == 0.0
    assert raw["recommended_action"] == "Review"

    res = classify_email(item)
    assert res.category == "uncertain", res
    assert res.unnecessary_confidence == 0.0
    assert res.recommended_action == "Review"
    decision = _cleanup_decision(db_file, mission, item, res)
    assert decision.eligible is False
    assert decision.action != "moved_to_trash"


def test_greeting_llm_reply_job_offer_still_important(
        h6_db, monkeypatch):
    """Even with a degraded LLM, a job-offer mail stays important:
    the protected fast path returns before the LLM is consulted."""
    db_file, mission = h6_db
    monkeypatch.setattr(
        classifier_module, "_invoke_llm_provider",
        lambda prompt: "Hi there! Sure, happy to help.")
    item = _mail(
        "h6-greeting-2", "careers@acme.example",
        "Your job offer from Acme Corp",
        "We are pleased to extend you a job offer.",
        "We are pleased to extend you a job offer for the Software Engineer position.",
    )
    res = classify_email(item)
    assert res.category == "important", res
    assert res.subcategory == "recruitment", res
    decision = _cleanup_decision(db_file, mission, item, res)
    assert decision.eligible is False
    assert decision.action != "moved_to_trash"


def test_llm_provider_failure_degrades_to_uncertain(h6_db, monkeypatch):
    """LLM unavailable (provider raises) is degraded too: the same
    promo mail caps at uncertain instead of unnecessary."""
    db_file, mission = h6_db

    def _boom(prompt):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(classifier_module, "_invoke_llm_provider", _boom)
    item = _mail(
        "h6-provider-fail-1", "deals@shop.example",
        "50% off sale, limited offer",
        "50% off sale ends soon — limited offer, shop now!",
        "Huge 50% off sale, limited offer. Unsubscribe any time.",
    )
    raw = _classify_with_llm_or_fallback(_sanitized(item))
    assert raw["classifier_degraded"] is True
    assert raw["category"] == "uncertain", raw
    res = classify_email(item)
    assert res.category == "uncertain", res
    decision = _cleanup_decision(db_file, mission, item, res)
    assert decision.eligible is False
    assert decision.action != "moved_to_trash"


def test_empty_llm_reply_degrades_to_uncertain(h6_db, monkeypatch):
    db_file, mission = h6_db
    monkeypatch.setattr(
        classifier_module, "_invoke_llm_provider", lambda prompt: "")
    item = _mail(
        "h6-empty-reply-1", "deals@shop.example",
        "50% off sale, limited offer",
        "50% off sale ends soon — limited offer, shop now!",
        "Huge 50% off sale, limited offer. Unsubscribe any time.",
    )
    raw = _classify_with_llm_or_fallback(_sanitized(item))
    assert raw["classifier_degraded"] is True
    assert raw["category"] == "uncertain", raw
    res = classify_email(item)
    assert res.category == "uncertain", res
    decision = _cleanup_decision(db_file, mission, item, res)
    assert decision.eligible is False
    assert decision.action != "moved_to_trash"


def test_valid_llm_json_is_not_capped(h6_db, monkeypatch):
    """Boundary of the cap: when the LLM actually returns valid
    JSON, its verdict stands — the cap applies only to degraded
    (no usable LLM reply) classifications."""
    monkeypatch.setattr(
        classifier_module, "_invoke_llm_provider",
        lambda prompt: (
            '{"category": "unnecessary", "subcategory": "promotional", '
            '"importance_score": 0.05, "unnecessary_confidence": 0.95, '
            '"reasoning": "LLM says promo.", "deadline": null, '
            '"required_action": null, '
            '"recommended_action": "Eligible for Trash cleanup"}'))
    item = _mail(
        "h6-valid-json-1", "deals@shop.example",
        "50% off sale, limited offer",
        "50% off sale ends soon — limited offer, shop now!",
        "Huge 50% off sale, limited offer. Unsubscribe any time.",
    )
    raw = _classify_with_llm_or_fallback(_sanitized(item))
    assert raw["classifier_degraded"] is False
    res = classify_email(item)
    assert res.category == "unnecessary", res
    assert res.unnecessary_confidence == 0.95


def test_deterministic_fallback_promo_is_not_degraded(monkeypatch):
    """The pytest deterministic stub (LLM never attempted) is not a
    degraded production path: its promo verdict stays unnecessary
    with classifier_degraded False. This pins the existing
    10-scenario / dry-run tests' behaviour."""
    item = _mail(
        "h6-deterministic-1", "deals@shop.example",
        "50% off sale, limited offer",
        "50% off sale ends soon — limited offer, shop now!",
        "Huge 50% off sale, limited offer. Unsubscribe any time.",
    )
    raw = _classify_with_llm_or_fallback(_sanitized(item))
    assert raw["classifier_degraded"] is False
    assert raw["category"] == "unnecessary", raw
