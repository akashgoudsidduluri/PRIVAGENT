"""Stream 2 (B2/B9) — one canonical monitoring condition schema, and
compound monitoring conditions.

B2 — one canonical schema. The stored ``(condition_type,
condition_params)`` on the mission row is the authoritative
representation; ``monitoring_spec.resolve_spec_condition`` is the
one translation layer (``monitoring_orchestration.resolve_condition``
delegates to it), and ``task_types`` duplicates only the kind set
and the alias maps (it is stdlib-only). Tests here pin: both
resolvers agree on every spec kind, alias and compound; legacy
stored shapes normalise and migrate; a lifecycle ``modify`` keeps
``spec_json`` in sync with the row; and the two evaluators agree
on first-run / transition semantics.

B9 — compound conditions. The Nothing Phone example (in stock AND
below a price) must survive parse -> spec -> storage -> evaluation
-> notification as TWO conditions, not as a single classification.
The spec -> storage -> evaluation -> notification chain is proven
here end to end on fixtures. The PARSE step is NOT proven here:
``objective.build_objective`` still drops the stock leg (see the
strict xfail at the bottom — B9-PARSE-GAP, owned by the objective
parser, not by this stream).

Verification labels (every test states its own):
* FIXTURE — temp SQLite DBs, the real detector / evaluators /
  resolvers, and a monkeypatched fetch for the orchestration test.
  No external site is read; no price is a retailer's real price.
* LIVE — nothing in this file is LIVE.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

from app import db
from app.change_detector import _triggered, evaluate_observation
from app.monitoring_orchestration import orchestrate_monitor, resolve_condition
from app.monitoring_spec import (
    CANONICAL_CONDITION_TYPES as SPEC_CANONICAL,
    COMPOUND_MAX_LEGS as SPEC_MAX_LEGS,
    SPEC_CONDITION_KIND_ALIASES,
    SPEC_CONDITION_KIND_TO_STORED,
    STORED_CONDITION_TYPE_ALIASES,
    MonitorSpec,
    SpecValidationError,
    apply_lifecycle_action,
    extraction_fields_for_condition,
    migrate_legacy_conditions,
    normalize_spec_condition,
    normalize_stored_condition,
    persist_spec,
    read_spec,
    resolve_spec_condition,
    spec_from_objective,
    stored_condition_evaluatable,
    validate_spec,
)
from app.task_types import (
    CANONICAL_CONDITION_TYPES as TASK_CANONICAL,
    COMPOUND_MAX_LEGS as TASK_MAX_LEGS,
    CONDITION_KIND_ALIASES,
    MonitoringObservation,
    evaluate_observation_condition,
)

EXPECTED_CANONICAL = frozenset({
    "below_price", "price_drop", "daily_price", "availability",
    "text_change", "new_listings", "release",
})

# The Nothing Phone example (B9): in stock AND below Rs 30,000.
NOTHING_AND = {
    "kind": "compound", "operator": "and",
    "conditions": [
        {"kind": "availability"},
        {"kind": "absolute_price", "value": 30000, "operator": "below"},
    ],
}
NOTHING_OR = {
    "kind": "compound", "operator": "or",
    "conditions": [
        {"kind": "availability"},
        {"kind": "absolute_price", "value": 30000, "operator": "below"},
    ],
}


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = str(tmp_path / "b2-b9.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    from app.monitoring_scheduler import ensure_stream_c_schema
    from app.monitoring_spec import ensure_monitoring_spec_schema

    ensure_stream_c_schema(path)
    ensure_monitoring_spec_schema(path)
    return path


def _insert_mission(database, *, condition_type="text_change",
                    condition_params=None, title="Watch",
                    target_url="http://127.0.0.1/x", status="active",
                    interval_seconds=300, spec=None):
    mission_id = str(uuid.uuid4())
    with db.get_connection(database) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, conversation_id, title, target_url, trigger_type,
                schedule_cron, interval_seconds, condition_type,
                condition_params, status, created_at, next_run_at)
               VALUES (?, 'chat-1', ?, ?, 'interval', NULL, ?, ?, ?, ?, ?, ?)""",
            (mission_id, title, target_url, interval_seconds,
             condition_type, json.dumps(condition_params or {}),
             status, time.time(), time.time()))
        conn.commit()
    if spec is not None:
        persist_spec(mission_id, spec, db_path=database)
    return mission_id


def _watch_row(database, mission_id):
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?",
            (mission_id,)).fetchone()
    return dict(row) if row else None


def _obs(*, price=None, text=None):
    return MonitoringObservation(price=price, text_excerpt=text)


