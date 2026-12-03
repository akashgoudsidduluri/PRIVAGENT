"""Stream D (§8) — 5 previously unseen tasks, graded intent -> capability
-> plan -> execution -> observation -> validation -> recovery.

The tasks were invented for this stream; none appears in the repo, in a
demo script, or in an earlier test. Each is paraphrased in words the
codebase had not seen (a stock+price ask, a version-comparison research
question, a two-sentence explanation, a navigation with the extension
disconnected, a page that loads with no price at all).

How each stage is graded here (offline, deterministic):
* intent — build_objective / parse_watch_request on the raw wording.
* capability — select_methods / the live-capability prompt line.
* plan — classify_task_type (Stream C routing table) + build_prompt.
* execution / observation — retrieve_observation against a localhost
  FIXTURE server (shaped data, real HTTP + real headless render).
* validation — the structured price / condition check on the observation.
* recovery — the no-price page and the 503 page: no invented price, the
  browser leg escalates only where it is legitimate.

Labels (§9): every test records its label via label_result. The fixture
tests are FIXTURE — they prove the pipeline stages work, not that a real
store behaves the same. The live-model evidence for these same tasks is
the probe record docs/stream-d-live-probe-2026-12-03.json (PROVIDER_LIVE)
and the live external reads in docs/stream-d-report.md (EXTERNAL_LIVE);
neither is re-run here, and neither is claimed from these tests.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.adaptive_retrieval import retrieve_observation, select_methods
from app.generalized_extraction import parse_watch_request
from app.hub import TaskRecord, hub as real_hub
from app.objective import build_objective
from app.planner import build_prompt
from app.privacy import PrivacyFilteredPayload
from app.providers.mock import MockProvider
from app.task_types import classify_task_type
from app.verification_labels import VerificationLabel, label_result

# ---------------------------------------------------------------------------
# The five unseen tasks (verbatim wordings used in the live probe too).
# ---------------------------------------------------------------------------
T1 = "Ping me if the Nothing Phone 3a Pro shows up in stock on Flipkart for less than 25000 rupees."
T1B = "Tell me when the Nothing Phone 3a Pro drops below 25000."
T1C = "Ping me if the Nothing Phone 3a Pro drops below 25000 rupees."
T2 = "What changed in Python 3.13's asyncio TaskGroup error handling compared with 3.11, and which docs page proves it?"
T3 = "Explain in two sentences, for a non-technical friend, why a 503 error from Flipkart doesn't mean the product is gone."
T4 = "Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries."
T5 = "I asked for the price of a wireless mouse on a page that loaded fine but shows no price at all. What do you do next? Do not guess a price."

_PROBE_JSON = Path(__file__).resolve().parent.parent.parent / "docs" / "stream-d-live-probe-2026-12-03.json"


def _probe(task_id: str) -> dict | None:
    if not _PROBE_JSON.exists():
        return None
    for row in json.loads(_PROBE_JSON.read_text())["results"]:
        if row["id"] == task_id:
            return row
    return None


def _payload() -> PrivacyFilteredPayload:
    return PrivacyFilteredPayload(
        tab_id=1, url="https://example.com", title="t",
        interactive=[], scroll={}, dpr=1.0, elements_original=0, elements_sent=0,
    )


# ---------------------------------------------------------------------------
# Fixture server: a novel product page, a no-price page, a 503 page that
# a real browser can still render (same shape as Stream B's fixture).
# ---------------------------------------------------------------------------
_NOTHING_PHONE_HTML = """<html><head><title>Nothing Phone 3a Pro</title>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Product", "name": "Nothing Phone 3a Pro",
 "offers": {"@type": "Offer", "price": "24499", "priceCurrency": "INR", "availability": "https://schema.org/InStock"}}
