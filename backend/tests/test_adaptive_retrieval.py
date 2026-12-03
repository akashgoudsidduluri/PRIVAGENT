"""Adaptive retrieval (Stream B §2) — selection, escalation, no-bypass.

Labels: SELECTION and BLOCKED tests are pure unit tests (no
network). LADDER tests run against a local FIXTURE server on
127.0.0.1 in headless Chromium from the Playwright cache. No test
here claims a live store run; the live Flipkart re-verification
is a separate manual step (see the Stream B report).
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adaptive_retrieval import (
    BlockedKind,
    RetrievalMethod,
    detect_blocked,
    retrieve_observation,
    select_methods,
)

# ---------------------------------------------------------------------------
# Fixture server: reproduces the live failure modes on localhost.
# ---------------------------------------------------------------------------

_JS_PRODUCT_HTML = """<html><head><title>Acme Phone X</title></head>
<body><h1>Acme Phone X</h1><div id="price"></div>
<script>
setTimeout(function(){
  var s = document.createElement('script');
  s.type = 'application/ld+json';
  s.textContent = '{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X", "offers": {"@type": "Offer", "price": "1299", "priceCurrency": "INR"}}';
  document.head.appendChild(s);
  document.getElementById('price').textContent = '\\u20b91,299';
}, 300);
</script></body></html>"""

_STATIC_PRODUCT_HTML = """<html><head><title>Acme Phone X</title>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X",
 "offers": {"@type": "Offer", "price": "4999", "priceCurrency": "INR"}}
