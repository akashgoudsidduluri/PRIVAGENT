"""Stream 3 (B3/H5, 2026-12-03) — network / privacy validation.

Covers the work that has no home in ``test_ssrf_stream_d.py``:

* :mod:`app.url_safety` — the one shared validator: host
  canonicalisation (percent-decode, trailing dot, non-canonical
  IPv4, IDNA), fail-closed DNS, redirect-chain validation, and
  safe logging (credentials / sensitive query values never appear
  in a log line or error message).
* Browser leg — the validating proxy in :mod:`app.browser_read`:
  every redirect hop Chromium follows is re-validated before it
  is connected to (fixture servers only; no probe ever fetches a
  private IP or an external host).
* Research fetch sites — ``pipeline._http_get_text`` /
  ``_fetch_pdf_text`` and ``job_discovery._http_get`` /
  ``_check_one_url`` now gate the URL and re-validate every
  redirect hop with the shared policy.
* Credential isolation — a URL carrying ``user:pass`` or a
  ``?token=`` is refused before any fetch, and the secret never
  appears in the returned reason / log string.

Verification labels: everything here is unit / fixture level
(local servers on 127.0.0.1, stubbed DNS, headless Chromium from
the Playwright cache). No test here claims a live external
retrieval, a live provider, or an extension-driven run.
"""
from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adaptive_retrieval import retrieve_observation
from app.browser_read import read_rendered_observation, render_page_dom
from app.monitor_check import _validate_monitor_url, fetch_observation, read_price_once
from app.research.job_discovery import JobListing, _check_one_url, _http_get
from app.research.pipeline import _fetch_pdf_text, _http_get_text
from app.url_safety import (
    canonical_host,
    canonical_ipv4,
    is_safe_public_url,
    safe_url_for_log,
    validate_monitor_url,
    validate_redirect_chain,
    validate_url,
)
from app.website_resolver import validate_redirect_chain as resolver_chain


