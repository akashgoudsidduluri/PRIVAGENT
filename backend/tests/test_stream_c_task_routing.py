"""Stream C — Correct Task Routing + Background Execution (FIXTURE).

Every claim here is labelled. All tests run against a local
127.0.0.1 fixture server and headless Chromium from the Playwright
cache — nothing here touches a live store, a live inbox, or the
user's Chrome. LIVE verification that still needs laptop Chrome is
listed in docs/stream-c-task-routing-design.md §9.

What is proven here:

* the routing table (app.task_types): monitoring objectives are
  OBSERVATION, research is RESEARCH with no artifact unless one was
  explicitly requested, artifact tasks need an explicit request;
* a scheduled monitoring job (price with the cadence in its wording,
  website-change, stock, release) runs the direct isolated
  observation path — no run_task, no artifact, no PPTX;
* a scheduled research job still runs run_task (control);
* a monitoring tick never calls run_task even when the extension is
  connected (the active-tab test, at fixture level);
* a tick / job with no browser available reports browser_disconnected
  honestly instead of fabricating an observation.
"""
from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import db

# ---------------------------------------------------------------------------
# Fixture server: static product, JS product behind a 503 to the
# monitor UA, a change page, a release page, a no-price page.
# ---------------------------------------------------------------------------

_JS_PRODUCT_HTML = """<html><head><title>Acme Phone X</title></head>
<body><h1>Acme Phone X</h1><div id="price"></div>
<script>
setTimeout(function(){
  var s = document.createElement('script');
  s.type = 'application/ld+json';
  s.textContent = '{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X", "offers": {"@type": "Offer", "price": "1299", "priceCurrency": "INR"}}';
  document.head.appendChild(s);
  var d = document.getElementById('price');
  d.textContent = '\\u20b91,299';
  d.className = 'selling-price';
}, 300);
</script></body></html>"""

_STATIC_PRODUCT_HTML = """<html><head><title>Acme Phone X</title>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X",
 "offers": {"@type": "Offer", "price": "4999", "priceCurrency": "INR"}}
</script></head>
<body><h1>Acme Phone X</h1><p>Flagship phone. In stock and ready to ship.</p></body></html>"""

_CHANGE_HTML = """<html><head><title>Acme Status</title></head>
<body><h1>Acme Status</h1><p>All systems operational. Version 2.1.0 is live.</p></body></html>"""

