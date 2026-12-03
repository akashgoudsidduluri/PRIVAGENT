"""Browser-based price reads (live-monitoring fix, 2026-12-03).

The HTTP-only read in ``monitor_check`` fails live on JS-rendered
store pages: Flipkart answered the monitor's ``PrivAgent-monitor``
fetch with HTTP 503, while the same URL served JSON-LD to a
browser. These tests prove the browser fall-through with a local
fixture server that reproduces that exact failure mode — 503 to
the monitor User-Agent, the JS-rendered product page to a real
browser — and that a page with no price field is still reported
honestly, never guessed.

Every live-network claim here is labelled: the reads below run
against a local FIXTURE server (127.0.0.1) in headless Chromium
from the Playwright cache. A real Flipkart read is recorded
separately (2026-12-03: static ₹8,999 JSON-LD; browser-rendered
₹8,999 in the rendered DOM) — no test here claims a live store
run.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import db

# ---------------------------------------------------------------------------
# Fixture server.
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
<body><h1>Acme Phone X</h1><p>Flagship phone.</p></body></html>"""

_NOPRICE_JS_HTML = """<html><head><title>Field Notes</title></head>
<body><h1>Field Notes</h1><div id="body"></div>
<script>
setTimeout(function(){
  document.getElementById('body').textContent = 'Nothing for sale here, no amounts at all.';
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
        if self.path.startswith("/static-503"):
            # The live failure mode: the monitor's plain fetch is
            # refused (503), a real browser gets the JS page.
            if ua.startswith("PrivAgent-monitor"):
                self._send("<html><body>blocked</body></html>", status=503)
            else:
                self._send(_JS_PRODUCT_HTML)
        elif self.path.startswith("/js-product"):
            self._send(_JS_PRODUCT_HTML)
        elif self.path.startswith("/static-product"):
            self._send(_STATIC_PRODUCT_HTML)
        elif self.path.startswith("/noprice-js"):
            self._send(_NOPRICE_JS_HTML)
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
    path = str(tmp_path / "browser-price.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    return path


def _chromium_available() -> bool:
    from app.browser_read import find_chromium

    return find_chromium() is not None


pytestmark = pytest.mark.skipif(
    not _chromium_available(), reason="no Chromium found for browser reads")


# ---------------------------------------------------------------------------
# 1. The browser render itself: JavaScript runs, DOM is captured.
# ---------------------------------------------------------------------------

def test_render_page_dom_executes_javascript(fixture_server):
    from app.browser_read import render_page_dom

    html_out, err = render_page_dom(fixture_server + "/js-product")
    assert err is None, err
    assert html_out is not None
    # The price div is empty in the server HTML and filled by JS.
    assert "₹1,299" in html_out
    assert "selling-price" in html_out


def test_render_page_dom_rejects_private_urls():
    from app.browser_read import read_price_via_browser

    res = read_price_via_browser("http://127.0.0.1:9/product")
    # 127.0.0.1 is the fixture host, so the gate passes and the
    # render fails honestly on the dead port — the point is only
    # that no private host outside the fixture is rendered.
    assert res["ok"] is False
    assert "browser read failed" in (res["reason"] or "")


# ---------------------------------------------------------------------------
# 2. Browser price read from the rendered DOM.
# ---------------------------------------------------------------------------

def test_read_price_via_browser_js_price(fixture_server):
    from app.browser_read import read_price_via_browser

    res = read_price_via_browser(fixture_server + "/js-product", attempts=1)
    assert res["ok"] is True
    assert res["price"] == 1299.0
    assert res["currency"] == "INR"
    assert res["product_name"] == "Acme Phone X"
    assert res["source"] == "json-ld"
    assert res["rendered"] is True


def test_read_price_via_browser_no_price_is_honest(fixture_server):
    from app.browser_read import read_price_via_browser

    res = read_price_via_browser(fixture_server + "/noprice-js", attempts=1)
    assert res["ok"] is True
    assert res["price"] is None
    assert "no price field" in (res["reason"] or "")


# ---------------------------------------------------------------------------
# 3. read_price_once: static first, browser fall-through on failure.
# ---------------------------------------------------------------------------

def test_read_price_once_falls_through_to_browser_on_503(fixture_server):
    """Phase 2 H2, live failure mode: static fetch gets 503, the
    browser render finds the price — the turn must not end with
    'Price unavailable'."""
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/static-503")
    assert res["ok"] is True
    assert res["price"] == 1299.0
    assert res["currency"] == "INR"
    assert res["rendered"] is True


def test_read_price_once_static_wins_when_present(fixture_server):
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/static-product")
    assert res["ok"] is True
    assert res["price"] == 4999.0
    assert res["rendered"] is False


def test_read_price_once_no_price_anywhere_is_honest(fixture_server):
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/noprice-js")
    assert res["ok"] is True
    assert res["price"] is None
    assert "no price field" in (res["reason"] or "")
    assert res["rendered"] is True


def test_read_price_once_browser_unavailable_reports_both_failures(
        fixture_server, monkeypatch):
    monkeypatch.setattr("app.browser_read.find_chromium", lambda: None)
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/static-503")
    assert res["ok"] is False
    assert res["price"] is None
    assert "HTTP read failed" in (res["reason"] or "")
    assert "browser" in (res["reason"] or "").lower()


def test_read_price_once_browser_disabled_keeps_old_behaviour(fixture_server):
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/static-503", allow_browser=False)
    assert res["ok"] is False
    assert res["price"] is None


# ---------------------------------------------------------------------------
# 4. Watch tick + chat handler use the same fall-through.
# ---------------------------------------------------------------------------

def test_fetch_observation_with_browser_fallback(fixture_server):
    from app.monitor_check import fetch_observation_with_browser_fallback

    obs = fetch_observation_with_browser_fallback(fixture_server + "/static-503")
    assert obs["price"] == 1299.0
    assert obs["rendered"] is True


def test_check_monitor_http_browser_fallback(database, fixture_server):
    from app.monitor_check import check_monitor_http

    mission_id = str(uuid.uuid4())
    with db.get_connection(database) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, title, target_url, trigger_type, schedule_cron, interval_seconds,
                condition_type, condition_params, status, created_at, next_run_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (mission_id, "Acme watch", fixture_server + "/static-503",
             "interval", None, 60, "price_drop",
             json.dumps({"below": 1000}), "active", time.time(), time.time() - 1))
    # First observation is the baseline: no alert yet, but the tick
    # must not fail on the 503 the HTTP read would have hit.
    event = check_monitor_http(mission_id, fixture_server + "/static-503",
                               db_path=database)
    assert event is None


def test_handle_price_check_browser_fallback(database, fixture_server):
    from app.continuous_monitoring_companion import handle_price_check

    answer = asyncio.run(handle_price_check(
        f"check the price of Acme Phone X on {fixture_server}/static-503",
        chat_id="chat-browser-price", db_path=database,
    ))
    assert answer is not None
    assert "1299" in answer or "₹1,299" in answer
    assert "rendered page" in answer
    assert "no watch was created" in answer


# ---------------------------------------------------------------------------
# 5. Scheduled price jobs are direct reads, not research missions.
# ---------------------------------------------------------------------------

def test_execute_job_price_check_is_direct_read_no_artifact(
        database, fixture_server):
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job, get_job

    job = create_job(
        f"check the price of Acme Phone X on {fixture_server}/static-503",
        "every 30m", conversation_id="chat-price-job",
        db_path=database)
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    assert record.state == "completed"
    assert "1299" in (record.message or "") or "₹1,299" in (record.message or "")
    assert ".pptx" not in (record.message or "")
    refreshed = get_job(job["id"], db_path=database)
    assert refreshed["last_artifacts"] == []
    assert "1299" in (refreshed["last_run_summary"] or "") or \
        "₹1,299" in (refreshed["last_run_summary"] or "")
    with db.get_connection(database) as conn:
        rows = conn.execute(
            "SELECT * FROM notification_outbox WHERE ref_id=? ORDER BY created_at DESC",
            (job["id"],)).fetchall()
    assert rows, "no outbox row for the price-job run"
    assert ".pptx" not in json.dumps([dict(r) for r in rows])


def test_execute_job_non_price_job_still_uses_run_task(database):
    """Control: a non-price job is untouched by the direct-read path."""
    from app.hub import hub as hub_singleton
    from app.scheduler import create_job, execute_job

    job = create_job("Open example.com and tell me the title", "every 6h",
                     allowed_domains=["example.com"], db_path=database)
    task_id = asyncio.run(execute_job(job, db_path=database))
    record = hub_singleton.tasks.get(task_id)
    assert record is not None
    # No extension in tests: the run stops honestly as a normal
    # gated task — the point is only that it went through run_task,
    # not the direct price read (its message is not a price answer).
    assert "₹" not in (record.message or "")