def _stub_public(host, port, proto=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def _stub_private(host, port, proto=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]


def _stub_dns_fail(host, port, proto=0):
    raise socket.gaierror("Name or service not known")


# ---------------------------------------------------------------------------
# 1. Host canonicalisation — crafted URLs, all rejected before any fetch
# ---------------------------------------------------------------------------

# Every spelling below denotes a loopback / private / metadata host.
# None of them may reach a fetch: the verdict is the validator's,
# and no socket is ever opened for them in these tests.
CRAFTED_PRIVATE_URLS = [
    "http://2130706433/",            # decimal 127.0.0.1
    "http://127.0.0.1./",           # trailing dot on loopback
    "http://2130706433./",          # decimal + trailing dot
    "http://0x7f000001/",           # hex 127.0.0.1
    "http://0x7f.0.0.1/",
    "http://0177.0.0.1/",           # octal 127.0.0.1
    "http://127.1/",                # short 127.0.0.1
    "http://127.0.1/",
    "http://%31%32%37.0.0.1/",      # percent-encoded 127.0.0.1
    "http://%31%32%37%2e%30%2e%30%2e%31/",
    "http://%6c%6f%63%61%6c%68%6f%73%74/",  # percent-encoded localhost
    "http://%31%36%39.254.169.254/",  # percent-encoded metadata
    "http://2852039166/",           # decimal 169.254.169.254
    "http://0xa9fea9fe/",           # hex 169.254.169.254
    "http://0251.0376.0251.0376/",  # octal 169.254.169.254
    "http://3232235521/",           # decimal 192.168.0.1
    "http://localhost./",
    "http://LOCALHOST/",
    "http://[::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[::ffff:10.0.0.1]/",
    "http://[64:ff9b::a9fe:a9fe]/",  # NAT64 cloud metadata
    "http://[64:ff9b::7f00:2]/",    # NAT64 loopback (non-fixture)
    "http://user:pass@127.0.0.1/",
    "http://example.com@127.0.0.1/",
    "http://127.0.0.1.nip.io/",
    "http://192.168.1.1.sslip.io/",
    "file:///etc/passwd",
    "ftp://example.com/",
    "javascript:alert(1)",
    "http://metadata.google.internal/",
    "http://foo.internal/",
    "http://foo.local/",
]


@pytest.mark.parametrize("url", CRAFTED_PRIVATE_URLS)
def test_shared_validator_blocks_crafted_private_urls(url):
    # Browser/research policy: no fixture allowance, DNS always.
    ok, _ = is_safe_public_url(url, resolver=_stub_public)
    assert ok is False, f"{url} allowed by the shared validator"


@pytest.mark.parametrize("url", CRAFTED_PRIVATE_URLS)
def test_monitor_validator_blocks_crafted_private_urls(url):
    # Monitor policy: any spelling denoting the fixture address
    # is allowed by design, so only the non-fixture craftings are
    # asserted here — the fixture spellings are pinned separately
    # below.
    import ipaddress as _ip
    import urllib.parse as _up
    from app.url_safety import ip_is_safe as _ip_safe
    _raw_host = (_up.urlsplit(url).hostname or "").rstrip(".")
    _canon = canonical_host(_raw_host)
    if _canon:
        # Non-canonical IPv4 spellings (2130706433, 0x7f000001,
        # 127.1) do not parse as IP literals — normalise first.
        _ip_text = canonical_ipv4(_canon) or _canon
        try:
            _ip_obj = _ip.ip_address(_ip_text)
        except ValueError:
            _ip_obj = None
        if _ip_obj is not None and _ip_safe(_ip_obj, allow_fixture=True)[0] \
                and not _ip_safe(_ip_obj, allow_fixture=False)[0]:
            pytest.skip("denotes the fixture address, allowed by monitor policy")
    ok, _ = _validate_monitor_url(url)
    assert ok is False, f"{url} allowed by the monitor validator"


def test_canonical_host_decodes_and_normalises():
    assert canonical_host("%31%32%37.0.0.1") == "127.0.0.1"
    assert canonical_host("LOCALHOST.") == "localhost"
    assert canonical_host("2130706433.") == "2130706433"
    assert canonical_host("münchen.de") == "xn--mnchen-3ya.de"
    assert canonical_host("EXAMPLE.COM") == "example.com"
    assert canonical_host("::ffff:127.0.0.1%25eth0") == "::ffff:7f00:1"
    assert canonical_host("") is None
    assert canonical_host("exa mple.com") is None


def test_canonical_ipv4_covers_all_forms():
    assert canonical_ipv4("2130706433") == "127.0.0.1"
    assert canonical_ipv4("0x7f000001") == "127.0.0.1"
    assert canonical_ipv4("0177.0.0.1") == "127.0.0.1"
    assert canonical_ipv4("127.1") == "127.0.0.1"
    assert canonical_ipv4("2852039166") == "169.254.169.254"
    assert canonical_ipv4("example.com") is None
    assert canonical_ipv4("1.2.3.4.5") is None


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://127.0.0.1./",
    "http://2130706433/",
    "http://0x7f000001/",
    "http://0177.0.0.1/",
    "http://127.1/",
    "http://[::ffff:127.0.0.1]/",
    "http://[64:ff9b::7f00:1]/",
    "http://[::ffff:127.0.0.1%25eth0]/",
])
def test_monitor_validator_still_allows_fixture_spellings(url):
    # The fixture policy is unchanged: the shared validator only
    # moved it, it did not narrow it.
    ok, reason = validate_monitor_url(url)
    assert ok is True, f"{url} blocked: {reason}"


# ---------------------------------------------------------------------------
# 2. DNS failure fails closed, on both policies
# ---------------------------------------------------------------------------

def test_dns_failure_fails_closed_shared_validator():
    ok, reason = validate_url("https://example.com/", dns_mode="always",
                              resolver=_stub_dns_fail)
    assert ok is False
    assert "does not resolve" in (reason or "")


def test_dns_failure_fails_closed_browser_validator():
    ok, _ = is_safe_public_url("https://example.com/", resolver=_stub_dns_fail)
    assert ok is False


def test_dns_rebinding_still_blocked():
    ok, reason = is_safe_public_url("https://example.com/", resolver=_stub_private)
    assert ok is False
    assert "127.0.0.1" in (reason or "")


def test_public_host_passes_with_public_dns():
    ok, reason = is_safe_public_url("https://example.com/", resolver=_stub_public)
    assert ok is True, reason


# ---------------------------------------------------------------------------
# 3. Redirect chains — every hop judged, relative hops resolved
# ---------------------------------------------------------------------------