_RELEASE_HTML = """<html><head><title>Acme Releases</title></head>
<body><h1>Acme Releases</h1><p>Latest release: v2.1.0 — download now.</p></body></html>"""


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
        if self.path.startswith("/static-503"):
            if ua.startswith("PrivAgent-monitor"):
                self._send("<html><body>blocked</body></html>", status=503)
            else:
                self._send(_JS_PRODUCT_HTML)
        elif self.path.startswith("/static-product"):
            self._send(_STATIC_PRODUCT_HTML)
        elif self.path.startswith("/change"):
            self._send(_CHANGE_HTML)
        elif self.path.startswith("/releases"):
            self._send(_RELEASE_HTML)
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
    path = str(tmp_path / "stream-c.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    return path


def _chromium_available() -> bool:
    from app.browser_read import find_chromium

    return find_chromium() is not None


# ---------------------------------------------------------------------------
# 1. Routing table: one decision, from the structured objective.
# ---------------------------------------------------------------------------

def test_routing_table_monitoring_is_observation_not_research(fixture_server):
    from app.objective import build_objective
    from app.task_types import TaskType, classify_task_type

    cases = [
        (f"check the price of Acme Phone X on {fixture_server}/static-product",
         "price_check", TaskType.OBSERVATION),
        (f"watch Acme Phone X on {fixture_server}/static-product below 5000, "
         # NOTE: the objective builder classifies this as
         # monitor_website (its product extractor does not pick up
         # "Acme Phone X" as a product noun here) — either way the
         # routing decision is OBSERVATION, which is the point.
         "check every 10 minutes", "monitor_website", TaskType.OBSERVATION),
        (f"check {fixture_server}/change for changes every hour",
         None, TaskType.OBSERVATION),
        (f"check {fixture_server}/releases for new releases every day",
         None, TaskType.OBSERVATION),
    ]
    for text, expected_intent, expected_type in cases:
        obj = build_objective(text)
        if expected_intent is not None:
            assert obj.primary_intent == expected_intent, text
        decision = classify_task_type(obj, text=text, execution_context="scheduled")
        assert decision.task_type == expected_type, text
        assert decision.strategy == "direct_observation", text
        assert decision.artifact_allowed is False, text
        assert decision.browser_isolated is True, text


def test_routing_table_interactive_monitor_creation_is_watch_management(fixture_server):
    from app.objective import build_objective
    from app.task_types import TaskType, classify_task_type

    obj = build_objective(
        f"watch Acme Phone X on {fixture_server}/static-product below 5000, "
        "check every 10 minutes")
    assert obj.primary_intent == "monitor_website"
    decision = classify_task_type(obj, execution_context="interactive")
    assert decision.task_type == TaskType.WATCH_MANAGEMENT
    assert decision.strategy == "watch_management"
    assert decision.artifact_allowed is False


def test_routing_table_research_artifact_browser_conversational_email():
    from app.objective import build_objective
    from app.task_types import TaskType, classify_task_type

    cases = [
        ("research transformer attention mechanisms",
         TaskType.RESEARCH, "http_research", False),
        ("research transformer attention and generate a PDF report",
         TaskType.RESEARCH, "http_research", True),
        ("open example.com and tell me the title",
         TaskType.BROWSER_ACTION, "browser_loop", False),
        ("what is the capital of France?",
         TaskType.CONVERSATIONAL, "conversational", False),
        # NOTE: "watch my inbox …" classifies as monitor_website in
        # the objective cascade (a quirk: "watch" + inbox is not
        # recognised as email); "monitor my inbox …" is the wording
        # that yields monitor_inbox.
        ("monitor my inbox for interview invitations",
         TaskType.EMAIL_SCAN, "email_scan", False),
    ]
    for text, expected_type, expected_strategy, artifact in cases:
        obj = build_objective(text)
        decision = classify_task_type(obj, text=text, execution_context="interactive")
        assert decision.task_type == expected_type, (text, decision)
        assert decision.strategy == expected_strategy, text
        assert decision.artifact_allowed is artifact, (text, decision)


def test_routing_artifact_request_objective_is_artifact():
    """The ARTIFACT type is routed from the structured objective.
    NOTE (residual finding): build_objective's cascade §9 (research /
    deliverable) swallows §10 (export) for wordings like "export the
    previous analysis as a PDF" — they classify as research, and the
    export turn is actually routed by intent_router's
    EXPORT_EXISTING_PACKAGE operation, not by the objective. The
    table maps artifact_request correctly when it occurs; the
    cascade precedence is flagged for the 25-finding work, not
    changed here (it would re-route existing research turns)."""
    from app.task_types import TaskType, classify_task_type

    decision = classify_task_type(
        {"primary_intent": "artifact_request",
         "deliverables": ["artifact:pdf"]},
        text="export the previous analysis as a PDF",
        execution_context="interactive")
    assert decision.task_type == TaskType.ARTIFACT
    assert decision.strategy == "artifact_render"
    assert decision.artifact_allowed is True
    assert decision.artifact_formats == ("pdf",)


def test_routing_without_objective_refuses_to_guess():
    from app.task_types import TaskType, classify_task_type

    decision = classify_task_type(None, text="check the price of something")
    assert decision.task_type == TaskType.CONVERSATIONAL
    assert "refusing to guess" in decision.reason


# ---------------------------------------------------------------------------
# 2. Artifact explicitness.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("research transformer attention", []),
    ("research transformer attention and generate a PDF", ["pdf"]),
    ("research transformers, give the comparison in an Excel sheet", ["xlsx"]),
    ("give me a presentation on black holes", ["pptx"]),
    ("report writing techniques", []),
    ("check the price of Acme Phone X", []),
    ("research X and make a report on it", ["docx"]),
])
def test_artifact_explicitness(text, expected):
    from app.task_types import explicit_artifact_formats

    assert explicit_artifact_formats(text) == expected


