"""Canonical condition vocabulary — agreement tests (FIXTURE).

The parallel vocabularies are unified here: the STORED / detector
vocabulary (``app.monitoring_spec.CANONICAL_CONDITION_TYPES``) is
canonical, the spec condition ``kind`` is user-facing input that
``resolve_spec_condition`` / ``monitoring_orchestration.resolve_condition``
map onto it, and ``task_types.evaluate_observation_condition``
evaluates exactly the canonical kinds (plus documented legacy
aliases). ``task_types`` is stdlib-only and duplicates the kind set
rather than importing it — this file asserts the duplicate never
drifts from the source of truth.

Also proven: every stored type the resolvers can produce is
understood by the evaluator with the same semantics as
``change_detector._triggered`` (threshold / percent / digest /
transition / change / new-item / version-change), and no kind is
silently dropped — an unknown kind evaluates to "cannot evaluate"
(``None`` / ``observed`` / no-notify), never a false met.
"""
from __future__ import annotations

import pytest

from app.monitoring_orchestration import resolve_condition
from app.monitoring_spec import (
    CANONICAL_CONDITION_TYPES as SPEC_CANONICAL,
    SPEC_CONDITION_KIND_TO_STORED,
    SpecValidationError,
    resolve_spec_condition,
)
from app.task_types import (
    CANONICAL_CONDITION_TYPES as TASK_CANONICAL,
    CONDITION_KIND_ALIASES,
    MonitoringObservation,
    evaluate_observation_condition,
)

EXPECTED_CANONICAL = frozenset({
    "below_price", "price_drop", "daily_price", "availability",
    "text_change", "new_listings", "release",
})


def test_canonical_sets_agree_and_match_expected():
    assert SPEC_CANONICAL == EXPECTED_CANONICAL
    assert TASK_CANONICAL == EXPECTED_CANONICAL
    assert TASK_CANONICAL == SPEC_CANONICAL


def test_spec_kind_map_targets_only_canonical_types():
    assert SPEC_CONDITION_KIND_TO_STORED
    for spec_kind, stored in SPEC_CONDITION_KIND_TO_STORED.items():
        assert stored in SPEC_CANONICAL, (spec_kind, stored)
        assert stored in TASK_CANONICAL, (spec_kind, stored)
    # Every canonical type is reachable from at least one spec kind.
    assert set(SPEC_CONDITION_KIND_TO_STORED.values()) == set(EXPECTED_CANONICAL)


@pytest.mark.parametrize(
    "spec_kind", sorted(SPEC_CONDITION_KIND_TO_STORED))
def test_both_resolvers_map_each_spec_kind_to_the_same_stored_type(spec_kind):
    """resolve_spec_condition and monitoring_orchestration.resolve_condition
    agree on every user-facing kind (same stored type, same params)."""
    condition = {"kind": spec_kind, "value": 10}
    spec_result = resolve_spec_condition(condition)
    orch_result = resolve_condition(condition)
    assert spec_result is not None
    assert orch_result is not None
    assert spec_result == orch_result, (spec_kind, spec_result, orch_result)
    assert spec_result[0] == SPEC_CONDITION_KIND_TO_STORED[spec_kind]


def test_both_resolvers_refuse_non_watch_conditions():
    for kind in ("deadline", "email_event"):
        with pytest.raises(ValueError):
            resolve_spec_condition({"kind": kind, "value": 10})
        with pytest.raises(ValueError):
            resolve_condition({"kind": kind, "value": 10})
    with pytest.raises(SpecValidationError):
        resolve_spec_condition({"kind": "somewhat_cheaper"})
    with pytest.raises(ValueError):
        resolve_condition({"kind": "somewhat_cheaper"})
    assert resolve_spec_condition(None) is None
    assert resolve_condition(None) is None


def _obs(*, price=None, text=None):
    return MonitoringObservation(price=price, text_excerpt=text)


def _stored(stored_type, params):
    return {"condition_type": stored_type, "condition_params": dict(params)}


# ---------------------------------------------------------------------------
# Every stored type the resolvers produce is understood by the evaluator.
# Each case drives the stored shape straight out of resolve_spec_condition
# (the real stored type + params), then checks the evaluator's verdict.
# ---------------------------------------------------------------------------

