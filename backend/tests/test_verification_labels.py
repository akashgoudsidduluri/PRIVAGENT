"""Verification labelling (§9) — the seven rungs, and the rule that a
result cannot be upgraded by describing it warmly.

A FIXTURE render of a shaped page stays FIXTURE even though the render
was real; a provider call stays PROVIDER_LIVE even though the model is
real, because it proves nothing about PrivAgent's pipeline calling it.
"""
from __future__ import annotations

from app.verification_labels import (
    VerificationLabel,
    label_result,
    summarize,
    unverified,
)


def test_each_label_states_what_it_proves_and_what_it_does_not():
    for label in VerificationLabel:
        assert label.proves, label
        assert label.does_not_prove, label
        assert label.proves != label.does_not_prove


def test_pure_logic_is_unit():
    rec = label_result(method="parse_watch_request", evidence="8 paraphrases map to one objective")
    assert rec.label == VerificationLabel.UNIT
    assert rec.verified is True


def test_local_fixture_server_is_fixture():
    rec = label_result(
        method="retrieve_observation against localhost fixture server",
        evidence="HTTP leg returned price 4999 in 0.04s",
        target="http://127.0.0.1:8123/static-product",
    )
    assert rec.label == VerificationLabel.FIXTURE


def test_real_browser_render_of_a_fixture_page_stays_fixture():
    # The render is real; the data is shaped. Primary label stays
    # FIXTURE — the render is supporting evidence only, never an upgrade.
    rec = label_result(
        method="headless Chromium render_page_dom of localhost fixture",
        evidence="browser leg rendered JS-injected JSON-LD price 1299",
        target="http://127.0.0.1:8123/js-503",
    )
    assert rec.label == VerificationLabel.FIXTURE
    assert "browser_live:render-only" in rec.supporting


def test_real_provider_call_is_provider_live_not_pipeline_proof():
    rec = label_result(
        method="POST /v1/chat/completions to akash-antseed gateway",
        evidence="gemma-4-31b-it answered in 4.64s, finish_reason stop",
        target="https://akash-antseed.duckdns.org/v1",
    )
    assert rec.label == VerificationLabel.PROVIDER_LIVE
    assert "pipeline" in rec.label.does_not_prove


def test_real_external_fetch_is_external_live():
    rec = label_result(
        method="retrieve_observation HTTP leg",
        evidence="Wikipedia 2026 FIFA World Cup page contains United States, Canada, Mexico",
        target="https://en.wikipedia.org/wiki/2026_FIFA_World_Cup",
    )
    assert rec.label == VerificationLabel.EXTERNAL_LIVE


def test_scheduled_tick_is_not_a_notification():
    rec = label_result(
        method="monitoring_scheduler tick",
        evidence="due watch claimed and checked",
        fired_on_schedule=True,
    )
    assert rec.label == VerificationLabel.SCHEDULED_LIVE
    # A tick firing proves the scheduler ran; it does not prove an
    # alert would fire — that needs condition_changed + notified_chat.
    assert rec.label != VerificationLabel.CONDITION_NOTIFICATION_LIVE


def test_condition_change_plus_originating_chat_notification_is_top_rung():
    rec = label_result(
        method="monitoring tick, price 1299 -> 999",
        evidence="short alert posted into the chat that created the watch",
        fired_on_schedule=True,
        condition_changed=True,
        notified_chat=True,
    )
    assert rec.label == VerificationLabel.CONDITION_NOTIFICATION_LIVE


def test_unverified_claims_stay_unit_and_flagged():
    rec = unverified(
        method="design doc claim",
        evidence="doc says the planner calls select_methods()",
        caveat="no code path calls select_methods(); wire it or drop the claim",
    )
    assert rec.label == VerificationLabel.UNIT
    assert rec.verified is False
    assert "select_methods" in rec.caveat


def test_summarize_counts_per_label_and_unverified():
    records = [
        label_result(method="pure parse", evidence="x"),
        label_result(method="fixture", evidence="y", target="http://127.0.0.1:1/"),
        unverified(method="doc claim", evidence="z", caveat="needs a run"),
    ]
    counts = summarize(records)
    assert counts["unit"] == 2
    assert counts["fixture"] == 1
    assert counts["unverified"] == 1
    assert counts["external_live"] == 0
