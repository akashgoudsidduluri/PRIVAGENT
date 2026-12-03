"""Browser-based page rendering for price reads (live monitoring).

Why this module exists: the HTTP-only read in
:mod:`app.monitor_check` fetches a page once over plain HTTP and
looks for a price in the server-rendered HTML. That is fast and
cheap, and it works on static pages — but real store pages are
JS-rendered and actively refuse plain fetches (live, 2026-12-03:
Flipkart answered the monitor's ``PrivAgent-monitor/1.0`` fetch
with HTTP 503, while the same URL served JSON-LD to a browser).
A price check that stops at the HTTP failure therefore reports
"Price unavailable" for a page that has a price — the Phase 2 H2
dead end. This module is the fall-through: render the page in a
real headless Chromium, wait for its JavaScript to run, and read
the price from the *rendered* DOM with the same structured
extraction the HTTP path uses (JSON-LD > microdata > meta >
price-element — never a currency scan of body text).

How it works, and its limits:

* **Stdlib only, no new dependency.** Chromium is driven with
  ``--headless --dump-dom`` via :mod:`subprocess`; the rendered
  HTML is fed to :func:`app.monitor_check.extract_visible`, so
  extraction, SSRF gating and redaction stay in one place.
* **Read-only.** A GET of a public product page; no cookies, no
  credentials, no form submission, no login. The URL passes the
  monitor URL gate (:func:`app.monitor_check._validate_monitor_url`)
  before Chromium is ever launched.
* **VM egress proxy + redirect validation.** In this VM, outbound
  HTTPS goes through an authenticated egress proxy, and Chromium
  ignores proxy credentials from the environment (Chrome bug 16709),
  so a plain headless Chrome gets an empty page. A localhost-only
  forwarding proxy (:class:`_ValidatingProxy`) is therefore started
  on an ephemeral port for EVERY render: it injects
  ``Proxy-Authorization`` (read from the environment at runtime,
  never logged, never written to disk) and forwards to the upstream
  proxy, and Chromium is pointed at it with no credentials of its
  own. On a normal machine with no upstream proxy the same proxy
  still runs and forwards directly. The proxy is also the
  redirect gate (Stream 3 B3/H5): Chromium follows redirects
  internally and ``--dump-dom`` only shows the final page, so the
  proxy re-validates EVERY hop — initial navigation, HTTP 30x,
  meta refresh, JS navigation, subresources — against the same
  destination policy as the HTTP leg
  (:func:`app.url_safety.validate_monitor_url`) before connecting.
  A hop to a disallowed destination is refused and the render
  fails with a blocked reason, never a silent fetch. There is
  deliberately no ``--proxy-bypass-list``: the old bypass let
  Chromium reach loopback hosts without validation; the proxy
  itself connects to the 127.0.0.1 fixture host directly.
* **TLS in this VM.** The egress proxy MITMs TLS with the Hatch
  Sandbox Egress CA, which Chrome's NSS database cannot be updated
  to trust here (``~/.pki/nssdb`` is read-only in this VM), so
  Chromium would fail every handshake with a privacy error.
  ``--ignore-certificate-errors`` is therefore passed **only**
  when ``/etc/ssl/certs/hatch-egress-ca.pem`` exists (the VM
  marker). On any other machine the flag is omitted and
  certificates validate normally. The flag only ever applies to
  this read-only public-page fetch — no credentials or cookies
  are sent, so a forged page can at worst yield a wrong price,
  which is still validated as a structured field, never trusted
  blindly.
* **Bounded.** One render attempt costs at most
  ``BROWSER_RENDER_TIMEOUT_S`` (default 40s) of wall time; two
  attempts max, with a backoff between them. A render that
  produces an empty DOM, no price field, or a timeout is a
  failure with a reason — never a guessed price.
* **Chromium discovery.** ``PRIVAGENT_CHROMIUM`` (explicit path)
  first, then the Playwright cache
  (``~/.cache/ms-playwright/chromium-*/chrome-linux/chrome``),
  then ``chromium`` / ``chromium-browser`` / ``google-chrome`` on
  PATH. When no Chromium is found the browser path is simply
  unavailable and the caller falls back to its honest
  "unavailable" answer — the module never installs anything.
"""
from __future__ import annotations