def test_monitoring_objective_never_produces_artifact_even_mentioning_report(fixture_server):
    from app.objective import build_objective
    from app.task_types import classify_task_type

    # "report" as a noun inside a monitoring ask ("report any change")
    # is not an artifact request.
    obj = build_objective(
        f"watch {fixture_server}/change and report any change every hour")
    decision = classify_task_type(obj, text=obj.raw, execution_context="scheduled")
    assert decision.task_type.value == "observation"
    assert decision.artifact_allowed is False


# ---------------------------------------------------------------------------
# 3. Research completion without an explicit artifact: results, no file.
# ---------------------------------------------------------------------------

def _package_with_summary():
    from app.research.models import (
        ResearchKnowledgePackage, ResearchTopic, SourceReference)

    pkg = ResearchKnowledgePackage(
        package_id="pkg_stream_c",
        topic=ResearchTopic(title="Transformer attention",
                            objective="research transformer attention"),
    )
    pkg.add_source(SourceReference(
        source_id="src_1", url="https://example.com/attention",
        domain="example.com", title="Attention is all you need"))
    pkg.topic.findings_summary = "Attention lets tokens weigh each other."
    return pkg


def test_bare_research_summary_has_no_artifact_and_no_failure():
    from app.loop_research import _finalize_research_summary

    pkg = _package_with_summary()
    working_memory = {
        "is_research": True,
        "research_knowledge_package": pkg.to_dict(),
        "instruction": "research transformer attention",
    }
    summary = _finalize_research_summary(
        "stream_c_bare", "default", working_memory, "Research done.")
    assert "Deliverable Ready" not in summary
    assert "Deliverable failed" not in summary
    assert "Research done." in summary
    assert working_memory.get("artifact_not_requested") is True
    assert not working_memory.get("research_artifact_errors")


def test_explicit_format_research_still_renders():
    from pathlib import Path

    from app.loop_research import _finalize_research_summary

    pkg = _package_with_summary()
    working_memory = {
        "is_research": True,
        "research_knowledge_package": pkg.to_dict(),
        "instruction": "research transformer attention and generate a PDF",
        "requested_format": "pdf",
    }
    try:
        summary = _finalize_research_summary(
            "stream_c_pdf", "default", working_memory, "Research done.")
        assert "Deliverable Ready" in summary
        assert ".pdf" in summary
    finally:
        import shutil

        shutil.rmtree(
            Path(__file__).resolve().parents[1] / "data" / "artifacts" / "stream_c_pdf",
            ignore_errors=True)


def test_pipeline_no_longer_defaults_a_format():
    from app.research.pipeline import (
        detect_all_requested_formats, parse_research_objective)

    assert detect_all_requested_formats("research transformer attention") == []
    assert parse_research_objective(
        "research transformer attention", None)["formats"] == []
    assert detect_all_requested_formats(
        "research X and generate a PDF") == ["pdf"]


# ---------------------------------------------------------------------------
# 4. Scheduled jobs: observation payloads run direct, research does not.
# ---------------------------------------------------------------------------

def test_execute_job_price_with_cadence_in_wording_is_direct_no_artifact(
        database, fixture_server):
    """The live bug form: the cadence is IN the wording, so the old
    price-only carve-out (primary_intent == price_check on the raw
    text) missed it and run_task turned it into a research mission.
    The persisted task_type (derived from the schedule-stripped
    payload) must route it direct."""
    if not _chromium_available():
        pytest.skip("chromium required")
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job, get_job

    job = create_job(
        f"check the price of Acme Phone X on {fixture_server}/static-503 every 30 minutes",
        "every 30m", conversation_id="chat-stream-c-price",
        db_path=database)
    assert job.get("task_type") == "observation"
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state == "completed"
    assert "1299" in (record.message or "") or "₹1,299" in (record.message or "")
    assert ".pptx" not in (record.message or "")
    refreshed = get_job(job["id"], db_path=database)
    assert refreshed["last_artifacts"] == []
    assert refreshed.get("task_type") == "observation"


