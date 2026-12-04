"""Gate C2 (Phase 2 exit): absolute_price conditions must evaluate on
the scheduled-job direct path.

build_objective produces {"kind": "absolute_price", "value": X,
"operator": "<"} for "watch the price ... below X", but
evaluate_observation_condition only branched on the canonical
below_price kind, so the condition fell through to "cannot evaluate"
on every tick and an already-below-threshold watch never fired.
The translation mirrors monitoring_spec._spec_condition_absolute_price:
operator absent or below/"<"/"<="/"under" -> below_price; any other
operator stays unknown (never a met). Gateway draft (gemma-4-31b-it,
p2-c2-absolute-price) applied by hand with two fixes: the import
(app.models -> app.task_types) and a None-safe operator read.
"""
from __future__ import annotations

from app.task_types import MonitoringObservation, evaluate_observation_condition


def _obs(price):
    return MonitoringObservation(
        status="observed", ok=True, price=price,
        text_excerpt="Test Widget", page_title="Test Widget",
        url="http://127.0.0.1/product.html")


def test_absolute_price_below_threshold_fires_on_first_tick():
    cond = {"kind": "absolute_price", "value": 600.0, "operator": "<"}
    met, status, notify = evaluate_observation_condition(_obs(500.0), cond, None)
    assert met is True
    assert status == "verified"
    assert notify is True


def test_absolute_price_above_threshold_does_not_fire():
    cond = {"kind": "absolute_price", "value": 600.0, "operator": "<"}
    met, status, notify = evaluate_observation_condition(_obs(700.0), cond, None)
    assert met is False
    assert status == "observed"
    assert notify is False


def test_absolute_price_already_satisfied_does_not_refire():
    cond = {"kind": "absolute_price", "value": 600.0, "operator": "<"}
    met, status, notify = evaluate_observation_condition(
        _obs(500.0), cond, {"price": 550.0})
    assert met is True
    assert status == "verified"
    assert notify is False


def test_absolute_price_above_operator_is_never_a_met():
    cond = {"kind": "absolute_price", "value": 600.0, "operator": ">"}
    met, status, notify = evaluate_observation_condition(_obs(500.0), cond, None)
    assert met is None
    assert status == "observed"
    assert notify is False