def test_redirect_chain_blocks_obscured_hops():
    ok, _ = validate_redirect_chain(
        "https://example.com/", ["http://%31%32%37.0.0.1/"],
        resolver=_stub_public)
    assert ok is False
    ok, _ = validate_redirect_chain(
        "https://example.com/", ["https://example.com/a", "http://2130706433/"],
        resolver=_stub_public)
    assert ok is False


def test_redirect_chain_resolves_relative_hops():
    # A relative hop is resolved against the previous hop before
    # validation (the old chain validator judged the raw "/step2"
    # string and rejected every relative chain).
    ok, reason = resolver_chain(
        "https://example.com/", ["/a", "/b"], resolver=_stub_public)
    assert ok is True, reason


def test_redirect_chain_rejects_too_many_hops():
    ok, reason = validate_redirect_chain(
        "https://example.com/", [f"https://example.com/{i}" for i in range(11)],
        resolver=_stub_public)
    assert ok is False
    assert "exceeds maximum" in (reason or "")


def test_redirect_chain_allows_public_hops():
    ok, reason = validate_redirect_chain(
        "https://example.com/",
        ["https://example.com/a", "https://example.org/b"],
        resolver=_stub_public)
    assert ok is True, reason


# ---------------------------------------------------------------------------
# 4. Safe logging — no credentials or secrets in log/error strings
# ---------------------------------------------------------------------------

def test_safe_url_for_log_strips_userinfo_and_secrets():
    logged = safe_url_for_log(
        "http://user:s3cretpass@example.com:8080/path?token=abc123&api_key=kk&q=hello#frag")
    assert "s3cretpass" not in logged
    assert "abc123" not in logged
    assert "kk" not in logged
    assert "user" not in logged
    assert "example.com:8080/path" in logged
    assert "q=hello" in logged
    assert "token=<redacted>" in logged
    assert "api_key=<redacted>" in logged
    assert "#frag" not in logged


def test_safe_url_for_log_never_raises():
    assert safe_url_for_log(None) == ""
    assert safe_url_for_log("http://[::1") == "<unparseable-url>" or "unparseable" in safe_url_for_log("http://[::1")


def test_price_check_never_echoes_credentials():
    # A userinfo URL is refused before any fetch, and the secret
    # must not appear in the returned reason.
    res = read_price_once("http://user:s3cretpass@example.com/product")
    assert res["ok"] is False
    assert "s3cretpass" not in (res.get("reason") or "")
    assert "s3cretpass" not in str(res)


def test_http_fetch_refusal_never_echoes_credentials():
    with pytest.raises(ValueError) as excinfo:
        fetch_observation("http://user:s3cretpass@127.0.0.1:9/x", timeout=2)
    assert "s3cretpass" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# 5. Research fetch sites — gated, per-hop validated
# ---------------------------------------------------------------------------

def test_research_http_get_text_refuses_private_url_without_fetching():
    with pytest.raises(ValueError, match="refused"):
        _http_get_text("http://2852039166/")  # decimal 169.254.169.254


def test_research_pdf_fetch_refuses_private_url_without_fetching():
    with pytest.raises(ValueError, match="refused"):
        _fetch_pdf_text("http://169.254.169.254/latest/meta-data/")


def test_job_discovery_http_get_refuses_private_url_without_fetching():
    with pytest.raises(ValueError, match="refused"):
        _http_get("http://0xa9fea9fe/")


def test_job_discovery_url_check_refuses_private_listing():
    job = JobListing(title="X", company="Y", url="http://10.0.0.5/admin", source="RemoteOK")
    _job, ok, detail = _check_one_url(job)
    assert ok is False
    assert "refused" in detail.lower()


class _Redirector(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/ok":
            body = b"<html><body><h1>OK</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/to-priv":
            self.send_response(302)
            self.send_header("Location", "http://10.0.0.5/")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def redirector():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Redirector)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_research_http_get_text_blocks_private_redirect_hop(redirector):
    import urllib.error

    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _http_get_text(redirector + "/to-priv")
    assert "Redirect rejected" in str(excinfo.value)


def test_research_http_get_text_control_fetches(redirector):
    assert "OK" in _http_get_text(redirector + "/ok")


# ---------------------------------------------------------------------------
# 6. Browser leg — validating proxy (fixture, headless Chromium)
# ---------------------------------------------------------------------------

