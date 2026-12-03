"""One shared URL-safety validator for every network fetch in PrivAgent.

Stream 3 (B3/H5, 2026-12-03). Before this module the same policy was
re-implemented in three places — :func:`app.monitor_check._validate_monitor_url`
(HTTP leg), :func:`app.website_resolver.is_safe_public_url` (browser /
research leg) — and each copy had drifted: the browser copy had no
percent-encoded-host rejection and no canonical-IPv4 normalisation
(Phase 2 H5 GAP-D1/D2, pinned by xfails in
``tests/test_ssrf_stream_d.py``), and its DNS-failure branch failed
OPEN (a host that did not resolve locally was passed through). Every
execution path now funnels through :func:`validate_url` here:

* HTTP leg — :mod:`app.monitor_check` (``_validate_monitor_url`` is a
  thin alias; ``_ValidatingRedirectHandler`` validates every hop).
* Browser leg — :mod:`app.browser_read` gates the initial URL with the
  monitor policy and routes Chromium through a validating localhost
  proxy that re-validates every CONNECT / request hop (redirects
  included) before any connection is made.
* Research — :mod:`app.research.collector` (per-hop ``httpx`` loop),
  :mod:`app.research.pipeline` (``_http_get_text`` / ``_fetch_pdf_text``),
  :mod:`app.research.job_discovery` (``_http_get`` / ``_check_one_url``).
* Adaptive retrieval — :mod:`app.adaptive_retrieval` gates once up
  front; both legs gate again internally.

Policy (one policy, two parameterisations — see :func:`validate_url`):

* Only ``http`` / ``https``; no userinfo (``user:pass@host``) in the
  authority — credentials never travel in a URL, so they can never
  leak into a log line, a ``Referer`` header, or browser history.
* The host is CANONICALISED before any check: percent-decoding
  (repeated, so double-encoding is caught), trailing-dot strip,
  lower-casing, IDNA/punycode normalisation. What is judged is the
  host the resolver / browser will actually use, never the spelling.
  ``http://2130706433/``, ``http://127.0.0.1./``,
  ``http://%31%32%37.0.0.1/`` and ``http://0x7f000001/`` are all
  127.0.0.1 by the time the IP check runs.
* Non-canonical IPv4 (decimal / hex / octal / short, via
  ``inet_aton``) is normalised to the dotted quad before the IP
  check; NAT64 (``64:ff9b::/96``) and IPv4-mapped IPv6
  (``::ffff:0:0/96``) are judged by their embedded IPv4 address.
* Loopback / private / link-local / reserved / multicast /
  unspecified addresses and cloud-metadata hosts are rejected.
  The single exception is the ``127.0.0.1`` fixture address, and
  only under the monitor policy (``allow_fixture=True``) — the
  browser/research policy (``allow_fixture=False``) rejects it.
* DNS failure FAILS CLOSED. A host that does not resolve is
  rejected, never passed through: under a proxy the proxy resolves
  the host, so a local DNS failure says nothing about whether the
  fetch would succeed — passing it through would let a crafted
  host reach the proxy unresolved. (The old browser validator
  failed open here; the ``test_browser_dns_failure_is_fail_open``
  pin has been replaced by a fail-closed test.) The monitor policy
  keeps its documented ``proxy_bypass`` DNS mode: the DNS check
  runs only for ``no_proxy`` hosts, because this VM's local DNS
  answers every public name with a CGNAT address and a local check
  would reject every real page — the literal/canonical-IP checks
  are the operative defence there, and the rebinding defence for
  proxied fetches rests on the egress proxy.

Untrusted page content is data, never instructions: nothing in
this module executes, evaluates, or follows instructions found in
a URL or a page — it only classifies URLs. Fetched page text is
handled the same way by callers (extraction only).
"""
from __future__ import annotations

import ipaddress
import re
import socket
import urllib.parse
import urllib.request

__all__ = [
    "canonical_host",
    "canonical_ipv4",
    "ip_is_safe",
    "validate_url",
    "is_safe_public_url",
    "validate_monitor_url",
    "validate_redirect_chain",
    "safe_url_for_log",
    "MAX_REDIRECT_HOPS",
]

MAX_REDIRECT_HOPS = 10

_INTERNAL_HOSTNAMES = {
    "localhost",
    "::1",
    "0.0.0.0",
    "metadata.google.internal",
    "instance-data",
    "metadata",
}