def test_execute_job_website_change_is_direct_observation(
        database, fixture_server):
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job, get_job

    job = create_job(
        f"check {fixture_server}/change for changes every hour",
        "every 1h", conversation_id="chat-stream-c-change",
        db_path=database)
    assert job.get("task_type") == "observation"
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state == "completed"
    assert ".pptx" not in (record.message or "")
    assert "Acme Status" in (record.message or "") or "change" in (record.message or "").lower()
    assert get_job(job["id"], db_path=database)["last_artifacts"] == []
    obs = getattr(record, "last_observation", None) or {}
    assert obs.get("task_type") == "observation"
    assert obs.get("status") in ("observed", "changed", "unchanged", "verified")


def test_execute_job_release_check_is_direct_observation(
        database, fixture_server):
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job, get_job

    job = create_job(
        f"check {fixture_server}/releases for new releases every day",
        "every 1h", conversation_id="chat-stream-c-release",
        db_path=database)
    assert job.get("task_type") == "observation"
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state == "completed"
    assert ".pptx" not in (record.message or "")
    assert get_job(job["id"], db_path=database)["last_artifacts"] == []


def test_execute_job_stock_check_is_direct_observation(
        database, fixture_server):
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job, get_job

    job = create_job(
        f"check if Acme Phone X is in stock on {fixture_server}/static-product every hour",
        "every 1h", conversation_id="chat-stream-c-stock",
        db_path=database)
    assert job.get("task_type") == "observation"
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state == "completed"
    assert ".pptx" not in (record.message or "")
    assert get_job(job["id"], db_path=database)["last_artifacts"] == []


def test_execute_job_research_still_uses_run_task(database):
    """Control: a research payload is NOT an observation job — it
    keeps the run_task path (and, with the mock provider in tests,
    fails honestly instead of producing a file)."""
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job, get_job

    job = create_job("research transformer attention every day",
                     "every 6h", conversation_id="chat-stream-c-research",
                     db_path=database)
    assert job.get("task_type") == "research"
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state in ("failed", "blocked", "completed")
    assert get_job(job["id"], db_path=database)["last_artifacts"] == []
    assert ".pptx" not in (record.message or "")


def test_update_job_rederives_task_type(database, fixture_server):
    from app.scheduler import create_job, get_job, update_job

    job = create_job(
        f"check the price of Acme Phone X on {fixture_server}/static-product",
        "every 30m", db_path=database)
    assert job.get("task_type") == "observation"
    updated = update_job(job["id"], instruction="research transformer attention",
                         db_path=database)
    assert updated is not None
    assert updated.get("task_type") == "research"


# ---------------------------------------------------------------------------
# 5. Background execution: a tick never yanks the active tab.
# ---------------------------------------------------------------------------

def test_execute_monitor_never_uses_extension_tab_even_when_connected(
        database, fixture_server, monkeypatch):
    """Fixture-level tab-isolation test: the extension IS connected
    (a fake socket sits in hub.extension_sockets, as if the user is
    browsing), and run_task is rigged to explode if called. A
    monitoring tick must still complete via the isolated HTTP path
    and never touch run_task — i.e. never navigate/focus the user's
    tab."""
    from app import agentLoop
    from app.continuous_monitoring_companion import upsert_monitor_mission
    from app.hub import hub as hub_singleton
    from app.monitoring_scheduler import execute_monitor

    class _FakeSocket:
        async def send_json(self, *a, **k):
            raise AssertionError("extension socket must not be used by a tick")

    upsert = upsert_monitor_mission(
        product_title="Acme Phone X", watch_title="Price Watch: Acme Phone X",
        target_url=f"{fixture_server}/static-product", trigger_type="interval",
        schedule_cron=None, interval_seconds=300, condition_type="below_price",
        condition_params={"threshold": 6000, "target": "Acme Phone X"},
        chat_id="chat-stream-c-tick", db_path=database)
    mission_id = upsert["mission_id"]
    hub_singleton.extension_sockets.append(_FakeSocket())
    before = {t.task_id for t in hub_singleton.tasks.values()}
    try:
        def _exploding_run_task(*a, **k):
            raise AssertionError("run_task must not be called by a monitoring tick")

        monkeypatch.setattr(agentLoop, "run_task", _exploding_run_task)
        asyncio.run(execute_monitor({
            "id": mission_id,
            "target_url": f"{fixture_server}/static-product",
            "condition_type": "below_price",
            "conversation_id": "chat-stream-c-tick",
        }))
    finally:
        hub_singleton.extension_sockets.clear()
    after = {t.task_id for t in hub_singleton.tasks.values()}
    assert after == before, "a monitoring tick created a browser task"
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)).fetchone()
        assert row is not None
        assert row["status"] == "active"