def _stored(stored_type, params):
    return {"condition_type": stored_type, "condition_params": dict(params)}


def _events(database, mission_id):
    with db.get_connection(database) as conn:
        rows = conn.execute(
            "SELECT * FROM monitoring_events WHERE mission_id=? ORDER BY detected_at",
            (mission_id,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# B2 — one canonical schema, one translation layer
# ---------------------------------------------------------------------------

def test_canonical_sets_and_limits_agree():
    # FIXTURE: the duplicated tables in the stdlib-only task_types
    # module never drift from the source of truth.
    assert SPEC_CANONICAL == EXPECTED_CANONICAL
    assert TASK_CANONICAL == EXPECTED_CANONICAL
    assert TASK_CANONICAL == SPEC_CANONICAL
    assert SPEC_MAX_LEGS == TASK_MAX_LEGS == 5


def test_alias_maps_agree_on_overlapping_keys():
    # FIXTURE: every stored-type alias the detector normalises is
    # also an alias the task_types evaluator normalises, to the
    # same canonical kind.
    for alias, canonical in STORED_CONDITION_TYPE_ALIASES.items():
        assert alias in CONDITION_KIND_ALIASES, alias
        assert CONDITION_KIND_ALIASES[alias] == canonical, alias
    for alias, canonical in SPEC_CONDITION_KIND_ALIASES.items():
        assert canonical in SPEC_CONDITION_KIND_TO_STORED, alias
    # The spec-kind -> stored map duplicated in task_types (for
    # inline compound legs) is the same map.
    from app.task_types import _SPEC_KIND_TO_STORED as TASK_SPEC_MAP

    assert TASK_SPEC_MAP == SPEC_CONDITION_KIND_TO_STORED


@pytest.mark.parametrize(
    "spec_kind", sorted(SPEC_CONDITION_KIND_TO_STORED))
def test_both_resolvers_agree_on_every_spec_kind(spec_kind):
    # FIXTURE: resolve_condition delegates to resolve_spec_condition,
    # so agreement is structural — this test pins it per kind.
    condition = {"kind": spec_kind, "value": 10}
    assert resolve_spec_condition(condition) == resolve_condition(condition)


@pytest.mark.parametrize("alias,canonical", sorted({
    "price_below": "absolute_price",
    "below": "absolute_price",
    "percent_drop": "percent_discount",
    "in_stock": "availability",
    "any_change": "website_change",
    "github_release": "release",
}.items()))
def test_both_resolvers_agree_on_spec_kind_aliases(alias, canonical):
    # FIXTURE: an aliased spec kind resolves through the canonical
    # kind, identically in both resolvers.
    condition = {"kind": alias, "value": 10}
    expected = resolve_spec_condition({"kind": canonical, "value": 10})
    assert resolve_spec_condition(condition) == expected
    assert resolve_condition(condition) == expected


def test_both_resolvers_refuse_non_watch_conditions_with_route():
    # FIXTURE: a deadline / email event is a routing fact, not a
    # watch — and the spec error names where it belongs.
    for kind in ("deadline", "email_event"):
        with pytest.raises(SpecValidationError) as excinfo:
            resolve_spec_condition({"kind": kind, "value": 10})
        assert excinfo.value.route in ("scheduled_reminder", "email_mission")
        with pytest.raises(ValueError):
            resolve_condition({"kind": kind, "value": 10})


@pytest.mark.parametrize("ctype,params,expected", [
    ("percent_discount", {"percent": 10}, ("price_drop", {"min_percent": 10})),
    ("percent_discount", {"min_percent": 10}, ("price_drop", {"min_percent": 10})),
    ("price_below", {"value": 5000}, ("below_price", {"threshold": 5000})),
    ("price_below", {"price": 5000}, ("below_price", {"threshold": 5000})),
    ("below", {"threshold": 5000}, ("below_price", {"threshold": 5000})),
    ("in_stock", {}, ("availability", {})),
    ("stock", {}, ("availability", {})),
    ("website_change", {}, ("text_change", {})),
    ("new_release", {}, ("release", {})),
    ("below_price", {"threshold": 5000}, ("below_price", {"threshold": 5000})),
    ("regex", {"pattern": "sale"}, ("regex", {"pattern": "sale"})),
    ("element", {"name": "Buy"}, ("element", {"name": "Buy"})),
    ("email_intelligence", {}, ("email_intelligence", {})),
    ("teleport_when_ready", {}, ("teleport_when_ready", {})),
])
def test_normalize_stored_condition_legacy_shapes(ctype, params, expected):
    # FIXTURE: legacy stored shapes rewrite to canonical; legacy
    # regex/element, the email mirror marker and unknown types
    # pass through unchanged — normalisation never invents a
    # condition.
    assert normalize_stored_condition(ctype, params) == expected
    # Idempotent: normalising twice is a no-op.
    assert normalize_stored_condition(*normalize_stored_condition(ctype, params)) == expected


def test_normalize_spec_condition_aliases_and_compound_legs():
    # FIXTURE: spec-kind aliases normalise, including inside a
    # compound's legs.
    assert normalize_spec_condition({"kind": "price_below", "value": 5}) == {
        "kind": "absolute_price", "value": 5}
    assert normalize_spec_condition(NOTHING_AND) == {
        "kind": "compound", "operator": "and",
        "conditions": [
            {"kind": "availability"},
            {"kind": "absolute_price", "value": 30000, "operator": "below"},
        ]}


def test_migrate_legacy_conditions_rewrites_rows_and_specs(database):
    # FIXTURE: legacy rows on a real DB are rewritten to canonical
    # (row + spec_json), mirrors and unknown types are reported
    # and left untouched, and a second run migrates nothing.
    legacy1 = _insert_mission(
        database, condition_type="percent_discount",
        condition_params={"percent": 10, "target": "Phone"},
        spec=MonitorSpec(
            kind="price", title="Phone", target_url="http://127.0.0.1/x",
            extraction={"fields": ["price"]},
            condition={"kind": "percent_discount", "value": 10},
            stored_condition_type="percent_discount",
            stored_condition_params={"percent": 10}))
    legacy2 = _insert_mission(
        database, condition_type="price_below",
        condition_params={"value": 5000})
    legacy3 = _insert_mission(
        database, condition_type="in_stock", condition_params={})
    mirror = _insert_mission(
        database, condition_type="email_intelligence", condition_params={})
    unknown = _insert_mission(
        database, condition_type="teleport_when_ready", condition_params={})
    no_threshold = _insert_mission(
        database, condition_type="below_price", condition_params={})
    canonical = _insert_mission(
        database, condition_type="below_price",
        condition_params={"threshold": 100})

    report = migrate_legacy_conditions(db_path=database)
    assert report["migrated"] == 3, report
    assert report["already_canonical"] == 1, report
    assert {s["mission_id"] for s in report["skipped"]} == {
        mirror, unknown, no_threshold}, report

    row1 = _watch_row(database, legacy1)
    assert (row1["condition_type"], json.loads(row1["condition_params"])) == (
        "price_drop", {"min_percent": 10, "target": "Phone"})
    spec1 = read_spec(legacy1, db_path=database)
    assert spec1.stored_condition_type == "price_drop"
    assert spec1.stored_condition_params == {"min_percent": 10, "target": "Phone"}
    assert spec1.condition == {"kind": "percent_discount", "value": 10}
    assert (_watch_row(database, legacy2)["condition_type"],
            json.loads(_watch_row(database, legacy2)["condition_params"])) == (
        "below_price", {"threshold": 5000})
    assert _watch_row(database, legacy3)["condition_type"] == "availability"
    assert _watch_row(database, mirror)["condition_type"] == "email_intelligence"
    assert _watch_row(database, unknown)["condition_type"] == "teleport_when_ready"
    assert _watch_row(database, no_threshold)["condition_params"] == "{}"

    again = migrate_legacy_conditions(db_path=database)
    assert again["migrated"] == 0, again
    assert again["already_canonical"] == 4, again


def test_detector_evaluates_legacy_row_without_migration(database):
    # FIXTURE: even BEFORE any migration runs, the tick path
    # normalises a legacy row — a stored percent_discount with a
    # percent param fires exactly like a canonical price_drop.
    mission_id = _insert_mission(
        database, condition_type="percent_discount",
        condition_params={"percent": 10})
    assert evaluate_observation(
        mission_id, {"text": "Phone", "elements": [], "price": 1000.0},
        db_path=database) is None  # first run baselines
    event = evaluate_observation(
        mission_id, {"text": "Phone", "elements": [], "price": 850.0},
        observed_at=time.time() + 120, db_path=database)
    assert event is not None
    assert "850" in event["summary"]


def test_modify_keeps_spec_json_in_sync(database):
    # FIXTURE: changing a watch's condition / interval / target
    # updates the stored spec_json too — the spec never describes
    # a watch that no longer exists.
    mission_id = _insert_mission(
        database, condition_type="below_price",
        condition_params={"threshold": 5000, "target": "Phone"},
        spec=MonitorSpec(
            kind="price", title="Phone", target_url="http://127.0.0.1/x",
            extraction={"fields": ["price", "product_name"]},
            condition={"kind": "absolute_price", "value": 5000},
            stored_condition_type="below_price",
            stored_condition_params={"threshold": 5000}))
    result = apply_lifecycle_action(
        mission_id, "modify",
        condition={"kind": "absolute_price", "value": 4000},
        db_path=database)
    assert result["ok"] is True, result
    row = _watch_row(database, mission_id)
    assert row["condition_type"] == "below_price"
    assert json.loads(row["condition_params"])["threshold"] == 4000
    assert json.loads(row["condition_params"])["target"] == "Phone"
    spec = read_spec(mission_id, db_path=database)
    assert spec.stored_condition_type == "below_price"
    assert spec.stored_condition_params["threshold"] == 4000
    assert spec.condition == {"kind": "absolute_price", "value": 4000}

    # Interval-only modify preserves the condition (row + spec).
    result = apply_lifecycle_action(
        mission_id, "modify", interval_seconds=600, db_path=database)
    assert result["ok"] is True, result
    assert _watch_row(database, mission_id)["interval_seconds"] == 600
    assert read_spec(mission_id, db_path=database).condition == {
        "kind": "absolute_price", "value": 4000}

    # Target change resets the baseline and updates the spec target.
    evaluate_observation(
        mission_id, {"text": "Phone", "elements": [], "price": 4500.0},
        db_path=database)
    assert _watch_row(database, mission_id)["last_state_hash"]
    result = apply_lifecycle_action(
        mission_id, "modify", target_url="http://127.0.0.1/y",
        db_path=database)
    assert result["ok"] is True, result
    row = _watch_row(database, mission_id)
    assert row["target_url"] == "http://127.0.0.1/y"
    assert row["last_state_hash"] is None
    assert row["baseline_status"] == "pending"
    assert read_spec(mission_id, db_path=database).target_url == "http://127.0.0.1/y"


def test_release_first_run_never_notifies():
    # FIXTURE (B2 fix): the task_types evaluator used to return
    # notify=True on an unevaluatable first run; the detector
    # baselines. Both now agree: no previous excerpt, no notify.
    assert evaluate_observation_condition(
        _obs(text="Latest release: v2.1.0"),
        _stored("release", {}), None) == (None, "observed", False)
    assert evaluate_observation_condition(
        _obs(text="Latest release: v2.1.0"),
        _stored("release", {}), {}) == (None, "observed", False)


def test_availability_first_run_never_notifies():
    # FIXTURE (B2 fix): the task_types evaluator used to notify on
    # a first run that found the product already in stock; the
    # detector only ever fires on a transition. Both now agree.
    assert evaluate_observation_condition(
        _obs(text="In stock — ships in 24 hours"),
        _stored("availability", {}), None) == (True, "verified", False)
    # A real transition still notifies.
    assert evaluate_observation_condition(
        _obs(text="In stock — ships in 24 hours"),
        _stored("availability", {}), {"text": "Out of stock"},
    ) == (True, "verified", True)


def test_regex_element_still_cannot_evaluate_in_task_types():
    # FIXTURE: the legacy boundary is preserved, not widened —
    # regex/element are detector-only legacy types; the
    # task_types evaluator reports them as cannot-evaluate,
    # never a false met.
    for kind in ("regex", "element"):
        assert evaluate_observation_condition(
            _obs(price=100, text="something changed"),
            {"kind": kind}, {"price": 200, "text": "something else"},
        ) == (None, "observed", False)


def test_stored_condition_evaluatable_flags_bad_rows():
    # FIXTURE: the migration's skip rule — a below_price with no
    # threshold and an unknown type are not evaluatable.
    assert stored_condition_evaluatable("below_price", {}) == (
        False, "below_price needs a threshold")
    assert stored_condition_evaluatable("teleport_when_ready", {})[0] is False
    assert stored_condition_evaluatable("below_price", {"threshold": 5})[0] is True


# ---------------------------------------------------------------------------
# B9 — compound conditions
# ---------------------------------------------------------------------------

def test_compound_resolves_both_legs_in_both_resolvers():
    # FIXTURE: the Nothing Phone example resolves to ONE stored
    # compound carrying BOTH legs, identically in both resolvers.
    expected = ("compound", {"operator": "and", "conditions": [
        {"kind": "availability", "condition_type": "availability",
         "condition_params": {}},
        {"kind": "absolute_price", "condition_type": "below_price",
         "condition_params": {"threshold": 30000.0}},
    ]})
    assert resolve_spec_condition(NOTHING_AND) == expected
    assert resolve_condition(NOTHING_AND) == expected
    or_result = resolve_spec_condition(NOTHING_OR)
    assert or_result[0] == "compound"
    assert or_result[1]["operator"] == "or"
    assert len(or_result[1]["conditions"]) == 2


@pytest.mark.parametrize("bad,reason", [
    ({"kind": "compound", "operator": "and", "conditions": [
        {"kind": "compound", "operator": "and", "conditions": [
            {"kind": "availability"}, {"kind": "absolute_price", "value": 1}]},
        {"kind": "availability"}]}, "nest"),
    ({"kind": "compound", "operator": "and", "conditions": [
        {"kind": "daily_price"}, {"kind": "availability"}]}, "digest leg"),
    ({"kind": "compound", "operator": "and", "conditions": [
        {"kind": "deadline"}, {"kind": "availability"}]}, "deadline leg"),
    ({"kind": "compound", "operator": "and", "conditions": [
        {"kind": "availability"}]}, "one leg"),
    ({"kind": "compound", "operator": "xor", "conditions": [
        {"kind": "availability"}, {"kind": "absolute_price", "value": 1}]},
     "bad operator"),
    ({"kind": "compound", "operator": "and", "conditions": [
        {"kind": "availability"}] * 6}, "too many legs"),
    ({"kind": "compound", "operator": "and", "conditions": [
        {"kind": "teleport_when_ready"}, {"kind": "availability"}]},
     "unknown leg"),
])
def test_compound_rejections(bad, reason):
    # FIXTURE: a malformed compound fails loudly at resolve time,
    # never becomes a different (single-leg) condition.
    with pytest.raises(SpecValidationError):
        resolve_spec_condition(bad)
    with pytest.raises(ValueError):
        resolve_condition(bad)


def test_spec_from_objective_compound_keeps_both_legs():
    # FIXTURE: a compound objective becomes a spec whose kind is
    # the first leg's kind, whose extraction covers BOTH legs'
    # fields (price + text/elements), and which validates clean.
    objective = {
        "raw": "tell me when Nothing Phone 3 is in stock and below 30000",
        "primary_intent": "monitor_product",
        "entities": {"product": "Nothing Phone 3"},
        "condition": NOTHING_AND,
        "target_url": "http://127.0.0.1/phone",
        "interval_seconds": 300,
    }
    spec = spec_from_objective(objective, chat_id="chat-1")
    assert spec.kind == "stock"
    assert spec.stored_condition_type == "compound"
    assert spec.stored_condition_params["operator"] == "and"
    assert len(spec.stored_condition_params["conditions"]) == 2
    assert spec.condition == NOTHING_AND
    fields = spec.extraction["fields"]
    assert "price" in fields and "text" in fields and "elements" in fields
    assert validate_spec(spec) == []
    assert extraction_fields_for_condition(NOTHING_AND) == fields


def test_task_types_compound_and_needs_both_legs():
    # FIXTURE: AND fires only when both hold — one holding alone
    # is silent.
    stored = _stored(*resolve_spec_condition(NOTHING_AND))
    both = _obs(price=29999, text="Nothing Phone 3. In stock. Add to cart.")
    prev = {"price": 35000, "text": "Nothing Phone 3. Out of stock."}
    assert evaluate_observation_condition(both, stored, prev) == (True, "verified", True)
    # Only the price leg holds (still out of stock).
    assert evaluate_observation_condition(
        _obs(price=29999, text="Nothing Phone 3. Out of stock."),
        stored, prev) == (False, "observed", False)
    # Only the stock leg holds (price still above threshold).
    assert evaluate_observation_condition(
        _obs(price=35000, text="Nothing Phone 3. In stock. Add to cart."),
        stored, prev) == (False, "observed", False)


def test_task_types_compound_or_fires_on_either_leg():
    # FIXTURE: OR fires when either leg holds.
    stored = _stored(*resolve_spec_condition(NOTHING_OR))
    prev = {"price": 35000, "text": "Nothing Phone 3. Out of stock."}
    assert evaluate_observation_condition(
        _obs(price=29999, text="Nothing Phone 3. Out of stock."),
        stored, prev) == (True, "verified", True)
    assert evaluate_observation_condition(
        _obs(price=35000, text="Nothing Phone 3. In stock. Add to cart."),
        stored, prev) == (True, "verified", True)
    assert evaluate_observation_condition(
        _obs(price=35000, text="Nothing Phone 3. Out of stock."),
        stored, prev) == (False, "observed", False)


def test_task_types_compound_thresholds_and_repeat_silence():
    # FIXTURE: the price leg is a strict threshold, and a compound
    # that still holds on the next tick stays silent (fire once
    # per genuine change).
    stored = _stored(*resolve_spec_condition(NOTHING_AND))
    prev = {"price": 35000, "text": "Nothing Phone 3. Out of stock."}
    in_stock = "Nothing Phone 3. In stock. Add to cart."
    # At exactly the threshold: not below, not met.
    assert evaluate_observation_condition(
        _obs(price=30000, text=in_stock), stored, prev)[0] is False
    # One rupee below: met.
    assert evaluate_observation_condition(
        _obs(price=29999, text=in_stock), stored, prev) == (True, "verified", True)
    # The next tick, still in stock and still below: met, silent.
    assert evaluate_observation_condition(
        _obs(price=29999, text=in_stock), stored,
        {"price": 29999, "text": in_stock}) == (True, "verified", False)


def test_task_types_compound_staggered_legs_fire():
    # FIXTURE: the legs need not flip on the same tick — stock
    # came back on an earlier tick, the price drops later, and
    # the AND still fires on the price-drop tick (the availability
    # leg is a state inside a compound, not a transition).
    stored = _stored(*resolve_spec_condition(NOTHING_AND))
    in_stock = "Nothing Phone 3. In stock. Add to cart."
    # Tick 1: stock came back, price still high — not met.
    assert evaluate_observation_condition(
        _obs(price=35000, text=in_stock), stored,
        {"price": 35000, "text": "Nothing Phone 3. Out of stock."}
    ) == (False, "observed", False)
    # Tick 2: price drops while still in stock — fires.
    assert evaluate_observation_condition(
        _obs(price=29999, text=in_stock), stored,
        {"price": 35000, "text": in_stock}) == (True, "verified", True)


def test_task_types_compound_price_drop_leg_fires_on_its_tick_only():
    # FIXTURE: a change leg inside a compound holds only on its
    # change tick — the compound does not re-fire on a flat price.
    condition = {"kind": "compound", "operator": "and", "conditions": [
        {"kind": "price_change"},
        {"kind": "availability"},
    ]}
    stored = _stored(*resolve_spec_condition(condition))
    in_stock = "Phone. In stock. Add to cart."
    assert evaluate_observation_condition(
        _obs(price=900, text=in_stock), stored,
        {"price": 1000, "text": "Phone. Out of stock."}) == (True, "verified", True)
    assert evaluate_observation_condition(
        _obs(price=900, text=in_stock), stored,
        {"price": 900, "text": in_stock})[0] is False


def test_task_types_compound_unevaluatable_leg_is_never_a_met():
    # FIXTURE: a compound with an unevaluatable leg (no previous
    # price for the drop leg) is "cannot evaluate" for AND, and
    # for OR it fires only if the OTHER leg decides it.
    and_stored = _stored(*resolve_spec_condition(
        {"kind": "compound", "operator": "and", "conditions": [
            {"kind": "price_change"}, {"kind": "availability"}]}))
    assert evaluate_observation_condition(
        _obs(price=900, text="Phone. In stock."), and_stored, None) == (
        None, "observed", False)
    or_stored = _stored(*resolve_spec_condition(
        {"kind": "compound", "operator": "or", "conditions": [
            {"kind": "price_change"}, {"kind": "availability"}]}))
    assert evaluate_observation_condition(
        _obs(price=900, text="Phone. In stock."), or_stored,
        {"text": "Phone. Out of stock."}) == (True, "verified", True)


def test_triggered_compound_legs_evaluated_independently():
    # FIXTURE: the detector's compound branch evaluates each leg
    # with the atomic rules (transition for stock, state for
    # below_price) and joins the firing summaries.
    before = {"text": "Nothing Phone 3. Out of stock.", "elements": [],
              "price": 35000.0}
    after = {"text": "Nothing Phone 3. In stock. Add to cart.",
             "elements": ["Add to cart"], "price": 29999.0}
    _, params = resolve_spec_condition(NOTHING_AND)
    met, summary = _triggered("compound", params, before, after)
    assert met is True
    assert "In stock" in summary and "29999" in summary
    assert _triggered("compound", params, before, {
        **after, "price": 35000.0})[0] is False
    assert _triggered("compound", params, before, {
        **after, "text": "Nothing Phone 3. Out of stock.",
        "elements": []})[0] is False
    with pytest.raises(ValueError):
        _triggered("compound", {"operator": "and", "conditions": [
            {"condition_type": "daily_price", "condition_params": {}},
            {"condition_type": "availability", "condition_params": {}}]},
            before, after)
    with pytest.raises(ValueError):
        _triggered("compound", {"operator": "and", "conditions": [
            {"condition_type": "teleport", "condition_params": {}},
            {"condition_type": "availability", "condition_params": {}}]},
            before, after)


def test_detector_compound_full_lifecycle(database):
    # FIXTURE: the compound lifecycle on the real tick path —
    # first run baselines, one leg alone is silent, both legs
    # fire once, a duplicate state is silent, and a genuine
    # re-entry (below -> above -> below to the SAME state) fires
    # again because dedup uses the last verdict, not the digest.
    _, params = resolve_spec_condition(NOTHING_AND)
    mission_id = _insert_mission(
        database, condition_type="compound", condition_params=params)
    base = time.time()
    out = {"text": "Nothing Phone 3. Out of stock.", "elements": [],
           "price": 35000.0}
    in_stock_cheap = {"text": "Nothing Phone 3. In stock. Add to cart.",
                      "elements": ["Add to cart"], "price": 29999.0}
    out_cheap = {"text": "Nothing Phone 3. Out of stock.", "elements": [],
                 "price": 29999.0}
    in_stock_dear = {"text": "Nothing Phone 3. In stock. Add to cart.",
                     "elements": ["Add to cart"], "price": 35000.0}
    # First run baselines — even though the compound is not met
    # here, the point is no event and a stored baseline.
    assert evaluate_observation(
        mission_id, out, observed_at=base, db_path=database) is None
    assert _watch_row(database, mission_id)["last_state_hash"]
    # Price leg alone: silent.
    assert evaluate_observation(
        mission_id, out_cheap, observed_at=base + 120,
        db_path=database) is None
    # Stock leg alone: silent.
    assert evaluate_observation(
        mission_id, in_stock_dear, observed_at=base + 240,
        db_path=database) is None
    # Both legs: fires once.
    event = evaluate_observation(
        mission_id, in_stock_cheap, observed_at=base + 360,
        db_path=database)
    assert event is not None
    assert "In stock" in event["summary"]
    assert len(_events(database, mission_id)) == 1
    # Same state again: silent (duplicate).
    assert evaluate_observation(
        mission_id, in_stock_cheap, observed_at=base + 480,
        db_path=database) is None
    assert len(_events(database, mission_id)) == 1
    # Back above threshold + out of stock: compound un-met, silent.
    assert evaluate_observation(
        mission_id, out, observed_at=base + 600,
        db_path=database) is None
    # Genuine re-entry to the SAME cheap/in-stock state: fires
    # again (last-verdict dedup, not digest dedup).
    event = evaluate_observation(
        mission_id, in_stock_cheap, observed_at=base + 720,
        db_path=database)
    assert event is not None
    assert len(_events(database, mission_id)) == 2


def test_detector_compound_or_fires_on_either_leg(database):
    # FIXTURE: the OR compound fires when either leg flips, on
    # the real tick path.
    _, params = resolve_spec_condition(NOTHING_OR)
    mission_id = _insert_mission(
        database, condition_type="compound", condition_params=params)
    base = time.time()
    out = {"text": "Nothing Phone 3. Out of stock.", "elements": [],
           "price": 35000.0}
    assert evaluate_observation(
        mission_id, out, observed_at=base, db_path=database) is None
    event = evaluate_observation(
        mission_id, {"text": "Nothing Phone 3. Out of stock.",
                     "elements": [], "price": 29999.0},
        observed_at=base + 120, db_path=database)
    assert event is not None
    assert len(_events(database, mission_id)) == 1


def test_modify_one_compound_leg_preserves_the_other(database):
    # FIXTURE: follow-up modification — the user changes the price
    # leg of a compound (30000 -> 25000); the stock leg is
    # preserved, the baseline is kept (same page), and row + spec
    # agree afterwards.
    _, params = resolve_spec_condition(NOTHING_AND)
    mission_id = _insert_mission(
        database, condition_type="compound", condition_params=params,
        spec=MonitorSpec(
            kind="stock", title="Nothing Phone 3",
            target_url="http://127.0.0.1/phone",
            extraction={"fields": ["price", "product_name", "text", "elements"]},
            condition=dict(NOTHING_AND),
            stored_condition_type="compound",
            stored_condition_params=params))
    evaluate_observation(
        mission_id, {"text": "Nothing Phone 3. Out of stock.",
                     "elements": [], "price": 35000.0}, db_path=database)
    baseline_hash = _watch_row(database, mission_id)["last_state_hash"]
    assert baseline_hash

    changed = {
        "kind": "compound", "operator": "and",
        "conditions": [
            {"kind": "availability"},
            {"kind": "absolute_price", "value": 25000, "operator": "below"},
        ],
    }
    result = apply_lifecycle_action(
        mission_id, "modify", condition=changed, db_path=database)
    assert result["ok"] is True, result
    row = _watch_row(database, mission_id)
    stored = json.loads(row["condition_params"])
    assert stored["operator"] == "and"
    assert [leg["condition_type"] for leg in stored["conditions"]] == [
        "availability", "below_price"]
    assert stored["conditions"][1]["condition_params"] == {"threshold": 25000.0}
    # Baseline kept: same page, only the condition changed.
    assert row["last_state_hash"] == baseline_hash
    assert row["baseline_status"] in ("pending", "verified")
    spec = read_spec(mission_id, db_path=database)
    assert spec.stored_condition_type == "compound"
    assert spec.condition == changed


def test_orchestrate_monitor_compound_end_to_end(database, monkeypatch):
    # FIXTURE: a compound watch created through the orchestration
    # pipeline keeps both legs in the row AND the spec, names
    # both in its confirmation, and a follow-up re-ask that
    # changes one leg updates the stored row (the upsert
    # same-settings comparison ignores compound legs, so the
    # pipeline reconciles through the lifecycle modify path).
    from app import monitor_check

    def _fake_fetch(url):
        return {"text": "Nothing Phone 3. In stock. Add to cart.",
                "elements": ["Add to cart"], "price": 29999.0,
                "price_info": {"currency": "INR", "source": "test"},
                "product_name": "Nothing Phone 3", "url": url}

    monkeypatch.setattr(monitor_check, "fetch_observation_with_browser_fallback",
                        _fake_fetch)
    objective = {
        "primary_intent": "monitor_product",
        "entities": {"product": "Nothing Phone 3"},
        "condition": NOTHING_AND,
        "target_url": "http://127.0.0.1/phone",
        "interval_seconds": 300,
    }
    result = asyncio.run(orchestrate_monitor(
        objective, None, chat_id="chat-1", db_path=database))
    assert result.state == "completed", result.message
    assert result.mission_id
    assert "in stock" in result.message and "30000" in result.message
    row = _watch_row(database, result.mission_id)
    assert row["condition_type"] == "compound"
    stored = json.loads(row["condition_params"])
    assert [leg["condition_type"] for leg in stored["conditions"]] == [
        "availability", "below_price"]
    spec = read_spec(result.mission_id, db_path=database)
    assert spec is not None
    assert spec.stored_condition_type == "compound"
    assert spec.condition == NOTHING_AND

    # Follow-up: same watch, price leg 30000 -> 25000.
    objective2 = dict(objective)
    objective2["condition"] = {
        "kind": "compound", "operator": "and",
        "conditions": [
            {"kind": "availability"},
            {"kind": "absolute_price", "value": 25000, "operator": "below"},
        ],
    }
    result2 = asyncio.run(orchestrate_monitor(
        objective2, None, chat_id="chat-1", db_path=database))
    assert result2.state == "completed", result2.message
    assert result2.mission_id == result.mission_id
    row2 = _watch_row(database, result.mission_id)
    stored2 = json.loads(row2["condition_params"])
    assert stored2["conditions"][1]["condition_params"] == {"threshold": 25000.0}
    assert stored2["conditions"][0]["condition_type"] == "availability"
    spec2 = read_spec(result.mission_id, db_path=database)
    assert spec2.stored_condition_params["conditions"][1][
        "condition_params"] == {"threshold": 25000.0}


@pytest.mark.xfail(strict=True, reason=(
    "B9-PARSE-GAP: objective.build_objective drops the stock leg "
    "of a stock+price request and keeps only absolute_price, so a "
    "compound never reaches the spec layer from raw text. "
    "objective.py is not owned by Stream 2; the spec -> storage -> "
    "evaluation -> notification chain proven above starts from a "
    "structured compound objective."))
def test_parse_preserves_both_compound_legs():
    # FIXTURE (pinned gap, not a pass): raw text in, compound
    # objective out — both legs preserved through the parse step.
    from app.objective import build_objective

    objective = build_objective(
        "tell me when Nothing Phone 3 is in stock and below 30000")
    assert objective is not None
    assert objective.condition == NOTHING_AND