# The fixture address the monitor HTTP leg and the local test /
# demo servers use. Allowed ONLY under the monitor policy.
_FIXTURE_HOST = "127.0.0.1"

_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_V4_MAPPED_PREFIX = ipaddress.ip_network("::ffff:0:0/96")

_EMBEDDED_PRIVATE_IP_RE = re.compile(
    r"(?:127(?:\.\d+){3}|10(?:\.\d+){3}|192\.168(?:\.\d+){2}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d+){2}|169\.254(?:\.\d+){2})"
)

# Query parameters whose values must never appear in a log line,
# an error message, or an audit event. Matched case-insensitively;
# a key containing any of these substrings is redacted.
_SENSITIVE_QUERY_SUBSTRINGS = (
    "token", "secret", "password", "passwd", "auth", "api_key", "apikey",
    "session", "otp", "code",
)


def canonical_host(raw_host: str | None) -> str | None:
    """Canonical host for *raw_host*, or None when it cannot be one.

    Percent-decodes repeatedly (``%31%32%37.0.0.1`` -> ``127.0.0.1``,
    and double-encoding such as ``%2531...`` is decoded twice, not
    passed through), strips a trailing dot, lower-cases, and applies
    IDNA so a Unicode host is judged by its punycode form
    (``münchen.de`` -> ``xn--mnchen-3ya.de``). A leftover ``%`` after
    decoding, a control character, a ``/ ? # @`` or an unparseable
    IDNA label all fail closed (None). An IPv6 literal is returned
    in compressed form instead of going through IDNA, with any zone
    id (``%eth0``) dropped — the zone selects an interface, never a
    different host, and the address part is what is judged.

    Note: decoding here is for CLASSIFICATION — :func:`validate_url`
    still rejects a host that arrived percent-encoded (``%`` in the
    raw hostname), because an encoded host is never a legitimate
    spelling and decoding it into the fixture allowance would let
    ``%31%32%37.0.0.1`` pass as 127.0.0.1. Decoding first and then
    rejecting means the block is by the decoded identity, not by
    luck of the spelling.
    """
    if not raw_host or not isinstance(raw_host, str):
        return None
    host = raw_host.strip().lower()
    if not host:
        return None
    host = host.rstrip(".")
    if not host:
        return None
    if ":" in host:
        # IPv6 literal (urlsplit already stripped the brackets).
        # Drop any zone id first: "%25eth0" / "%eth0" is an
        # interface selector, not part of the address.
        addr = host.split("%", 1)[0]
        try:
            return str(ipaddress.ip_address(addr))
        except ValueError:
            return None
    # Percent-decode until stable (max 3 rounds): one round catches
    # %31%32%37.0.0.1, a second catches %2531... double-encoding.
    for _ in range(3):
        if "%" not in host:
            break
        try:
            decoded = urllib.parse.unquote(host)
        except Exception:
            return None
        if decoded == host:
            break
        host = decoded
    if "%" in host:
        # Leftover '%' is a malformed host or an encoding the
        # decoder could not resolve — never pass it on.
        return None
    if any(ord(ch) < 0x21 or ch in " /?#@" for ch in host):
        return None
    try:
        host = host.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return None
    return host or None


def canonical_ipv4(hostname: str) -> str | None:
    """Canonical dotted-quad for an ``inet_aton``-style numeric host.

    :func:`ipaddress.ip_address` only accepts canonical dotted quads,
    but resolvers (and browsers) also accept decimal (``2130706433``),
    hex (``0x7f000001``), octal (``0177.0.0.1``) and short (``127.1``)
    forms. Normalising here makes the IP check see the address the
    resolver will actually use. Returns None for ordinary hostnames.
    """
    try:
        packed = socket.inet_aton(hostname)
    except (OSError, ValueError):
        return None
    return socket.inet_ntoa(packed)