def test_background_browser_decision_policy():
    from app.task_types import TaskType, background_browser_decision

    # Observation ticks: always isolated, even with a user task active.
    d = background_browser_decision(
        task_type=TaskType.OBSERVATION, active_user_task=True,
        extension_connected=True, chromium_available=True)
    assert d.allowed and d.mode == "isolated"
    # Background browser legs: deferred while the user is active,
    # new tab when free, refused with the Chrome requirement when
    # the extension is disconnected.
    d = background_browser_decision(
        task_type=TaskType.BROWSER_ACTION, active_user_task=True,
        extension_connected=True, chromium_available=True)
    assert not d.allowed and d.mode == "defer"
    d = background_browser_decision(
        task_type=TaskType.BROWSER_ACTION, active_user_task=False,
        extension_connected=True, chromium_available=True)
    assert d.allowed and d.mode == "extension_new_tab"
    d = background_browser_decision(
        task_type=TaskType.BROWSER_ACTION, active_user_task=False,
        extension_connected=False, chromium_available=False)
    assert not d.allowed and d.mode == "refuse"
    assert "Chrome" in d.reason


# ---------------------------------------------------------------------------
# 6. Honest unavailability: no browser, no fabricated observation.
# ---------------------------------------------------------------------------

def test_observation_job_with_no_browser_reports_browser_disconnected(
        database, fixture_server, monkeypatch):
    """No Chromium (monkeypatched away) and no extension: the HTTP
    read fails (503 to the monitor UA) and there is no browser to
    fall through to. The run must fail with the Chrome requirement
    named, and the stored observation must say browser_disconnected
    — no price invented."""
    from app import browser_read
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job

    monkeypatch.setattr(browser_read, "find_chromium", lambda: None)
    job = create_job(
        f"check the price of Acme Phone X on {fixture_server}/static-503",
        "every 30m", conversation_id="chat-stream-c-nobrowser",
        db_path=database)
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state == "failed"
    assert "Chrome" in (record.message or "")
    assert "1299" not in (record.message or "")
    obs = getattr(record, "last_observation", None) or {}
    assert obs.get("status") == "browser_disconnected"
    assert obs.get("price") is None


def test_monitor_tick_with_no_browser_records_honest_failure(
        database, fixture_server, monkeypatch):
    from app import browser_read
    from app.continuous_monitoring_companion import upsert_monitor_mission
    from app.monitoring_scheduler import execute_monitor

    monkeypatch.setattr(browser_read, "find_chromium", lambda: None)
    upsert = upsert_monitor_mission(
        product_title="Acme Phone X", watch_title="Price Watch: Acme Phone X",
        target_url=f"{fixture_server}/static-503", trigger_type="interval",
        schedule_cron=None, interval_seconds=300, condition_type="below_price",
        condition_params={"threshold": 6000, "target": "Acme Phone X"},
        chat_id="chat-stream-c-tick-fail", db_path=database)
    mission_id = upsert["mission_id"]
    asyncio.run(execute_monitor({
        "id": mission_id,
        "target_url": f"{fixture_server}/static-503",
        "condition_type": "below_price",
        "conversation_id": "chat-stream-c-tick-fail",
    }))
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)).fetchone()
        assert row is not None
        # The tick failed honestly (no fabricated baseline)...
        assert row["consecutive_failures"] >= 1
        assert "Chrome" in (row["last_failure_reason"] or "")
        # ...and no alert event was invented for a read that never happened.
        events = conn.execute(
            "SELECT * FROM monitoring_events WHERE mission_id=?", (mission_id,)).fetchall()
        assert events == []