def test_below_price_threshold_semantics():
    stored_type, params = resolve_spec_condition(
        {"kind": "absolute_price", "value": 5000})
    assert (stored_type, params) == ("below_price", {"threshold": 5000.0})
    # Stored shape, under threshold -> met + notify.
    assert evaluate_observation_condition(
        _obs(price=4999), _stored(stored_type, params), {"price": 8000}
    ) == (True, "verified", True)
    # At threshold -> not met, no notify.
    assert evaluate_observation_condition(
        _obs(price=5000), _stored(stored_type, params), {"price": 8000}
    ) == (False, "observed", False)
    # Already below on the previous run -> met but deduped, no re-notify.
    assert evaluate_observation_condition(
        _obs(price=4999), _stored(stored_type, params), {"price": 4990}
    ) == (True, "verified", False)
    # No price observed -> cannot evaluate, never a false met.
    assert evaluate_observation_condition(
        _obs(price=None), _stored(stored_type, params), {"price": 8000}
    ) == (None, "observed", False)
    # Inline objective shape agrees with the stored shape.
    assert evaluate_observation_condition(
        _obs(price=4999), {"kind": "below_price", "value": 5000}, {"price": 8000}
    ) == (True, "verified", True)


def test_price_drop_percent_semantics():
    stored_type, params = resolve_spec_condition(
        {"kind": "percent_discount", "value": 10})
    assert (stored_type, params) == ("price_drop", {"min_percent": 10.0})
    # 15% drop >= 10% -> met + notify.
    assert evaluate_observation_condition(
        _obs(price=850), _stored(stored_type, params), {"price": 1000}
    ) == (True, "verified", True)
    # 5% drop < 10% -> not met.
    assert evaluate_observation_condition(
        _obs(price=950), _stored(stored_type, params), {"price": 1000}
    ) == (False, "observed", False)
    # No previous price -> cannot evaluate.
    assert evaluate_observation_condition(
        _obs(price=850), _stored(stored_type, params), {}
    ) == (None, "observed", False)
    # price_change resolves to price_drop with min_percent 0: any
    # real drop fires, but a flat price never does (new < old, as in
    # change_detector._triggered) — no false met on "no change".
    ptype, pparams = resolve_spec_condition({"kind": "price_change"})
    assert (ptype, pparams) == ("price_drop", {"min_percent": 0})
    assert evaluate_observation_condition(
        _obs(price=900), _stored(ptype, pparams), {"price": 1000}
    ) == (True, "verified", True)
    assert evaluate_observation_condition(
        _obs(price=1000), _stored(ptype, pparams), {"price": 1000}
    ) == (False, "observed", False)
    assert evaluate_observation_condition(
        _obs(price=1100), _stored(ptype, pparams), {"price": 1000}
    ) == (False, "observed", False)


def test_daily_price_digest_semantics():
    stored_type, params = resolve_spec_condition({"kind": "daily_price"})
    assert (stored_type, params) == ("daily_price", {})
    # A digest reports on every tick that observes a price.
    assert evaluate_observation_condition(
        _obs(price=999), _stored(stored_type, params), {"price": 999}
    ) == (True, "observed", True)
    # No price -> cannot evaluate, no report.
    assert evaluate_observation_condition(
        _obs(price=None), _stored(stored_type, params), {"price": 999}
    ) == (None, "observed", False)


def test_availability_transition_semantics():
    stored_type, params = resolve_spec_condition({"kind": "availability"})
    assert (stored_type, params) == ("availability", {})
    # Out-of-stock -> in-stock transition -> met + notify.
    assert evaluate_observation_condition(
        _obs(text="In stock — ships in 24 hours"),
        _stored(stored_type, params), {"text": "Out of stock"},
    ) == (True, "verified", True)
    # In-stock -> out-of-stock -> not met.
    assert evaluate_observation_condition(
        _obs(text="Out of stock"),
        _stored(stored_type, params), {"text": "In stock"},
    ) == (False, "observed", False)
    # No text at all -> cannot evaluate.
    assert evaluate_observation_condition(
        _obs(text=None), _stored(stored_type, params), {"text": "Out of stock"},
    ) == (None, "observed", False)
    # "stock" spec kind resolves to the same stored type.
    assert resolve_spec_condition({"kind": "stock"}) == ("availability", {})