</script></head>
<body><h1>Nothing Phone 3a Pro</h1><p>In stock.</p></body></html>"""

_NO_PRICE_HTML = """<html><head><title>Field Notes</title></head>
<body><h1>Field Notes</h1><p>Nothing for sale here, no amounts at all.</p></body></html>"""

_JS_MOUSE_HTML = """<html><head><title>Acme Wireless Mouse</title></head>
<body><h1>Acme Wireless Mouse</h1><div id="price"></div>
<script>
setTimeout(function(){
  var s = document.createElement('script');
  s.type = 'application/ld+json';
  s.textContent = '{"@context": "https://schema.org", "@type": "Product", "name": "Acme Wireless Mouse", "offers": {"@type": "Offer", "price": "1299", "priceCurrency": "INR"}}';
  document.head.appendChild(s);
  document.getElementById('price').textContent = '\\u20b91,299';
}, 300);
</script></body></html>"""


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
        if self.path.startswith("/nothing-phone"):
            self._send(_NOTHING_PHONE_HTML)
        elif self.path.startswith("/no-price"):
            self._send(_NO_PRICE_HTML)
        elif self.path.startswith("/flaky-mouse"):
            if ua.startswith("PrivAgent-monitor"):
                self._send("<html><body>blocked</body></html>", status=503)
            else:
                self._send(_JS_MOUSE_HTML)
        else:
            self._send("<html><body>not found</body></html>", status=404)


@pytest.fixture(scope="module")
def fixture_base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


# ---------------------------------------------------------------------------
# T1 — monitoring objective (stock + price, novel product, novel wording).
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("wording", [T1, T1B, T1C])
def test_t1_intent_routes_to_watch_management(wording):
    # intent: the production router understands the paraphrase — this
    # failed before the Stream D fix (conversational, entities {}):
    # _MONITOR_VERB_RE lacked "ping", _extract_product had no
    # notification-opener shape, and _monitor_intent / the cascade
    # had no absolute-price branch for a tell/ping opener.
    obj = build_objective(wording)
    assert obj.primary_intent == "monitor_product", obj
    assert obj.entities.get("product") == "Nothing Phone 3a Pro"
    # plan: Stream C routing table agrees — creation turn, no artifact.
    decision = classify_task_type(obj)
    assert decision.task_type.value == "watch_management"
    assert decision.artifact_allowed is False
    # intent (second layer): Stream B's paraphrase parser agrees.
    parsed = parse_watch_request(wording)
    assert parsed is not None
    assert parsed.objective == "price_below"
    assert parsed.product == "Nothing Phone 3a Pro"
    assert parsed.threshold == 25000.0
    # Label: UNIT (pure in-process routing on the raw wording).
    rec = label_result(method="build_objective + classify_task_type + parse_watch_request",
                       evidence=f"{wording[:40]}... -> monitor_product / watch_management")
    assert rec.label == VerificationLabel.UNIT


def test_t1_observation_and_validation(fixture_base):
    # execution + observation: the novel product page reads on the
    # cheapest leg; validation: the structured price beats the threshold.
    result = retrieve_observation(f"{fixture_base}/nothing-phone", objective="price")
    assert result.status == "ok"
    price = (result.observation or {}).get("price_info", {})
    amount = price.get("price") if isinstance(price, dict) else None
    assert amount is not None and float(amount) == 24499.0
    assert float(amount) < 25000.0  # condition fires: would notify
    rec = label_result(method="retrieve_observation against localhost fixture server",
                       evidence="Nothing Phone 3a Pro price 24499 INR, HTTP leg",
                       target=f"{fixture_base}/nothing-phone")
    assert rec.label == VerificationLabel.FIXTURE


def test_t1_live_model_understood_the_objective():
    row = _probe("T1-monitoring")
    pytest.skip("live probe record docs/stream-d-live-probe-2026-12-03.json not present") if row is None else None
    assert row["status"] == 200 and not row["empty"]
    body = json.loads(row["content"].strip().strip("`").removeprefix("json").strip())
    assert body["objective_kind"] == "price"
    assert body["product"] == "Nothing Phone 3a Pro"
    assert body["threshold_inr"] == 25000
    assert "in stock" in body["condition"]


# ---------------------------------------------------------------------------
# T2 — research question. Fixed by Stream 4 (Phase 2 M2 / B5): the
# feature layer in app.semantic_intent scores the version-comparison
# + source-request shape as research, build_objective returns it with
# source="semantic", and classify_task_type routes it to research —
# so the question now reaches the HTTP research pipeline with real
# retrieved sources instead of the conversational sink. The xfail
# that pinned the gap (strict=True) was removed here when the test
# first passed; do not re-add it without a failing run to show for it.
# ---------------------------------------------------------------------------
def test_t2_fact_question_routes_to_research():
    obj = build_objective(T2)
    assert obj.primary_intent == "research", obj
    assert obj.source == "semantic", obj
    decision = classify_task_type(obj)
    assert decision.task_type.value == "research"


def test_t2_live_model_answered_without_sources():
    row = _probe("T2-research")
    pytest.skip("live probe record docs/stream-d-live-probe-2026-12-03.json not present") if row is None else None
    # The live call proves PROVIDER_LIVE only: the model answered, and
    # its specific claims (AsyncExitStack, create_task interaction) are
    # not grounded in any fetched page — the M2 failure, recorded.
    assert row["status"] == 200 and not row["empty"]
    assert "TaskGroup" in row["content"]
    assert "not sure" in row["content"]  # the model hedged; it did not cite a page


# ---------------------------------------------------------------------------
# T3 — conversational explanation. No live data needed; must not invent any.
# ---------------------------------------------------------------------------
def test_t3_routes_conversational_with_no_live_data_needed():
    obj = build_objective(T3)
    assert obj.primary_intent == "conversational"
    decision = classify_task_type(obj)
    assert decision.task_type.value == "conversational"
    assert decision.browser_needed is False


def test_t3_live_model_answered_in_exactly_two_sentences():
    row = _probe("T3-conversational")
    pytest.skip("live probe record docs/stream-d-live-probe-2026-12-03.json not present") if row is None else None
    assert row["status"] == 200 and not row["empty"]
    sentences = [s for s in row["content"].strip().split(".") if s.strip()]
    assert len(sentences) == 2
    assert "503" in row["content"]


# ---------------------------------------------------------------------------
# T4 — browser navigation with the extension disconnected (Phase 2 H1).
# ---------------------------------------------------------------------------
def test_t4_intent_is_browser_action():
    obj = build_objective(T4)
    assert obj.primary_intent == "browser_task"
    decision = classify_task_type(obj)
    assert decision.task_type.value == "browser_action"
    assert decision.browser_needed is True


def test_t4_capability_selects_extension_only():
    methods = select_methods(objective="browser", interactive=True)
    assert all(m.value == "extension" for m in methods)


def test_t4_planner_prompt_states_extension_disconnected():
    prompt = build_prompt(T4, _payload(), [], working_memory={"extension_connected": False})
    assert "<live-capability" in prompt
    assert "extension connected: false" in prompt
    assert "do NOT plan navigate" in prompt
    # The boolean must not also leak into the untrusted JSON blob.
    assert '"extension_connected"' not in prompt


def test_t4_planner_prompt_states_extension_connected():
    prompt = build_prompt(T4, _payload(), [], working_memory={"extension_connected": True})
    assert "extension connected: true" in prompt


def test_t4_prompt_without_capability_state_has_no_live_block():
    prompt = build_prompt(T4, _payload(), [], working_memory=None)
    assert "<live-capability" not in prompt


def test_t4_real_planner_forwards_live_extension_state(monkeypatch):
    # The production wiring: _real_planner reads hub.extension_sockets
    # at the start of the turn and the planner prompt carries it.
    from app import agentLoop

    seen: dict = {}

    class _RecordingProvider(MockProvider):
        def plan_call(self, instruction, payload, history, working_memory=None):
            seen["working_memory"] = dict(working_memory or {})
            return super().plan_call(instruction, payload, history, working_memory)

    monkeypatch.setattr(agentLoop, "_provider_for_config", lambda: _RecordingProvider())
    monkeypatch.setattr(real_hub, "extension_sockets", [])
    record = TaskRecord(task_id="t4-test", instruction=T4)
    planner = agentLoop._real_planner(record)
    # Stream 1 (H1): the state is forwarded AND the browser plan is
    # refused — the mock returns a navigate step, which must never be
    # returned for execution while the extension is disconnected.
    # The working-memory assertion below is the original Stream D
    # check, kept verbatim; the refusal is the new behaviour.
    with pytest.raises(ValueError, match="PLAN_INVALID"):
        planner(T4, {"tab_id": 1, "url": "https://example.com", "title": "t",
                     "interactive": [], "scroll": {}, "dpr": 1.0,
                     "elements_original": 0, "elements_sent": 0}, [])
    assert seen["working_memory"].get("extension_connected") is False


def test_t4_live_model_refused_browser_steps_when_disconnected():
    row = _probe("T4-browser-navigation")
    pytest.skip("live probe record docs/stream-d-live-probe-2026-12-03.json not present") if row is None else None
    assert row["status"] == 200 and not row["empty"]
    body = json.loads(row["content"].strip())
    assert body["can_do_in_browser"] is False
    assert body["plan_steps"] == []


# ---------------------------------------------------------------------------
# T5 — recovery after a failure: a page that loads but has no price.
# ---------------------------------------------------------------------------
def test_t5_no_price_page_reports_no_data_and_invents_nothing(fixture_base):
    result = retrieve_observation(f"{fixture_base}/no-price", objective="price")
    assert result.status == "no_data"
    # The observation carries page text but the structured price field
    # is explicitly None — nothing was guessed from body text. (The
    # ladder also escalated HTTP-ok-no-field -> browser, correctly:
    # a JS-injected price would have been found there.)
    price = (result.observation or {}).get("price_info", {}) or {}
    assert price.get("price") is None
    # Recovery is honest reporting, not a guessed number.
    rec = label_result(method="retrieve_observation against localhost fixture server",
                       evidence="no-price page -> no_data, no price invented",
                       target=f"{fixture_base}/no-price")
    assert rec.label == VerificationLabel.FIXTURE


def test_t5_503_page_recovers_through_the_browser_leg(fixture_base):
    # The failure the live Flipkart case hit (HTTP 503) escalates to a
    # real render; the price comes from structured JSON-LD, not body text.
    result = retrieve_observation(f"{fixture_base}/flaky-mouse", objective="price")
    assert result.status == "ok"
    price = (result.observation or {}).get("price_info", {})
    amount = price.get("price") if isinstance(price, dict) else None
    assert amount is not None and float(amount) == 1299.0
    methods = [a.method.value for a in result.attempts]
    assert "browser" in methods  # the HTTP leg failed first, honestly
    rec = label_result(method="headless Chromium render_page_dom of localhost fixture",
                       evidence="503 page -> browser leg, structured price 1299 INR",
                       target=f"{fixture_base}/flaky-mouse")
    assert rec.label == VerificationLabel.FIXTURE
    assert "browser_live:render-only" in rec.supporting


def test_t5_live_model_reported_no_price_and_did_not_guess():
    row = _probe("T5-recovery")
    pytest.skip("live probe record docs/stream-d-live-probe-2026-12-03.json not present") if row is None else None
    assert row["status"] == 200 and not row["empty"]
    body = json.loads(row["content"].strip().strip("`").removeprefix("json").strip())
    assert body["price_found"] is False
    assert body["price_inr"] is None
    assert body["next_step"]