_JS_PRODUCT_HTML = """<html><head><title>Acme Phone X</title></head>
<body><h1>Acme Phone X</h1><div id="price"></div>
<script>
setTimeout(function(){
  var s = document.createElement('script');
  s.type = 'application/ld+json';
  s.textContent = '{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X", "offers": {"@type": "Offer", "price": "1299", "priceCurrency": "INR"}}';
  document.head.appendChild(s);
}, 300);
</script></body></html>"""


class _BrowserFixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    base = ""

    def log_message(self, *a):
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
        if self.path == "/js-product":
            self._send(_JS_PRODUCT_HTML)
        elif self.path == "/to-priv":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
        elif self.path == "/to-pct":
            # Percent-encoded 169.254.169.254: Chrome decodes the
            # host, the proxy judges the decoded destination.
            self.send_response(302)
            self.send_header("Location", "http://%31%36%39.254.169.254/")
            self.end_headers()
        elif self.path == "/to-decimal-fixture":
            # A redirect to the SAME fixture host in its decimal
            # spelling: the monitor policy admits the fixture, so
            # this hop is allowed — the policy is the HTTP leg's.
            port = self.server.server_address[1]
            self.send_response(302)
            self.send_header("Location", f"http://2130706433:{port}/js-product")
            self.end_headers()
        elif self.path == "/chain":
            self.send_response(302)
            self.send_header("Location", "/step2")
            self.end_headers()
        elif self.path == "/step2":
            self.send_response(302)
            self.send_header("Location", "http://10.0.0.5/")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def browser_fixture():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _BrowserFixture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_browser_leg_refuses_private_url_before_launch(browser_fixture):
    html, err = render_page_dom("http://169.254.169.254/latest/meta-data/")
    assert html is None
    assert err is not None and "refused" in err


def test_browser_leg_blocks_redirect_to_metadata(browser_fixture):
    html, err = render_page_dom(browser_fixture + "/to-priv", timeout_s=40)
    assert html is None, "redirect to metadata rendered a page"
    assert err is not None and "blocked" in err.lower(), err


def test_browser_leg_blocks_redirect_to_percent_encoded_host(browser_fixture):
    html, err = render_page_dom(browser_fixture + "/to-pct", timeout_s=40)
    assert html is None, "redirect to percent-encoded host rendered a page"
    assert err is not None and "blocked" in err.lower(), err


def test_browser_leg_blocks_redirect_chain_to_private(browser_fixture):
    html, err = render_page_dom(browser_fixture + "/chain", timeout_s=40)
    assert html is None, "redirect chain to private host rendered a page"
    assert err is not None and "blocked" in err.lower(), err


def test_browser_leg_allows_redirect_to_fixture_spelling(browser_fixture):
    # Same host, decimal spelling: admitted by the monitor policy,
    # so the render must succeed and the JS price must be readable.
    obs, err = read_rendered_observation(
        browser_fixture + "/to-decimal-fixture", attempts=1, timeout_s=40)
    assert err is None, err
    assert obs is not None
    assert (obs.get("price_info") or {}).get("price") == 1299.0


def test_browser_leg_control_renders_through_proxy(browser_fixture):
    obs, err = read_rendered_observation(
        browser_fixture + "/js-product", attempts=1, timeout_s=40)
    assert err is None, err
    assert (obs.get("price_info") or {}).get("price") == 1299.0


# ---------------------------------------------------------------------------
# 7. Adaptive retrieval — the up-front gate refuses before any leg runs
# ---------------------------------------------------------------------------

def test_adaptive_retrieval_gate_refuses_private_before_any_leg():
    result = retrieve_observation("http://169.254.169.254/latest/meta-data/")
    assert result.status == "unavailable"
    assert "refused" in (result.reason or "").lower()
    assert result.observation is None
    assert result.attempts and result.attempts[0].ok is False


def test_adaptive_retrieval_gate_refuses_crafted_host():
    # Decimal 169.254.169.254: the shared validator blocks it, so
    # no leg runs. (2130706433 denotes the admitted fixture host,
    # so it passes the gate and the proxied fetch answers.)
    result = retrieve_observation("http://2852039166/admin")
    assert result.status == "unavailable"
    assert result.observation is None