def test_text_change_semantics():
    stored_type, params = resolve_spec_condition({"kind": "website_change"})
    assert (stored_type, params) == ("text_change", {})
    assert evaluate_observation_condition(
        _obs(text="Result: declared"),
        _stored(stored_type, params), {"text": "Result: pending"},
    ) == (True, "changed", True)
    assert evaluate_observation_condition(
        _obs(text="Result: pending"),
        _stored(stored_type, params), {"text": "Result: pending"},
    ) == (False, "unchanged", False)
    # results_change resolves to the same stored type.
    assert resolve_spec_condition({"kind": "results_change"}) == ("text_change", {})


def test_new_listings_semantics():
    stored_type, params = resolve_spec_condition({"kind": "new_listing"})
    assert (stored_type, params) == ("new_listings", {})
    # A new item appears -> met + notify.
    assert evaluate_observation_condition(
        _obs(text="Role A\nRole B\nRole C"),
        _stored(stored_type, params), {"text": "Role A\nRole B"},
    ) == (True, "changed", True)
    # Nothing new -> not met.
    assert evaluate_observation_condition(
        _obs(text="Role A\nRole B"),
        _stored(stored_type, params), {"text": "Role A\nRole B"},
    ) == (False, "unchanged", False)
    # No previous snapshot: the first run baselines — never a false
    # "everything is new" alert, as in change_detector._triggered.
    assert evaluate_observation_condition(
        _obs(text="Role A\nRole B"), _stored(stored_type, params), None,
    ) == (None, "observed", False)


def test_release_semantics():
    stored_type, params = resolve_spec_condition({"kind": "release"})
    assert (stored_type, params) == ("release", {})
    assert evaluate_observation_condition(
        _obs(text="Latest release: v2.1.0"),
        _stored(stored_type, params), {"text": "Latest release: v2.0.0"},
    ) == (True, "changed", True)
    assert evaluate_observation_condition(
        _obs(text="Latest release: v2.0.0"),
        _stored(stored_type, params), {"text": "Latest release: v2.0.0"},
    ) == (False, "unchanged", False)
    assert resolve_spec_condition({"kind": "new_release"}) == ("release", {})


# ---------------------------------------------------------------------------
# No kind is silently dropped; legacy aliases still normalise.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", [
    "teleport_when_ready", "regex", "element", "", "price",
])
def test_unknown_kind_is_never_a_false_met(kind):
    obs = _obs(price=100, text="something changed")
    assert evaluate_observation_condition(
        obs, {"kind": kind}, {"price": 200, "text": "something else"},
    ) == (None, "observed", False)


@pytest.mark.parametrize("alias,canonical", sorted(CONDITION_KIND_ALIASES.items()))
def test_legacy_aliases_normalise_to_canonical(alias, canonical):
    assert canonical in EXPECTED_CANONICAL
    # Every alias still evaluates as its canonical kind: below_price
    # aliases with a price under threshold, availability aliases on
    # in-stock text, change aliases on differing text, release
    # aliases on differing text, price_drop aliases on a real drop.
    if canonical == "below_price":
        result = evaluate_observation_condition(
            _obs(price=100), {"kind": alias, "threshold": 500}, {"price": 800})
        assert result == (True, "verified", True), alias
    elif canonical == "price_drop":
        result = evaluate_observation_condition(
            _obs(price=850), {"kind": alias, "min_percent": 10}, {"price": 1000})
        assert result == (True, "verified", True), alias
    elif canonical == "availability":
        result = evaluate_observation_condition(
            _obs(text="In stock"), {"kind": alias}, {"text": "Out of stock"})
        assert result == (True, "verified", True), alias
    elif canonical == "text_change":
        result = evaluate_observation_condition(
            _obs(text="new"), {"kind": alias}, {"text": "old"})
        assert result == (True, "changed", True), alias
    elif canonical == "release":
        result = evaluate_observation_condition(
            _obs(text="v2.1.0"), {"kind": alias}, {"text": "v2.0.0"})
        assert result == (True, "changed", True), alias
    else:  # pragma: no cover - every canonical kind is handled above
        raise AssertionError(f"unhandled canonical kind {canonical!r}")