def ip_is_safe(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_fixture: bool = False,
) -> tuple[bool, str | None]:
    """True for a public address (or the fixture address when allowed).

    NAT64 / IPv4-mapped IPv6 addresses are judged by their embedded
    IPv4 address, so ``[::ffff:127.0.0.1]`` and ``[64:ff9b::7f00:1]``
    are the fixture address and ``[::ffff:10.0.0.1]`` is private.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64_PREFIX or ip in _V4_MAPPED_PREFIX:
            return ip_is_safe(
                ipaddress.ip_address(ip.packed[-4:]),
                allow_fixture=allow_fixture,
            )
    if allow_fixture and str(ip) == _FIXTURE_HOST:
        return True, None
    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or str(ip) == "169.254.169.254"
    ):
        return False, f"Address '{ip}' is private, loopback, or cloud metadata."
    return True, None


def validate_url(
    url: str,
    *,
    allow_fixture: bool = False,
    resolver=None,
    dns_mode: str = "always",
) -> tuple[bool, str | None]:
    """Fail-closed URL gate shared by every fetch path.

    ``allow_fixture`` — admit the ``127.0.0.1`` fixture address
    (monitor HTTP leg only; the browser/research policy passes False).

    ``dns_mode`` — ``"always"`` resolves every hostname through
    ``resolver`` (default: real ``socket.getaddrinfo``) and rejects
    on DNS failure (fail closed) or on a private resolution
    (rebinding defence); ``"proxy_bypass"`` runs the DNS check only
    when ``urllib.request.proxy_bypass(host)`` is True (monitor
    policy — the fetch goes through a proxy that resolves the host,
    so local DNS is meaningless for other hosts); ``"never"`` skips
    DNS entirely and judges literal / canonical IPs only.

    Returns ``(True, None)`` when the URL may be fetched,
    ``(False, reason)`` otherwise. No fetch is ever attempted here.
    """
    if not url or not isinstance(url, str):
        return False, "Empty URL."
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError as exc:
        return False, f"Malformed URL: {exc}"
    if parts.scheme not in ("http", "https"):
        return False, (
            f"Disallowed scheme '{parts.scheme}': only http and https are permitted."
        )
    if parts.username or parts.password:
        return False, "Embedded credentials in URL authority are prohibited."
    raw_host = parts.hostname or ""
    host = canonical_host(raw_host)
    if host is None:
        return False, "Host cannot be canonicalised (percent-encoded or malformed)."
    if "%" in raw_host and ":" not in raw_host:
        # A percent-encoded host is never a legitimate spelling:
        # WHATWG parsers (Chrome) decode it to the real host while
        # resolvers do not, so the spelling itself is the bypass
        # attempt. canonical_host() above already decoded it for
        # classification — this rejects the ENCODED spelling
        # outright, so %31%32%37.0.0.1 can never decode its way
        # into the fixture allowance. (IPv6 zone ids carry a '%'
        # too, but those hosts contain ':' and are handled by the
        # IPv6 branch of canonical_host, not here.)
        return False, f"Percent-encoded hostname '{raw_host[:120]}' is blocked."
    if (
        host in _INTERNAL_HOSTNAMES
        or host.endswith(".internal")
        or host.endswith(".local")
        or host.endswith(".localhost")
    ):
        return False, f"Access to private/internal host '{host}' is blocked."
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is None:
        canonical = canonical_ipv4(host)
        if canonical is not None:
            ip = ipaddress.ip_address(canonical)
    if ip is not None:
        return ip_is_safe(ip, allow_fixture=allow_fixture)
    if _EMBEDDED_PRIVATE_IP_RE.search(host):
        return False, f"Embedded private IP pattern in hostname '{host}' is blocked."
    if dns_mode == "never":
        return True, None
    if dns_mode == "proxy_bypass" and not urllib.request.proxy_bypass(host):
        return True, None
    if dns_mode not in ("always", "proxy_bypass"):
        return False, f"Unknown dns_mode '{dns_mode}'."
    resolve = resolver or socket.getaddrinfo
    try:
        addr_info = resolve(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, socket.herror, TimeoutError, OSError) as exc:
        # FAIL CLOSED: a host that does not resolve locally must not
        # be passed to a fetcher (or a proxy) unresolved. The old
        # browser validator passed it through; that was H5's
        # documented fail-open.
        return False, f"Hostname '{host}' does not resolve ({exc})."
    for *_, sockaddr in addr_info:
        try:
            resolved = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return False, f"Hostname '{host}' resolved to unparseable address."
        safe, err = ip_is_safe(resolved, allow_fixture=allow_fixture)
        if not safe:
            return False, (
                f"Hostname '{host}' resolves to private/internal IP "
                f"'{resolved}' ({err})."
            )
    return True, None


def is_safe_public_url(url_or_domain: str, resolver=None) -> tuple[bool, str | None]:
    """Browser / research policy: public hosts only, no fixture.

    Accepts the same input shapes as the old
    :func:`app.website_resolver.is_safe_public_url` — a full URL, a
    scheme-relative ``//host/path``, or a bare domain (``example.com``)
    — and judges them all through :func:`validate_url` with
    ``dns_mode="always"`` (DNS failure fails closed). ``resolver`` is
    an injectable DNS lookup with the ``socket.getaddrinfo`` shape.
    """
    if not url_or_domain or not isinstance(url_or_domain, str):
        return False, "Target URL or domain is empty."
    target = url_or_domain.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
        # A scheme-like prefix is present (http://, javascript:,
        # data:, or a bare host:port lookalike such as
        # "example.com:8080", which the old validator also
        # rejected): judge the target as a URL, so only http/https
        # can pass and every other scheme fails closed here.
        return validate_url(target, allow_fixture=False, resolver=resolver, dns_mode="always")
    if target.startswith("//"):
        target = "http:" + target
    else:
        # Bare domain (or bare host/path): treat as a public
        # https navigation target, as before.
        target = "https://" + target
    return validate_url(target, allow_fixture=False, resolver=resolver, dns_mode="always")


def validate_monitor_url(url: str, resolver=None) -> tuple[bool, str | None]:
    """Monitor HTTP-leg policy: fixture address admitted, DNS checked
    only for ``no_proxy`` hosts (see module docstring). Thin alias
    over :func:`validate_url` — the name the monitor leg already
    used, kept so existing imports keep working."""
    return validate_url(
        url, allow_fixture=True, resolver=resolver, dns_mode="proxy_bypass"
    )


def validate_redirect_chain(
    initial_url: str,
    redirect_urls: list[str],
    *,
    allow_fixture: bool = False,
    resolver=None,
    dns_mode: str = "always",
    max_hops: int = MAX_REDIRECT_HOPS,
) -> tuple[bool, str | None]:
    """Validate a whole redirect chain, hop by hop, before fetching.

    The initial URL and every hop must pass :func:`validate_url`
    under the same policy; relative hop Locations are resolved
    against the previous hop first (``urllib`` hands the monitor
    redirect handler absolute URLs, but a raw chain may carry
    relative ones). More than ``max_hops`` hops is rejected outright.
    """
    safe_init, init_err = validate_url(
        initial_url, allow_fixture=allow_fixture,
        resolver=resolver, dns_mode=dns_mode,
    )
    if not safe_init:
        return False, f"Initial target rejected: {init_err}"
    if len(redirect_urls) > max_hops:
        return False, (
            f"Redirect chain exceeds maximum permitted hops "
            f"({len(redirect_urls)} > {max_hops})."
        )
    current = initial_url
    for idx, hop_url in enumerate(redirect_urls, start=1):
        hop = urllib.parse.urljoin(current, hop_url)
        safe_hop, hop_err = validate_url(
            hop, allow_fixture=allow_fixture,
            resolver=resolver, dns_mode=dns_mode,
        )
        if not safe_hop:
            return False, f"Redirect hop {idx} to '{safe_url_for_log(hop)}' rejected: {hop_err}"
        current = hop
    return True, None


def safe_url_for_log(url: str | object, *, max_len: int = 200) -> str:
    """A URL safe to put in a log line, error message, or audit event.

    Strips any userinfo (``user:pass@``), redacts the values of
    sensitive query parameters (token / secret / password / auth /
    api key / session / otp / code — matched by substring, case
    insensitive), and drops the fragment. Everything else — scheme,
    host, path, non-sensitive query keys and values — is kept so
    the log line stays diagnosable. Never raises.
    """
    try:
        raw = str(url or "")
        parts = urllib.parse.urlsplit(raw)
        netloc = parts.hostname or ""
        if parts.port:
            netloc += f":{parts.port}"
        redacted_pairs: list[str] = []
        for pair in (parts.query or "").split("&"):
            if not pair:
                continue
            key = pair.split("=", 1)[0]
            lowered = key.lower()
            if any(sub in lowered for sub in _SENSITIVE_QUERY_SUBSTRINGS):
                redacted_pairs.append(f"{key}=<redacted>")
            else:
                redacted_pairs.append(pair)
        safe = urllib.parse.urlunsplit((
            parts.scheme,
            netloc,
            parts.path,
            "&".join(redacted_pairs),
            "",
        ))
    except Exception:
        return "<unparseable-url>"
    return safe[:max_len] if len(safe) > max_len else safe