</script></head>
<body><h1>Acme Phone X</h1><p>Flagship phone.</p></body></html>"""

_CAPTCHA_HTML = """<html><head><title>Verify</title></head>
<body><h1>Please verify you are human</h1>
<p>Complete the captcha challenge to continue.</p></body></html>"""

_NOPRICE_HTML = """<html><head><title>Field Notes</title></head>
<body><h1>Field Notes</h1><p>Nothing for sale here, no amounts at all.</p></body></html>"""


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
        if self.path.startswith("/js-503"):
            if ua.startswith("PrivAgent-monitor"):
                self._send("<html><body>blocked</body></html>", status=503)
            else:
                self._send(_JS_PRODUCT_HTML)
        elif self.path.startswith("/static-product"):
            self._send(_STATIC_PRODUCT_HTML)
        elif self.path.startswith("/captcha"):
            self._send(_CAPTCHA_HTML)
        elif self.path.startswith("/auth"):
            self._send("<html><body>Unauthorized</body></html>", status=401)
        elif self.path.startswith("/noprice"):
            self._send(_NOPRICE_HTML)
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


def _chromium_available() -> bool:
    from app.browser_read import find_chromium

    return find_chromium() is not None


# ---------------------------------------------------------------------------
# Selection (pure unit tests — no network, no browser)
# ---------------------------------------------------------------------------

def test_selection_http_first_for_plain_public_page():
    methods = select_methods(chromium_available=True)
    assert methods[0] == RetrievalMethod.HTTP
    assert RetrievalMethod.BROWSER in methods
    assert methods.index(RetrievalMethod.HTTP) < methods.index(RetrievalMethod.BROWSER)


def test_selection_api_preferred_when_registered():
    from app.adaptive_retrieval import register_official_api

    register_official_api("api.example.test", lambda url: {"text": "x"})
    methods = select_methods(host="api.example.test", chromium_available=True)
    assert methods.index(RetrievalMethod.OFFICIAL_API) < methods.index(RetrievalMethod.HTTP)


def test_selection_connector_preferred_when_instruction_routes():
    methods = select_methods(instruction="check my inbox", chromium_available=True)
    assert methods[0] == RetrievalMethod.CONNECTOR


def test_selection_no_browser_leg_without_chromium():
    methods = select_methods(chromium_available=False)
    assert RetrievalMethod.BROWSER not in methods
    assert RetrievalMethod.ACCESSIBILITY not in methods


def test_selection_ocr_last_and_only_with_screenshot_and_binary(monkeypatch):
    from app import adaptive_retrieval

    assert RetrievalMethod.OCR_PERCEPTION not in select_methods(
        chromium_available=True, ocr_enabled=True, ocr_available=True,
        screenshot_available=False)
    methods = select_methods(
        chromium_available=True, ocr_enabled=True, ocr_available=True,
        screenshot_available=True)
    assert methods[-1] == RetrievalMethod.OCR_PERCEPTION


def test_selection_interactive_task_uses_extension_only():
    methods = select_methods(interactive=True, chromium_available=True)
    assert methods == [RetrievalMethod.EXTENSION]


def test_selection_authenticated_task_never_selects_headless():
    methods = select_methods(authenticated=True, chromium_available=True)
    assert methods == [RetrievalMethod.EXTENSION]
    assert RetrievalMethod.BROWSER not in methods
    assert RetrievalMethod.HTTP not in methods


# ---------------------------------------------------------------------------
# Blocked detection (pure unit tests)
# ---------------------------------------------------------------------------

def test_detect_blocked_captcha_text():
    assert detect_blocked(body="Please verify you are human to continue") == BlockedKind.HUMAN_VERIFICATION
    assert detect_blocked(body="complete the CAPTCHA challenge") == BlockedKind.HUMAN_VERIFICATION


def test_detect_blocked_auth_status_and_text():
    assert detect_blocked(status=401) == BlockedKind.AUTH_REQUIRED
    assert detect_blocked(body="Sign in to continue") == BlockedKind.AUTH_REQUIRED


def test_detect_blocked_rate_limit_and_antibot():
    assert detect_blocked(status=429) == BlockedKind.RATE_LIMITED
    assert detect_blocked(body="unusual traffic from your network") == BlockedKind.ANTI_BOT


def test_detect_blocked_503_is_not_blocked():
    # A 503 is a refused fetch, not a challenge: the ladder may
    # escalate to the browser leg (the live Flipkart behaviour).
    assert detect_blocked(status=503) is None
    assert detect_blocked(error="Monitor HTTP check failed: HTTP 503") is None


def test_detect_blocked_plain_failure_is_not_blocked():
    assert detect_blocked(error="connection refused") is None
    assert detect_blocked(body="Field Notes, nothing for sale") is None


# ---------------------------------------------------------------------------
# Ladder (FIXTURE server; browser tests skipped without Chromium)
# ---------------------------------------------------------------------------

def test_ladder_http_wins_on_static_page(fixture_server):
    result = retrieve_observation(f"{fixture_server}/static-product")
    assert result.status == "ok"
    assert result.method == RetrievalMethod.HTTP
    assert result.observation["price_info"]["price"] == 4999
    assert [a.method for a in result.attempts] == [RetrievalMethod.HTTP]


@pytest.mark.skipif(not _chromium_available(), reason="no Chromium in this environment")
def test_ladder_escalates_to_browser_on_503(fixture_server):
    result = retrieve_observation(f"{fixture_server}/js-503")
    assert result.status == "ok"
    assert result.method == RetrievalMethod.BROWSER
    assert result.observation["price_info"]["price"] == 1299
    assert [a.method for a in result.attempts][:2] == [
        RetrievalMethod.HTTP, RetrievalMethod.BROWSER]


def test_ladder_captcha_page_is_blocked_never_escalated(fixture_server):
    result = retrieve_observation(f"{fixture_server}/captcha")
    assert result.status == "blocked"
    assert result.blocked_kind == BlockedKind.HUMAN_VERIFICATION
    assert result.observation is None
    # The ladder stopped at the HTTP leg: no browser render was
    # attempted to evade the challenge.
    assert [a.method for a in result.attempts] == [RetrievalMethod.HTTP]


def test_ladder_auth_page_is_blocked_never_escalated(fixture_server):
    result = retrieve_observation(f"{fixture_server}/auth")
    assert result.status == "blocked"
    assert result.blocked_kind == BlockedKind.AUTH_REQUIRED
    assert result.observation is None
    assert [a.method for a in result.attempts] == [RetrievalMethod.HTTP]


@pytest.mark.skipif(not _chromium_available(), reason="no Chromium in this environment")
def test_ladder_no_price_page_is_honest_no_data(fixture_server):
    result = retrieve_observation(f"{fixture_server}/noprice")
    assert result.status == "no_data"
    assert result.observation is not None
    assert result.observation.get("price_info", {}).get("price") is None


def test_ladder_connector_instruction_routes_without_fetch(fixture_server):
    result = retrieve_observation(
        f"{fixture_server}/static-product", instruction="check my inbox")
    assert result.status == "routed"
    assert result.method == RetrievalMethod.CONNECTOR


def test_ladder_private_url_refused_before_any_leg():
    result = retrieve_observation("http://localhost:8000/admin")
    assert result.status == "unavailable"
    assert "refused" in (result.reason or "").lower()