import base64
import os
import re
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# One render: virtual time the page gets to run its JavaScript
# (Flipkart renders its price well inside 8s of virtual time;
# the 21s wall time on the warm run was the page's own network,
# not the budget).
BROWSER_VIRTUAL_TIME_MS = 8000
# Wall-clock cap per render attempt. Two attempts max, so a browser
# price read costs at most ~80s + backoff — slow, but it is a
# fall-through for a page the fast HTTP read could not read at all.
BROWSER_RENDER_TIMEOUT_S = 40.0
BROWSER_ATTEMPTS = 2
BROWSER_BACKOFF_S = (3.0, 8.0)
# A rendered DOM smaller than this (after stripping tags) is an
# empty / blocked page, not a product page. Deliberately tiny: a
# real page can be short ("Field Notes / Nothing for sale here"
# is ~60 chars), while a blocked load dumps a literally empty
# body (0 chars). Chrome error pages are caught by the marker
# check in render_page_dom, not by this threshold.
_MIN_RENDERED_TEXT_CHARS = 10
# Marker for the VM whose egress proxy MITMs TLS; only there is
# --ignore-certificate-errors passed (see module docstring).
_VM_EGRESS_CA = "/etc/ssl/certs/hatch-egress-ca.pem"


def find_chromium() -> str | None:
    """Path to a Chromium binary, or None when none is available."""
    explicit = os.environ.get("PRIVAGENT_CHROMIUM")
    if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
        return explicit
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            return found
    cache = os.path.expanduser("~/.cache/ms-playwright")
    try:
        entries = sorted(os.listdir(cache))
    except OSError:
        entries = []
    for entry in entries:
        if not entry.startswith("chromium-"):
            continue
        for candidate in (
            os.path.join(cache, entry, "chrome-linux", "chrome"),
            os.path.join(cache, entry, "chrome-linux", "headless_shell"),
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _upstream_proxy() -> tuple[str, int, str] | None:
    """(host, port, base64 auth) for the egress proxy in the
    environment, or None when no proxy (or no credentials) is
    configured. The credential is read at runtime and never logged."""
    raw = os.environ.get("https_proxy") or os.environ.get("http_proxy") or ""
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if not parts.hostname or not parts.port:
        return None
    user = urllib.parse.unquote(parts.username or "")
    password = urllib.parse.unquote(parts.password or "")
    if not user:
        return None
    auth = base64.b64encode(f"{user}:{password}".encode()).decode()
    return parts.hostname, parts.port, auth


def _relay(a: socket.socket, b: socket.socket) -> None:
    """Bidirectional byte relay between two sockets until either closes."""
    try:
        while True:
            ready, _, _ = select.select([a, b], [], [], 30)
            if not ready:
                break
            for src, dst in ((a, b), (b, a)):
                if src in ready:
                    data = src.recv(65536)
                    if not data:
                        return
                    dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (a, b):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()


class _ValidatingProxy:
    """Localhost-only VALIDATING forward proxy for Chromium renders.

    Stream 3 (B3/H5, 2026-12-03) — this is the fix for the browser
    leg's redirect-validation gap (``browser_read.py:238`` in the
    Phase 2 report): headless Chromium follows redirects internally
    and ``--dump-dom`` only ever shows the FINAL page, so no amount
    of post-hoc checking can see the hops. The proxy sees them all:
    it is started for EVERY render (not only when an upstream egress
    proxy exists) and Chromium is pointed at it with ``--proxy-server``
    and NO ``--proxy-bypass-list``, so the initial navigation, every
    redirect hop (HTTP 30x, meta refresh, JS navigation) and every
    subresource request passes through here first.

    Each CONNECT target and each plain-HTTP request URL is validated
    with the SAME destination policy as the HTTP leg
    (:func:`app.url_safety.validate_monitor_url`) BEFORE any
    connection is made. A hop to a disallowed destination is never
    connected to: a CONNECT is refused (the connection is closed,
    Chrome shows ``ERR_PROXY_CONNECTION_FAILED``) and a plain-HTTP
    request gets a 403. The hop is recorded in :attr:`blocked_hops`
    so :func:`render_page_dom` can report WHY the render failed
    instead of a bare "could not load the page" — a blocked hop is
    an honest blocked/unavailable result, never a silent fetch.

    Forwarding: validated non-fixture hosts go to the authenticated
    upstream egress proxy when one is configured (``Proxy-Authorization``
    injected here, never given to Chromium), otherwise direct. The
    ``127.0.0.1`` fixture host ALWAYS goes direct — an upstream
    proxy could not reach this machine's loopback test/demo servers
    anyway (this is also why the old ``--proxy-bypass-list`` existed;
    routing the fixture through this proxy instead keeps the hop
    validated without losing local access). The credential never
    appears in a log line, a file, or an error message.
    """

    def __init__(self, upstream: tuple[str, int, str] | None = None) -> None:
        self._upstream = upstream
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        # (target, reason) for every hop refused during this render.
        self.blocked_hops: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def _record_blocked(self, target: str, reason: str) -> None:
        with self._lock:
            self.blocked_hops.append((target, reason))

    def __enter__(self) -> str:
        from .url_safety import canonical_ipv4, safe_url_for_log, validate_monitor_url

        upstream = self._upstream
        proxy = self

        def _is_fixture_host(host: str) -> bool:
            # The fixture address in any spelling (127.0.0.1,
            # 2130706433, 0x7f000001, 127.1, trailing dot): judge
            # the canonical address, never the spelling.
            canon = canonical_ipv4(host)
            return canon == "127.0.0.1"

        def _direct_target(host: str, port: int) -> tuple[str, int]:
            # Connect by canonical IP when the host is a numeric
            # spelling, so "2130706433" really dials 127.0.0.1.
            canon = canonical_ipv4(host)
            return (canon or host, port)

        def _connect_direct(host: str, port: int) -> socket.socket:
            target_host, target_port = _direct_target(host, port)
            return socket.create_connection((target_host, target_port), timeout=15)

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # keep logs clean
                pass

            def _refuse_connect(self) -> None:
                # Close without answering: Chrome reports
                # ERR_PROXY_CONNECTION_FAILED for the hop, and the
                # refusal is recorded for render_page_dom to report.
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.connection.close()

            def do_CONNECT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler name
                target = self.path or ""
                hostport = target.rpartition(":")
                host, port_s = hostport[0], hostport[2]
                try:
                    port = int(port_s) if port_s else 443
                except ValueError:
                    self._refuse_connect()
                    return
                ok, reason = validate_monitor_url(f"https://{host}/")
                if not ok:
                    proxy._record_blocked(target, reason or "disallowed destination")
                    self._refuse_connect()
                    return
                try:
                    if upstream is not None and not _is_fixture_host(host):
                        up = socket.create_connection((upstream[0], upstream[1]), timeout=15)
                        up.sendall(
                            f"CONNECT {target} HTTP/1.1\r\n"
                            f"Host: {target}\r\n"
                            f"Proxy-Authorization: Basic {upstream[2]}\r\n\r\n".encode()
                        )
                        reader = up.makefile("rb")
                        status = reader.readline().decode("iso-8859-1", "replace")
                        if " 200" not in status:
                            self.send_error(502, "upstream CONNECT failed")
                            up.close()
                            return
                        while True:
                            header = reader.readline()
                            if header in (b"\r\n", b"\n", b""):
                                break
                    else:
                        up = _connect_direct(host, port)
                    self.send_response(200, "Connection established")
                    self.end_headers()
                    relay_thread = threading.Thread(
                        target=_relay, args=(self.connection, up), daemon=True)
                    relay_thread.start()
                    relay_thread.join()
                except Exception:
                    try:
                        self.send_error(502, "proxy error")
                    except Exception:
                        pass

            def _forward_http(self) -> None:
                target = self.path or ""
                ok, reason = validate_monitor_url(target)
                if not ok:
                    proxy._record_blocked(
                        safe_url_for_log(target), reason or "disallowed destination")
                    try:
                        body = (
                            "<!DOCTYPE html><html><head>"
                            "<title>Error response</title></head><body>"
                            "<h1>Blocked by URL policy</h1>"
                            f"<p><!-- {_PROXY_BLOCK_MARKER} --></p>"
                            "</body></html>"
                        ).encode("utf-8")
                        self.send_response(403, "destination blocked by URL policy")
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except Exception:
                        pass
                    return
                try:
                    parts = urllib.parse.urlsplit(target)
                    host = parts.hostname or ""
                    port = parts.port or (443 if parts.scheme == "https" else 80)
                    length = int(self.headers.get("Content-Length") or 0)
                    headers = "".join(
                        f"{k}: {v}\r\n" for k, v in self.headers.items()
                        if k.lower() not in (
                            "proxy-authorization", "proxy-connection", "connection")
                    )
                    origin_form = parts.path or "/"
                    if parts.query:
                        origin_form += "?" + parts.query
                    if upstream is not None and not _is_fixture_host(host):
                        up = socket.create_connection((upstream[0], upstream[1]), timeout=15)
                        up.sendall(
                            (f"{self.command} {target} HTTP/1.1\r\n"
                             f"{headers}"
                             f"Proxy-Authorization: Basic {upstream[2]}\r\n"
                             "Connection: close\r\n\r\n").encode("iso-8859-1")
                        )
                    else:
                        up = _connect_direct(host, port)
                        up.sendall(
                            (f"{self.command} {origin_form} HTTP/1.1\r\n"
                             f"Host: {parts.netloc}\r\n"
                             f"{headers}"
                             "Connection: close\r\n\r\n").encode("iso-8859-1")
                        )
                    if length:
                        up.sendall(self.rfile.read(length))
                    while True:
                        chunk = up.recv(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                    up.close()
                    # The relayed response may carry no Content-Length
                    # (an HTTP/1.0 origin, a bare 302): on this
                    # HTTP/1.1 keep-alive proxy connection Chrome
                    # cannot tell where such a body ends unless the
                    # connection closes, so it waits. Close it: a
                    # render makes a handful of requests, and a fresh
                    # proxy connection per response is unambiguous.
                    self.close_connection = True
                except Exception:
                    try:
                        self.send_error(502, "proxy error")
                    except Exception:
                        pass

            do_GET = _forward_http
            do_POST = _forward_http
            do_HEAD = _forward_http
            do_PUT = _forward_http
            do_DELETE = _forward_http
            do_OPTIONS = _forward_http

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# Marker embedded in the validating proxy's 403 body. render_page_dom
# looks for it (together with the "Error response" title) to tell a
# policy-blocked main-frame navigation apart from a page that merely
# rendered: Chrome displays a 403 response body as the document, so
# without the marker a blocked redirect would look like a render.
_PROXY_BLOCK_MARKER = "privagent-url-policy-blocked"


# Backwards-compatible alias: the old name described only the
# egress-forwarding half of what this proxy now does.
_LocalEgressProxy = _ValidatingProxy


def render_page_dom(url: str, *, timeout_s: float = BROWSER_RENDER_TIMEOUT_S,
                    virtual_time_ms: int = BROWSER_VIRTUAL_TIME_MS,
                    chromium: str | None = None) -> tuple[str | None, str | None]:
    """Render ``url`` in headless Chromium and return its DOM HTML.

    Returns ``(html, None)`` on success, or ``(None, reason)`` when
    Chromium is missing, the render times out, exits non-zero, or
    produces an empty DOM. The caller decides what an empty DOM
    means; this function never guesses. ``url`` is gated here
    against the monitor URL policy (defence in depth — callers gate
    too), and EVERY redirect hop Chromium follows is re-validated
    by the :class:`_ValidatingProxy` before it is connected to (see
    the class docstring): a hop to a disallowed destination stops
    the render with a blocked reason, never a silent fetch.
    """
    from .url_safety import safe_url_for_log, validate_monitor_url

    ok, gate_reason = validate_monitor_url(url)
    if not ok:
        return None, f"browser read refused {safe_url_for_log(url)}: {gate_reason}"
    binary = chromium or find_chromium()
    if binary is None:
        return None, "browser read unavailable: no Chromium found (set PRIVAGENT_CHROMIUM)"
    upstream = _upstream_proxy()
    blocked_hops: list[tuple[str, str]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="privagent-chrome-") as profile:
            cmd = [
                binary, "--headless=new", "--disable-gpu", "--no-sandbox",
                "--disable-dev-shm-usage",
                "--blink-settings=imagesEnabled=false",
                f"--user-data-dir={profile}",
                f"--virtual-time-budget={int(virtual_time_ms)}",
                "--dump-dom",
                # Chrome bypasses the proxy for loopback hosts by
                # default; "<-loopback" disables that implicit
                # bypass so fixture redirects are validated too.
                "--proxy-bypass-list=<-loopback>",
            ]
            if os.path.exists(_VM_EGRESS_CA):
                # VM egress MITM (see module docstring): the CA cannot
                # be added to Chrome's read-only NSS db here.
                cmd.append("--ignore-certificate-errors")
            # The validating proxy runs for EVERY render. There is
            # deliberately no --proxy-bypass-list: the old bypass
            # for localhost/127.0.0.1 let Chromium reach loopback
            # hosts without any hop validation. The proxy itself
            # connects to the fixture host directly (see
            # _ValidatingProxy), so local test/demo servers still
            # render — validated, not bypassed.
            _proxy = _ValidatingProxy(upstream)
            with _proxy as local_proxy:
                proxy_blocked = _proxy.blocked_hops
                cmd.append(f"--proxy-server={local_proxy}")
                cmd.append(url)
                proc = subprocess.run(
                    cmd, capture_output=True, timeout=timeout_s, text=True)
                # The `with` block closes the proxy on exit; read
                # the recorded hops before that happens.
                blocked_hops = list(proxy_blocked)
    except subprocess.TimeoutExpired:
        return None, f"browser render timed out after {timeout_s:g}s"
    except (OSError, ValueError) as exc:
        return None, f"browser render failed to start: {exc}"
    html_out = proc.stdout or ""
    if proc.returncode != 0 and not html_out.strip():
        err = (proc.stderr or "").strip().splitlines()
        detail = err[-1][:200] if err else f"exit {proc.returncode}"
        return None, f"browser render failed ({detail})"
    # Chrome renders its own error page when the load fails
    # (connection refused, DNS, SSL) — it has plenty of text, so
    # the empty-DOM check below would not catch it, and the
    # extractor would then report "no price field" for a page
    # that never loaded. Detect the error page and fail honestly.
    _error_markers = (
        "<title>Privacy error</title>",
        "This site can\u2019t be reached",
        "This site can't be reached",
        "ERR_CONNECTION_", "ERR_SSL_", "ERR_NAME_NOT_RESOLVED",
        "ERR_CERT_", "ERR_PROXY_CONNECTION_FAILED",
    )
    if blocked_hops and _PROXY_BLOCK_MARKER in html_out \
            and "<title>Error response</title>" in html_out:
        # The main-frame navigation ended on the validating proxy's
        # 403 page: the hop was refused, the destination was never
        # fetched. (A blocked subresource alone does not reach
        # this branch — the dumped document would be the real page,
        # not the proxy's error page.)
        target, reason = blocked_hops[0]
        return None, (
            "browser redirect blocked: "
            f"{safe_url_for_log(target)} rejected ({reason}); "
            "the page was not fetched from that destination")
    if any(marker in html_out for marker in _error_markers):
        if blocked_hops:
            # The main-frame navigation (or its redirect chain) hit
            # a hop the validating proxy refused: say which hop and
            # why, instead of the generic error-page message. A
            # blocked subresource alone does not reach this branch —
            # the page still renders then — so a hop named here is
            # one the render actually needed.
            target, reason = blocked_hops[0]
            return None, (
                "browser redirect blocked: "
                f"{safe_url_for_log(target)} rejected ({reason}); "
                "the page was not fetched from that destination")
        return None, "browser could not load the page (Chrome showed an error page)"
    # An empty <html><head></head><body></body></html> is what a
    # blocked / failed load dumps — not a product page.
    text_len = len(re.sub(r"<[^>]+>", "", html_out).strip())
    if text_len < _MIN_RENDERED_TEXT_CHARS:
        return None, "browser rendered an empty page (the site may have blocked the headless browser)"
    return html_out, None


def read_rendered_observation(url: str, *, attempts: int = BROWSER_ATTEMPTS,
                              timeout_s: float = BROWSER_RENDER_TIMEOUT_S,
                              chromium: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    """Render ``url`` once (with retries) and parse the rendered DOM.

    Returns ``(observation, None)`` where the observation is the
    same shape :func:`app.monitor_check.extract_visible` returns
    (text, elements, price_info, product_name), plus
    ``"rendered": True`` and ``"url"`` — or ``(None, reason)``
    when every render attempt failed. A rendered page with no
    price field still returns its observation (price None); only
    a failed render returns None. One render serves both the
    price read and the watch-tick text observation, so callers
    never render the same page twice.
    """
    from .monitor_check import _validate_monitor_url, extract_visible

    from .url_safety import safe_url_for_log

    ok, gate_reason = _validate_monitor_url(url)
    if not ok:
        return None, f"Monitor browser check refused {safe_url_for_log(url)}: {gate_reason}"
    last_reason: str | None = None
    for attempt in range(max(1, int(attempts))):
        budget = BROWSER_VIRTUAL_TIME_MS + attempt * 5000
        html_out, err = render_page_dom(
            url, timeout_s=timeout_s, virtual_time_ms=budget, chromium=chromium)
        if err is not None:
            last_reason = err
        else:
            try:
                observation = extract_visible(html_out or "")
            except Exception as exc:  # noqa: BLE001 - a bad DOM must not crash the caller
                last_reason = f"could not parse rendered page: {exc}"
            else:
                # The echoed URL is scrubbed of credentials / secret
                # query values (B3 credential isolation): legitimate
                # product URLs pass through unchanged.
                observation["url"] = safe_url_for_log(url, max_len=2000)
                observation["truncated"] = False
                observation["rendered"] = True
                return observation, None
        if attempt + 1 < max(1, int(attempts)):
            backoff = BROWSER_BACKOFF_S[min(attempt, len(BROWSER_BACKOFF_S) - 1)]
            time.sleep(backoff)
    return None, last_reason or "unknown error"


def read_price_via_browser(url: str, *, attempts: int = BROWSER_ATTEMPTS,
                           timeout_s: float = BROWSER_RENDER_TIMEOUT_S,
                           chromium: str | None = None) -> dict[str, Any]:
    """Read a product price from the *rendered* DOM of ``url``.

    Same return shape as :func:`app.monitor_check.read_price_once`:
    ``{"ok", "price", "currency", "product_name", "site", "url",
    "source", "reason", "rendered": True}``. The price comes only
    from a validated structured field in the rendered DOM (JSON-LD
    > microdata > meta > price-element, via
    :func:`app.monitor_check.extract_visible`) — never a currency
    scan of body text. Retries a failed render with a backoff and a
    longer virtual-time budget; a page whose rendered DOM carries
    no price field returns ``ok`` True with ``price`` None, exactly
    like the HTTP read, so the two cases stay distinguishable.
    """
    from .monitor_check import _site_of
    from .url_safety import safe_url_for_log

    site = _site_of(url)
    observation, err = read_rendered_observation(
        url, attempts=attempts, timeout_s=timeout_s, chromium=chromium)
    if err is not None:
        return {"ok": False, "price": None, "currency": None,
                "product_name": None, "site": site, "url": safe_url_for_log(url, max_len=2000),
                "source": None, "rendered": True,
                "reason": f"browser read failed: {err}"}
    price_info = observation.get("price_info") or {}
    price = price_info.get("price")
    if price is None:
        price = observation.get("price")
    name = price_info.get("name") or observation.get("product_name")
    if price is not None:
        return {"ok": True, "price": float(price),
                "currency": price_info.get("currency"),
                "product_name": name, "site": site, "url": safe_url_for_log(url, max_len=2000),
                "source": price_info.get("source"),
                "rendered": True, "reason": None}
    # Rendered fine, but no structured price field: that is a
    # property of the page, not a transient failure — retrying the
    # same render will not invent one.
    return {"ok": True, "price": None, "currency": None,
            "product_name": name, "site": site, "url": safe_url_for_log(url, max_len=2000),
            "source": None, "rendered": True,
            "reason": ("no price field found on the rendered page "
                       "(no JSON-LD offer, microdata, price meta or "
                       "price element)")}
