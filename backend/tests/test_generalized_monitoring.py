"""Generalized monitoring — Stream A (§1, §5, §6).

Proves monitoring is not price-only and not baseline-only:

* §1 — structured specs for price / stock / website-change /
  results / listings / release objectives, plus the deadline and
  email-event routes that are NOT web watches.
* §5 — the full lifecycle on a real objective: validate -> initial
  observation -> verified baseline -> scheduled ticks -> compare ->
  notify into the originating conversation -> pause / resume /
  modify / cancel, with a pending-baseline state (never a fake
  operational watch) when the first observation fails.
* §6 — the failure taxonomy: every failure kind maps to the right
  status, a failed tick never overwrites a verified baseline, and
  a watch recovers after a transient failure.

Verification labels (every test states its own):
* FIXTURE — the controlled dynamic fixture server below
  (127.0.0.1): a page whose content the test itself changes, so a
  "change" is a real change of a running page through the real
  scheduler tick. CONTROLLED, never presented as an external
  retailer's actual price change.
* MOCK — a monkeypatched fetch (used only for the
  initial-observation-failure case, where the failure *is* the
  input under test).
* LIVE — nothing in this file is LIVE: no external site is read.
  External retrieval is covered by test_browser_price.py (local
  fixture + a recorded live Flipkart read, 2026-12-03).
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import db
from app.change_detector import _triggered, evaluate_observation
from app.monitoring_spec import (
    AUTHENTICATION_REQUIRED, BROWSER_DISCONNECTED, EXTRACTION_FAILURE,
    INVALID_TARGET, PERMISSION_REQUIRED, PROVIDER_UNAVAILABLE,
    TEMPORARY_NETWORK_FAILURE, WEBSITE_UNAVAILABLE, MonitorSpec,
    SpecValidationError, apply_lifecycle_action, classify_failure,
    get_baseline_status, get_monitor_status, lifecycle_state,
    mark_baseline_pending, persist_spec, read_spec, resolve_spec_condition,
    spec_from_objective, validate_observation, validate_spec,
)

# ---------------------------------------------------------------------------
# Controlled dynamic fixture server (FIXTURE — content changes are
# driven by the test, through the real HTTP fetch + scheduler tick).
# ---------------------------------------------------------------------------

STATE = {
    "price": 1299.0,
    "in_stock": False,
    "releases": ["v1.2.3"],
    "jobs": ["Alpha Intern", "Beta Intern"],
    "page_text": "Results page. The semester results will be published soon.",
    "flaky503": False,
}


def _price_html() -> str:
    return (
        "<html><head><title>Acme Phone X</title>"
        '<script type="application/ld+json">'
        '{"@context": "https://schema.org", "@type": "Product", '
        f'"name": "Acme Phone X", "offers": {{"@type": "Offer", '
        f'"price": "{STATE["price"]:g}", "priceCurrency": "INR"}}}}'
        "</script></head><body><h1>Acme Phone X</h1>"
        f"<p>Flagship phone. Price today {STATE['price']:g}.</p></body></html>"
    )


def _stock_html() -> str:
    if STATE["in_stock"]:
        stock = '<p id="stock">In stock</p><button>Add to cart</button>'
    else:
        stock = '<p id="stock">Out of stock</p><button disabled>Notify me when available</button>'
    return (
        "<html><head><title>Acme Phone X</title></head><body>"
        f"<h1>Acme Phone X</h1>{stock}</body></html>"
    )


def _releases_html() -> str:
    items = "".join(f"<li>{v}</li>" for v in STATE["releases"])
    return (
        "<html><head><title>Acme Widget releases</title></head><body>"
        f"<h1>Acme Widget releases</h1><ul>{items}</ul></body></html>"
    )


def _jobs_html() -> str:
    items = "".join(f'<a class="job">{j}</a>' for j in STATE["jobs"])
    return (
        "<html><head><title>Internships</title></head><body>"
        f"<h1>Internship listings</h1><div>{items}</div></body></html>"
    )


def _page_html() -> str:
    return (
        "<html><head><title>Results</title></head><body>"
        f"<h1>University results</h1><p>{STATE['page_text']}</p></body></html>"
    )


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test log clean
        pass

    def _send(self, body: str, status: int = 200) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        ua = self.headers.get("User-Agent") or ""
        if self.path.startswith("/flaky"):
            # 503 to the monitor UA only (the live Flipkart shape);
            # a real browser gets the page.
            if STATE["flaky503"] and ua.startswith("PrivAgent-monitor"):
                self._send("<html><body>blocked</body></html>", status=503)
                return
            self._send(_price_html())
        elif self.path.startswith("/price"):
            self._send(_price_html())
        elif self.path.startswith("/stock"):
            self._send(_stock_html())
        elif self.path.startswith("/releases"):
            self._send(_releases_html())
        elif self.path.startswith("/jobs"):
            self._send(_jobs_html())
        elif self.path.startswith("/page"):
            self._send(_page_html())
        else:
            self._send("not found", status=404)


@pytest.fixture(scope="module")
def fixture_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = str(tmp_path / "generalized-monitoring.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    from app.monitoring_scheduler import ensure_stream_c_schema
    from app.monitoring_spec import ensure_monitoring_spec_schema

    ensure_stream_c_schema(path)
    ensure_monitoring_spec_schema(path)
    return path


def _insert_mission(database, *, title="Watch", url="http://127.0.0.1:9/x",
                    condition_type="text_change", params=None,
                    chat_id="chat-1", interval=60, status="active"):
    mission_id = str(uuid.uuid4())
    with db.get_connection(database) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, conversation_id, title, target_url, trigger_type, schedule_cron,
                interval_seconds, condition_type, condition_params, status,
                created_at, next_run_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mission_id, chat_id, title, url, "interval", None, interval,
             condition_type, json.dumps(params or {}), status,
             time.time(), time.time() - 1))
    return mission_id


def _row(database, mission_id):
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone()
    return dict(row) if row else None


def _events(database, mission_id):
    with db.get_connection(database) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM monitoring_events WHERE mission_id=? ORDER BY detected_at",
            (mission_id,)).fetchall()]


def _tick(database, mission_id, url):
    """One real scheduler tick (HTTP path, no extension in tests)."""
    from app.monitoring_scheduler import execute_monitor

    mission = _row(database, mission_id)
    assert mission is not None
    asyncio.run(execute_monitor(mission))
    # The tick advanced next_run_at; make it due again for the test.
    with db.get_connection(database) as conn:
        conn.execute("UPDATE monitoring_missions SET next_run_at=? WHERE id=?",
                     (time.time() - 1, mission_id))


def _objective(intent, *, product=None, url=None, condition=None, interval=300):
    return {
        "raw": f"{intent} {product or ''}",
        "primary_intent": intent,
        "entities": {"product": product} if product else {},
        "condition": condition,
        "target_url": url,
        "interval_seconds": interval,
    }


# ---------------------------------------------------------------------------
# §1 — the structured spec.
# ---------------------------------------------------------------------------

def test_spec_from_objective_price(fixture_server):
    spec = spec_from_objective(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/price",
        condition={"kind": "absolute_price", "value": 1000, "operator": "below"}),
        chat_id="chat-price")
    assert spec.kind == "price"
    assert spec.stored_condition_type == "below_price"
    assert spec.stored_condition_params == {"threshold": 1000.0}
    assert spec.interval_seconds == 300
    assert spec.extraction["fields"] == ["price", "product_name"]
    assert spec.notification["chat_id"] == "chat-price"
    assert validate_spec(spec) == []


def test_spec_from_objective_stock_release_listings_website(fixture_server):
    stock = spec_from_objective(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/stock",
        condition={"kind": "availability", "value": True, "operator": "=="}),
        chat_id="chat-stock")
    assert (stock.kind, stock.stored_condition_type) == ("stock", "availability")
    assert stock.extraction["fields"] == ["text", "elements"]

    release = spec_from_objective(_objective(
        "monitor_website", product="Acme Widget",
        url=fixture_server + "/releases",
        condition={"kind": "release", "value": True, "operator": "=="}),
        chat_id="chat-release")
    assert (release.kind, release.stored_condition_type) == ("release", "release")

    listings = spec_from_objective(_objective(
        "monitor_new_listings", product="SDE internships",
        url=fixture_server + "/jobs",
        condition={"kind": "new_listing", "value": True, "operator": "=="}),
        chat_id="chat-jobs")
    assert (listings.kind, listings.stored_condition_type) == ("listings", "new_listings")

    page = spec_from_objective(_objective(
        "monitor_website", product="University results",
        url=fixture_server + "/page",
        condition={"kind": "website_change", "value": True, "operator": "=="}),
        chat_id="chat-page")
    assert (page.kind, page.stored_condition_type) == ("website_change", "text_change")
    assert validate_spec(page) == []


def test_spec_condition_mapping_table():
    assert resolve_spec_condition({"kind": "percent_discount", "value": 10}) == (
        "price_drop", {"min_percent": 10.0})
    assert resolve_spec_condition({"kind": "price_change"}) == (
        "price_drop", {"min_percent": 0})
    assert resolve_spec_condition({"kind": "daily_price"}) == ("daily_price", {})
    assert resolve_spec_condition({"kind": "availability"}) == ("availability", {})
    assert resolve_spec_condition({"kind": "website_change"}) == ("text_change", {})
    assert resolve_spec_condition({"kind": "new_listing"}) == ("new_listings", {})
    assert resolve_spec_condition({"kind": "release"}) == ("release", {})
    assert resolve_spec_condition(None) is None
    with pytest.raises(SpecValidationError):
        resolve_spec_condition({"kind": "somewhat_cheaper"})


def test_spec_deadline_is_not_a_watch_it_routes_to_a_reminder():
    with pytest.raises(SpecValidationError) as exc:
        spec_from_objective(_objective(
            "monitor_product", product="Jolly application",
            url="http://127.0.0.1:9/deadline",
            condition={"kind": "deadline", "value": "2026-12-05"}))
    assert exc.value.route == "scheduled_reminder"


def test_spec_email_event_routes_to_an_email_mission():
    with pytest.raises(SpecValidationError) as exc:
        spec_from_objective(_objective(
            "monitor_inbox", product=None, url=None,
            condition={"kind": "email_event", "value": True}))
    assert exc.value.route == "email_mission"


def test_spec_validation_rejects_bad_specs(fixture_server):
    bad_url = MonitorSpec(kind="price", title="X", target_url="ftp://example.com/x",
                          extraction={"fields": ["price"]},
                          condition={"kind": "absolute_price", "value": 100},
                          interval_seconds=300)
    assert any("http(s)" in e for e in validate_spec(bad_url))
    bad_interval = MonitorSpec(kind="price", title="X",
                               target_url=fixture_server + "/price",
                               extraction={"fields": ["price"]},
                               condition={"kind": "absolute_price", "value": 100},
                               interval_seconds=30)
    assert any("at least 60" in e for e in validate_spec(bad_interval))
    no_target = MonitorSpec(kind="price", title="X", target_url=None,
                            extraction={"fields": ["price"]},
                            condition={"kind": "absolute_price", "value": 100},
                            interval_seconds=300)
    assert any("target_url" in e for e in validate_spec(no_target))
    with pytest.raises(SpecValidationError):
        spec_from_objective(_objective("monitor_product", product="X",
                                       url=None,
                                       condition={"kind": "absolute_price",
                                                  "value": 100}))


def test_spec_persists_and_reads_back(database, fixture_server):
    mission_id = _insert_mission(database, title="Acme Phone X",
                                 url=fixture_server + "/price",
                                 condition_type="below_price",
                                 params={"threshold": 1000})
    spec = spec_from_objective(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/price",
        condition={"kind": "absolute_price", "value": 1000, "operator": "below"}),
        chat_id="chat-1")
    persist_spec(mission_id, spec, db_path=database)
    back = read_spec(mission_id, db_path=database)
    assert back is not None
    assert back.kind == "price"
    assert back.stored_condition_type == "below_price"
    assert back.notification["chat_id"] == "chat-1"
    assert read_spec(str(uuid.uuid4()), db_path=database) is None


# ---------------------------------------------------------------------------
# §6 — failure taxonomy (unit, FIXTURE strings).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reason,expected", [
    ("Monitor HTTP check failed: HTTP 401", AUTHENTICATION_REQUIRED),
    ("token refresh did not return a new token", AUTHENTICATION_REQUIRED),
    ("Monitor HTTP check failed: HTTP 403", PERMISSION_REQUIRED),
    ("example.com is not on the domain allow-list", PERMISSION_REQUIRED),
    ("monitor observation was not verified: EXTENSION_DISCONNECTED", BROWSER_DISCONNECTED),
    ("browser read unavailable: no Chromium found", PROVIDER_UNAVAILABLE),
    ("provider unavailable: no provider configured", PROVIDER_UNAVAILABLE),
    ("Monitor HTTP check failed: [Errno -2] Name or service not known", TEMPORARY_NETWORK_FAILURE),
    ("Monitor HTTP check failed: timed out", TEMPORARY_NETWORK_FAILURE),
    ("Monitor HTTP check failed: HTTP 404", WEBSITE_UNAVAILABLE),
    ("browser could not load the page (Chrome showed an error page)", WEBSITE_UNAVAILABLE),
    ("Monitor HTTP check failed: HTTP 503", WEBSITE_UNAVAILABLE),
    ("Monitor HTTP check refused http://10.0.0.1/: private host", INVALID_TARGET),
    ("extraction_failure: observation carried no usable content", EXTRACTION_FAILURE),
    ("something completely unrecognised", EXTRACTION_FAILURE),
])
def test_classify_failure_maps_each_kind(reason, expected):
    assert classify_failure(reason) == expected


def test_empty_observation_is_an_extraction_failure_not_an_observation(database):
    mission_id = _insert_mission(database, title="Acme Phone X",
                                 condition_type="price_drop", params={"min_percent": 0})
    assert evaluate_observation(
        mission_id, {"text": "₹100"}, observed_at=100, db_path=database) is None
    before = _row(database, mission_id)
    assert before["last_state_hash"]
    with pytest.raises(ValueError, match="extraction_failure"):
        evaluate_observation(
            mission_id, {"text": "", "elements": [], "price": None},
            observed_at=160, db_path=database)
    after = _row(database, mission_id)
    # The failed observation did NOT overwrite the verified baseline.
    assert after["last_state_hash"] == before["last_state_hash"]
    assert after["last_state_json"] == before["last_state_json"]


def test_validate_observation_accepts_text_or_elements_or_price():
    assert validate_observation({"text": "hello"})[0] is True
    assert validate_observation({"text": "", "elements": ["Buy now"]})[0] is True
    assert validate_observation({"text": "", "price": 1299.0})[0] is True
    ok, kind, _ = validate_observation({"text": "  ", "elements": []})
    assert ok is False and kind == EXTRACTION_FAILURE


# ---------------------------------------------------------------------------
# §6 — detector conditions for the new kinds (unit, FIXTURE).
# ---------------------------------------------------------------------------

def test_availability_fires_only_on_out_of_stock_to_in_stock():
    before = {"text": "Acme Phone X. Out of stock.", "elements": [], "price": None}
    after = {"text": "Acme Phone X. In stock. Add to cart.", "elements": ["Add to cart"], "price": None}
    assert _triggered("availability", {}, before, after) == (True, "Back in stock")
    assert _triggered("availability", {}, after, after)[0] is False
    assert _triggered("availability", {}, after, before)[0] is False
    # Always in stock: no transition, no alert.
    assert _triggered("availability", {}, after, after) == (False, "In stock (no change)")


def test_release_fires_only_for_a_new_version_token():
    before = {"text": "Releases v1.2.3", "elements": ["v1.2.3"], "price": None}
    after = {"text": "Releases v1.2.3 v1.3.0", "elements": ["v1.2.3", "v1.3.0"], "price": None}
    fired, summary = _triggered("release", {}, before, after)
    assert fired is True and "v1.3.0" in summary
    assert _triggered("release", {}, before, before)[0] is False
    # No prior version at all: baseline it, do not alert on everything.
    assert _triggered("release", {},
                      {"text": "", "elements": [], "price": None}, after)[0] is False


def test_website_change_ignores_volatile_noise_but_not_real_change(database):
    mission_id = _insert_mission(database, title="Results",
                                 condition_type="text_change", params={})
    assert evaluate_observation(
        mission_id, {"text": "Results out soon. Updated 09:28, 1,234 views"},
        observed_at=100, db_path=database) is None
    # Only a timestamp / counter changed: silent.
    assert evaluate_observation(
        mission_id, {"text": "Results out soon. Updated 10:41, 1,301 views"},
        observed_at=160, db_path=database) is None
    # Real content changed: fires.
    event = evaluate_observation(
        mission_id, {"text": "Results published. Check your roll number."},
        observed_at=220, db_path=database)
    assert event is not None and "changed" in event["summary"].lower()


# ---------------------------------------------------------------------------
# §5 — lifecycle: initial observation failure -> pending baseline.
# ---------------------------------------------------------------------------

def test_initial_observation_failure_is_pending_baseline_not_operational(
        database, fixture_server, monkeypatch):
    from app.monitoring_orchestration import orchestrate_monitor

    def _boom(*args, **kwargs):
        raise RuntimeError("Monitor HTTP check failed: HTTP 503")

    monkeypatch.setattr(
        "app.monitor_check.fetch_observation_with_browser_fallback", _boom)
    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/price",
        condition={"kind": "absolute_price", "value": 1000, "operator": "below"},
        interval=300), chat_id="chat-pending", db_path=database))
    assert result.mission_id is not None
    assert result.baseline["status"] == "baseline_pending"
    status = get_monitor_status(result.mission_id, db_path=database)
    assert status is not None
    assert status["lifecycle_state"] == "pending_baseline"
    assert status["baseline_status"] == "pending"
    assert status["last_state_hash"] in (None, "")
    assert status["last_failure_kind"] in (WEBSITE_UNAVAILABLE, TEMPORARY_NETWORK_FAILURE)
    # The watch row exists and is scheduled — but nothing claims it
    # has a baseline, and the spec is stored with a pending baseline.
    assert read_spec(result.mission_id, db_path=database) is not None
    assert read_spec(result.mission_id, db_path=database).baseline["status"] == "pending"


def test_identity_mismatch_is_blocked_not_baselined(database, fixture_server):
    from app.monitoring_orchestration import orchestrate_monitor

    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_product", product="Some Other Phone",
        url=fixture_server + "/price",
        condition={"kind": "absolute_price", "value": 1000, "operator": "below"},
        interval=300), chat_id="chat-blocked", db_path=database))
    assert result.state == "blocked"
    status = get_monitor_status(result.mission_id, db_path=database)
    assert status["lifecycle_state"] == "blocked"
    assert status["baseline_status"] == "blocked"
    assert not status["last_state_hash"]


def test_successful_initial_observation_is_a_verified_baseline(
        database, fixture_server):
    from app.monitoring_orchestration import orchestrate_monitor

    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/price",
        condition={"kind": "absolute_price", "value": 1000, "operator": "below"},
        interval=300), chat_id="chat-ok", db_path=database))
    assert result.state == "completed"
    assert result.baseline["price"] == 1299.0
    status = get_monitor_status(result.mission_id, db_path=database)
    assert status["lifecycle_state"] == "active"
    assert status["baseline_status"] == "verified"
    assert status["last_state_hash"]


# ---------------------------------------------------------------------------
# §5 — pause / resume / modify / cancel on the SAME objective.
# ---------------------------------------------------------------------------

def test_lifecycle_pause_resume_modify_cancel_same_objective(database, fixture_server):
    from app.monitoring_orchestration import orchestrate_monitor
    from app.monitoring_scheduler import claim_due

    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_website", product="Acme Widget",
        url=fixture_server + "/releases",
        condition={"kind": "release", "value": True, "operator": "=="},
        interval=300), chat_id="chat-life", db_path=database))
    mission_id = result.mission_id
    assert get_monitor_status(mission_id, db_path=database)["lifecycle_state"] == "active"

    # Pause: the scheduler no longer claims it.
    out = apply_lifecycle_action(mission_id, "pause", db_path=database)
    assert out["ok"] is True and out["lifecycle_state"] == "paused"
    assert _row(database, mission_id)["status"] == "paused"
    assert all(c["id"] != mission_id
               for c in claim_due(now=time.time(), db_path=database))

    # Resume: claimable again.
    out = apply_lifecycle_action(mission_id, "resume", db_path=database)
    assert out["ok"] is True and out["lifecycle_state"] == "active"
    with db.get_connection(database) as conn:
        conn.execute("UPDATE monitoring_missions SET next_run_at=? WHERE id=?",
                     (time.time() - 1, mission_id))
    assert any(c["id"] == mission_id
               for c in claim_due(now=time.time(), db_path=database))

    # Modify the interval in place: same mission, new cadence.
    out = apply_lifecycle_action(mission_id, "modify", interval_seconds=600,
                                 db_path=database)
    assert out["ok"] is True
    assert _row(database, mission_id)["interval_seconds"] == 600
    assert apply_lifecycle_action(mission_id, "modify", interval_seconds=30,
                                  db_path=database)["ok"] is False
    assert _row(database, mission_id)["interval_seconds"] == 600

    # Modify the target: the old baseline is meaningless — it is
    # cleared and the watch goes back to pending_baseline.
    out = apply_lifecycle_action(mission_id, "modify",
                                 target_url=fixture_server + "/page",
                                 db_path=database)
    assert out["ok"] is True and out["lifecycle_state"] == "pending_baseline"
    row = _row(database, mission_id)
    assert row["target_url"] == fixture_server + "/page"
    assert row["last_state_hash"] in (None, "")
    assert row["baseline_status"] == "pending"

    # Cancel: the scheduler never claims it again.
    out = apply_lifecycle_action(mission_id, "cancel", db_path=database)
    assert out["ok"] is True and out["lifecycle_state"] == "cancelled"
    assert all(c["id"] != mission_id
               for c in claim_due(now=time.time(), db_path=database))
    assert apply_lifecycle_action(str(uuid.uuid4()), "pause",
                                  db_path=database)["ok"] is False


# ---------------------------------------------------------------------------
# §5/§6 — CONTROLLED end-to-end through the real scheduler tick.
# FIXTURE: the page content is changed by the test itself.
# ---------------------------------------------------------------------------

def test_controlled_price_watch_full_lifecycle_via_scheduler(database, fixture_server):
    """CONTROLLED: price 1299 -> 999 -> 899 on the fixture page.

    Proves the complete running system, not just baseline creation:
    initial observation, baseline persistence, a later scheduled
    observation, genuine condition evaluation, no-change silence,
    a condition-satisfied notification in the originating chat,
    duplicate-notification prevention, pause/resume/cancel, and
    restart persistence. The price change is the test's own fixture
    edit — never presented as an external retailer's price change.
    """
    from app.monitoring_orchestration import orchestrate_monitor
    from app.monitoring_scheduler import claim_due

    STATE["price"] = 1299.0
    # The originating chat must exist: messages.chat_id is a foreign
    # key to chats(id), so the broadcast's chat post fails (silently,
    # by design in broadcast_event) without it — exactly as in
    # production, where the watch is always created from a real chat.
    with db.get_connection(database) as conn:
        conn.execute("INSERT INTO chats (id, title, status) VALUES (?, ?, 'active')",
                     ("chat-e2e-price", "e2e price watch"))
    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/price",
        condition={"kind": "absolute_price", "value": 1000, "operator": "below"},
        interval=60), chat_id="chat-e2e-price", db_path=database))
    mission_id = result.mission_id
    assert result.state == "completed"
    assert get_monitor_status(mission_id, db_path=database)["lifecycle_state"] == "active"
    # The 60 s alert cooldown would suppress a second genuine alert
    # arriving seconds later in this test; disable it for the
    # controlled run (the dedup-by-state-hash is what this test
    # proves, and the cooldown is covered by existing tests).
    with db.get_connection(database) as conn:
        conn.execute("UPDATE monitoring_missions SET alert_cooldown_seconds=0 WHERE id=?",
                     (mission_id,))

    # Tick 2, unchanged: silent, no event, baseline intact.
    _tick(database, mission_id, fixture_server + "/price")
    assert _events(database, mission_id) == []

    # The controlled change: 1299 -> 999 (below the 1000 threshold).
    STATE["price"] = 999.0
    _tick(database, mission_id, fixture_server + "/price")
    events = _events(database, mission_id)
    assert len(events) == 1
    assert "999" in events[0]["summary"]
    assert "below" in events[0]["summary"].lower()

    # Notification reached the ORIGINATING chat, and no other chat.
    # (Use get_messages, not raw SQL: message content is
    # Fernet-encrypted at rest — raw SQL sees ciphertext.)
    msgs = db.get_messages("chat-e2e-price", db_path=database)
    other = db.get_messages("chat-other", db_path=database)
    assert any("999" in (m.get("content") or "") for m in msgs), msgs
    assert other == []
    # ... and a durable outbox row exists for the reconnect pull.
    with db.get_connection(database) as conn:
        outbox = [dict(r) for r in conn.execute(
            "SELECT * FROM notification_outbox WHERE ref_id=?",
            (events[0]["id"],)).fetchall()]
    assert outbox and outbox[0]["conversation_id"] == "chat-e2e-price"

    # Tick 3, unchanged since the alert: duplicate prevented.
    _tick(database, mission_id, fixture_server + "/price")
    assert len(_events(database, mission_id)) == 1

    # A further genuine change (999 -> 899) alerts again, once.
    STATE["price"] = 899.0
    _tick(database, mission_id, fixture_server + "/price")
    assert len(_events(database, mission_id)) == 2

    # Restart persistence: a fresh connection to the same file sees
    # the mission, its verified baseline and both events.
    fresh = sqlite3.connect(database)
    try:
        row = fresh.execute(
            "SELECT status, baseline_status, last_state_hash FROM monitoring_missions WHERE id=?",
            (mission_id,)).fetchone()
        assert row[0] == "active" and row[1] == "verified" and row[2]
        assert fresh.execute(
            "SELECT COUNT(*) FROM monitoring_events WHERE mission_id=?",
            (mission_id,)).fetchone()[0] == 2
    finally:
        fresh.close()
    db.init_db(database)
    assert any(c["id"] == mission_id
               for c in claim_due(now=time.time(), db_path=database))

    # Pause / resume / cancel through the lifecycle API.
    assert apply_lifecycle_action(mission_id, "pause", db_path=database)["ok"]
    assert all(c["id"] != mission_id
               for c in claim_due(now=time.time(), db_path=database))
    assert apply_lifecycle_action(mission_id, "resume", db_path=database)["ok"]
    assert apply_lifecycle_action(mission_id, "cancel", db_path=database)["ok"]
    assert all(c["id"] != mission_id
               for c in claim_due(now=time.time(), db_path=database))


def test_controlled_stock_watch_via_scheduler(database, fixture_server):
    """CONTROLLED: fixture stock flips out-of-stock -> in-stock."""
    from app.monitoring_orchestration import orchestrate_monitor

    STATE["in_stock"] = False
    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/stock",
        condition={"kind": "availability", "value": True, "operator": "=="},
        interval=60), chat_id="chat-e2e-stock", db_path=database))
    mission_id = result.mission_id
    assert result.state == "completed"
    _tick(database, mission_id, fixture_server + "/stock")
    assert _events(database, mission_id) == []
    STATE["in_stock"] = True
    _tick(database, mission_id, fixture_server + "/stock")
    events = _events(database, mission_id)
    assert len(events) == 1 and "Back in stock" in events[0]["summary"]


def test_controlled_release_watch_via_scheduler(database, fixture_server):
    """CONTROLLED: fixture release list gains v1.3.0."""
    from app.monitoring_orchestration import orchestrate_monitor

    STATE["releases"] = ["v1.2.3"]
    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_website", product="Acme Widget",
        url=fixture_server + "/releases",
        condition={"kind": "release", "value": True, "operator": "=="},
        interval=60), chat_id="chat-e2e-release", db_path=database))
    mission_id = result.mission_id
    assert result.state == "completed"
    _tick(database, mission_id, fixture_server + "/releases")
    assert _events(database, mission_id) == []
    STATE["releases"] = ["v1.2.3", "v1.3.0"]
    _tick(database, mission_id, fixture_server + "/releases")
    events = _events(database, mission_id)
    assert len(events) == 1 and "v1.3.0" in events[0]["summary"]


def test_controlled_internship_listings_watch_via_scheduler(database, fixture_server):
    """CONTROLLED: fixture internship page gains a new listing."""
    from app.monitoring_orchestration import orchestrate_monitor

    STATE["jobs"] = ["Alpha Intern", "Beta Intern"]
    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_new_listings", product="SDE internships",
        url=fixture_server + "/jobs",
        condition={"kind": "new_listing", "value": True, "operator": "=="},
        interval=60), chat_id="chat-e2e-jobs", db_path=database))
    mission_id = result.mission_id
    assert result.state == "completed"
    assert get_monitor_status(mission_id, db_path=database)["lifecycle_state"] in (
        "pending_baseline", "active")
    _tick(database, mission_id, fixture_server + "/jobs")
    assert _events(database, mission_id) == []
    STATE["jobs"] = ["Alpha Intern", "Beta Intern", "Gamma Intern"]
    _tick(database, mission_id, fixture_server + "/jobs")
    events = _events(database, mission_id)
    assert len(events) == 1 and "Gamma Intern" in events[0]["summary"]
    # The reordered-same-set tick after the alert stays silent.
    _tick(database, mission_id, fixture_server + "/jobs")
    assert len(_events(database, mission_id)) == 1


def test_controlled_website_change_watch_via_scheduler(database, fixture_server):
    """CONTROLLED: fixture results page text changes for real."""
    from app.monitoring_orchestration import orchestrate_monitor

    STATE["page_text"] = "Results page. The semester results will be published soon."
    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_website", product="University results",
        url=fixture_server + "/page",
        condition={"kind": "website_change", "value": True, "operator": "=="},
        interval=60), chat_id="chat-e2e-page", db_path=database))
    mission_id = result.mission_id
    assert result.state == "completed"
    _tick(database, mission_id, fixture_server + "/page")
    assert _events(database, mission_id) == []
    STATE["page_text"] = "Results published. Check your roll number."
    _tick(database, mission_id, fixture_server + "/page")
    assert len(_events(database, mission_id)) == 1


# ---------------------------------------------------------------------------
# §6 — failure recovery through the real scheduler tick (FIXTURE).
# ---------------------------------------------------------------------------

def test_failed_tick_keeps_baseline_then_recovers(database, fixture_server, monkeypatch):
    """CONTROLLED: /flaky returns 503 to the monitor UA, then 200.

    The browser fall-through is disabled by monkeypatching Chromium
    discovery to None (the browser path is then honestly
    unavailable, exactly as on a machine without Chromium) so the
    tick exercises the HTTP-failure path. The failed tick must not
    touch the verified baseline; the next good tick must clear the
    failure count and update the baseline.
    """
    from app.monitoring_orchestration import orchestrate_monitor

    monkeypatch.setattr("app.browser_read.find_chromium", lambda: None)
    STATE["flaky503"] = False
    STATE["price"] = 1299.0
    result = asyncio.run(orchestrate_monitor(_objective(
        "monitor_product", product="Acme Phone X",
        url=fixture_server + "/flaky",
        condition={"kind": "absolute_price", "value": 1000, "operator": "below"},
        interval=60), chat_id="chat-flaky", db_path=database))
    mission_id = result.mission_id
    baseline_hash = _row(database, mission_id)["last_state_hash"]
    assert baseline_hash

    STATE["flaky503"] = True
    _tick(database, mission_id, fixture_server + "/flaky")
    row = _row(database, mission_id)
    assert row["consecutive_failures"] == 1
    assert row["status"] == "active"  # transient: still retrying
    assert row["last_failure_kind"] == WEBSITE_UNAVAILABLE
    assert row["last_state_hash"] == baseline_hash  # baseline untouched
    assert _events(database, mission_id) == []

    STATE["flaky503"] = False
    STATE["price"] = 999.0
    _tick(database, mission_id, fixture_server + "/flaky")
    row = _row(database, mission_id)
    assert row["consecutive_failures"] == 0  # recovered
    assert row["last_state_hash"] != baseline_hash  # baseline moved on
    assert len(_events(database, mission_id)) == 1  # below-1000 fired


def test_permanent_failure_stops_the_watch_at_once(database):
    from app.monitoring_scheduler import _record_monitor_failure

    mission_id = _insert_mission(database, title="Gmail watch",
                                 url="http://127.0.0.1:9/x")
    status, death = _record_monitor_failure(
        mission_id, "HTTP 401 Unauthorized", db_path=database)
    assert status == "failed"
    assert death is not None and "401" in death["summary"]
    row = _row(database, mission_id)
    assert row["status"] == "failed"
    assert row["last_failure_kind"] == AUTHENTICATION_REQUIRED
    # ... while a transient failure only counts, and stays active.
    mission2 = _insert_mission(database, title="Flaky watch",
                               url="http://127.0.0.1:9/x")
    status, death = _record_monitor_failure(
        mission2, "Monitor HTTP check failed: timed out", db_path=database)
    assert (status, death) == ("active", None)
    assert _row(database, mission2)["consecutive_failures"] == 1
    assert _row(database, mission2)["last_failure_kind"] == TEMPORARY_NETWORK_FAILURE


def test_five_transient_failures_stop_the_watch(database):
    from app.monitoring_scheduler import _record_monitor_failure

    mission_id = _insert_mission(database, title="Down watch",
                                 url="http://127.0.0.1:9/x")
    for _ in range(4):
        status, death = _record_monitor_failure(
            mission_id, "Monitor HTTP check failed: HTTP 503", db_path=database)
        assert (status, death) == ("active", None)
    status, death = _record_monitor_failure(
        mission_id, "Monitor HTTP check failed: HTTP 503", db_path=database)
    assert status == "failed" and death is not None
    assert _row(database, mission_id)["status"] == "failed"
    assert "5 consecutive" in death["summary"]


def test_lifecycle_state_vocabulary(database):
    assert lifecycle_state(None) == "unknown"
    assert lifecycle_state({"status": "active", "baseline_status": "pending",
                            "last_state_hash": None}) == "pending_baseline"
    assert lifecycle_state({"status": "active", "baseline_status": "verified",
                            "last_state_hash": "abc"}) == "active"
    assert lifecycle_state({"status": "active", "baseline_status": "blocked",
                            "last_state_hash": None}) == "blocked"
    assert lifecycle_state({"status": "paused", "baseline_status": "verified",
                            "last_state_hash": "abc"}) == "paused"
    assert get_monitor_status(str(uuid.uuid4()), db_path=database) is None
    assert get_baseline_status(str(uuid.uuid4()), db_path=database) == "pending"


def test_mark_baseline_pending_records_the_failure_kind(database):
    mission_id = _insert_mission(database, title="Pending watch")
    mark_baseline_pending(mission_id, reason="Monitor HTTP check failed: HTTP 503",
                          db_path=database)
    assert get_baseline_status(mission_id, db_path=database) == "pending"
    assert _row(database, mission_id)["last_failure_kind"] == WEBSITE_UNAVAILABLE
