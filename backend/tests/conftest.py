"""Shared test harness for the backend suite.

Local auth (Task 1): every ``/api/*`` route requires a bearer token.
The suite therefore runs as the authenticated local operator by
default:

* ``PRIVAGENT_LOCAL_TOKEN`` is pinned to a fixed test value here, set
  before any test module imports ``app`` (pytest loads this conftest
  first). Tests must never depend on an ambient token.
* An autouse fixture patches ``TestClient.request`` so requests to
  ``/api/*`` paths automatically carry that token when the caller did
  not supply an ``Authorization`` header. This keeps the 40+ existing
  call sites (which test endpoint behaviour, not auth) unchanged and
  exercising the real, authenticated production path.
* Tests that verify auth itself (``test_auth.py``) use the
  ``disable_auto_auth`` fixture, which turns the injection off for
  that test so "no token" really means no token.

New tests that want to be explicit can use ``AUTH_HEADERS`` or the
``authed_client`` fixture instead of relying on the injection.
"""
from __future__ import annotations

import os
import socket
from pathlib import Path
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from app.website_resolver import WebsiteResolver

# Fixed token for the whole suite. Set unconditionally: tests must be
# deterministic and must never pick up an operator's real token.
TEST_TOKEN = "test-local-token"
os.environ["PRIVAGENT_LOCAL_TOKEN"] = TEST_TOKEN

# C2: the suite runs with no real LLM keys, so the planner provider for
# almost every test is the mock — and it must be an EXPLICIT choice, not
# the old silent default. Setting NAVIGATOR_PROVIDER=mock here (before
# any ``app`` import, so config.py computes PROVIDER_EXPLICIT_MOCK=True)
# opts the whole suite into mock deliberately; a test that needs the
# no-provider failure instead monkeypatches
# ``app.config.PROVIDER_EXPLICIT_MOCK`` to False. Production (no such
# env var) now raises ProviderUnavailable instead of silently mocking.
os.environ["NAVIGATOR_PROVIDER"] = "mock"
# PRIVAGENT_PLANNER is the operator-facing alias for NAVIGATOR_PROVIDER
# and wins when set — pin it too, or a .env could flip the provider
# through the alias alone.
os.environ["PRIVAGENT_PLANNER"] = "mock"

# S5-F08: pin the rest of the suite's invariants BEFORE any ``app``
# import, so a production backend/.env can never clobber them at
# import time (config.py loads .env with override=False, i.e. the
# environment wins — these pins ARE the test environment).
# Step / recall caps: the defaults the suite asserts on.
os.environ["PRIVAGENT_MAX_STEPS"] = "50"
os.environ["MAX_STEPS"] = "50"
os.environ["PRIVAGENT_MAX_LONG_STEPS"] = "100"
os.environ["PRIVAGENT_COMPACTION_EVERY_STEPS"] = "25"
os.environ["PRIVAGENT_MEMORY_RECALL_FACTS"] = "5"
os.environ["PRIVAGENT_MEMORY_RECALL_SKILLS"] = "2"
os.environ["PRIVAGENT_MEMORY_RECALL_MAX_CHARS"] = "800"
# DB path: the pytest test DB (the same path db.get_default_db_path()
# returns under pytest when the var is unset) — a .env must never
# redirect the suite at a production or otherwise wrong database.
TEST_DB_PATH = str(
    Path(__file__).resolve().parents[1] / "data" / "test_privagent.db"
)
os.environ["PRIVAGENT_DB_PATH"] = TEST_DB_PATH
# LLM keys: the suite runs with no real keys — blank them so a .env
# (or ambient shell) can never load a real-looking key into the suite.
for _key_var in (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "ANTSEED_API_KEY",
    "DEEPAI_GATEWAY_KEY",
    "CUSTOM_FALLBACK_API_KEY",
):
    os.environ[_key_var] = ""

AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}


def stub_dns_resolver(hostname, *args, **kwargs):
    """DNS stub for discovery tests: every hostname resolves to a public IP.

    This sandbox VM's DNS returns 198.18.0.0/15 (RFC 2544 benchmarking
    range) for every hostname, which ``is_safe_public_url`` correctly
    rejects as non-public — so discovery returns 0 candidates here.
    The stub makes discovery testable in this environment without
    weakening the production SSRF check: the default resolver is still
    real ``socket.getaddrinfo``. The rebinding defense stays testable
    too (see ``rebinding_dns_resolver``).
    """
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def rebinding_dns_resolver(hostname, *args, **kwargs):
    """DNS stub that simulates a rebinding attack: every hostname resolves to loopback."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]


# A WebsiteResolver wired to the stub DNS, for discovery tests that
# must run in this sandbox. Use it instead of the global
# ``website_resolver`` singleton in tests that call
# ``discover_websites_for_task`` / ``discover_candidate_sources``.
sandbox_website_resolver = WebsiteResolver(resolver=stub_dns_resolver)


@pytest.fixture
def sandbox_resolver():
    """A WebsiteResolver wired to stub DNS (see stub_dns_resolver).

    Request this fixture in any test that calls
    ``discover_websites_for_task`` — the global ``website_resolver``
    uses real DNS, which this sandbox answers with non-public IPs.
    """
    return WebsiteResolver(resolver=stub_dns_resolver)

from app.main import app  # noqa: E402  (env token must be set first)

# S5-F08: re-assert the pins AFTER the app import. config.py reads
# several of these once at import, and auth/db read the environment
# at call time — so force the pinned values back onto both
# os.environ and the config module attributes. A stray .env loaded by
# any later import cannot flip the suite to a real provider, a
# different auth token, different caps, or a different database.
os.environ["PRIVAGENT_LOCAL_TOKEN"] = TEST_TOKEN
os.environ["NAVIGATOR_PROVIDER"] = "mock"
os.environ["PRIVAGENT_PLANNER"] = "mock"
os.environ["PRIVAGENT_DB_PATH"] = TEST_DB_PATH
os.environ["PRIVAGENT_MAX_STEPS"] = "50"
os.environ["MAX_STEPS"] = "50"
os.environ["PRIVAGENT_MAX_LONG_STEPS"] = "100"
os.environ["PRIVAGENT_COMPACTION_EVERY_STEPS"] = "25"
os.environ["PRIVAGENT_MEMORY_RECALL_FACTS"] = "5"
os.environ["PRIVAGENT_MEMORY_RECALL_SKILLS"] = "2"
os.environ["PRIVAGENT_MEMORY_RECALL_MAX_CHARS"] = "800"
for _key_var in (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "ANTSEED_API_KEY",
    "DEEPAI_GATEWAY_KEY",
    "CUSTOM_FALLBACK_API_KEY",
):
    os.environ[_key_var] = ""
from app import config as _config  # noqa: E402

_config.PROVIDER = "mock"
_config.PROVIDER_EXPLICIT_MOCK = True
_config.MAX_STEPS = 50
_config.MAX_LONG_STEPS = 100
_config.COMPACTION_EVERY_STEPS = 25
_config.MEMORY_RECALL_FACTS = 5
_config.MEMORY_RECALL_SKILLS = 2
_config.MEMORY_RECALL_MAX_CHARS = 800


@pytest.fixture
def authed_client():
    """A TestClient that always sends the local operator token."""
    with TestClient(app) as client:
        yield client

# Read at request time (not fixture-setup time) so the
# ``disable_auto_auth`` fixture works regardless of fixture order.
_AUTO_AUTH = {"enabled": True}


@pytest.fixture
def disable_auto_auth(monkeypatch):
    """Turn off automatic auth injection for one test.

    Use in tests that must observe unauthenticated behaviour
    (missing/wrong token -> 401).
    """
    monkeypatch.setitem(_AUTO_AUTH, "enabled", False)
    yield


@pytest.fixture
def authed_client():
    """A TestClient that always sends the local operator token."""
    with TestClient(app) as client:
        yield client


def _is_api_path(url) -> bool:
    try:
        path = urlparse(str(url)).path
    except Exception:
        return False
    return path.startswith("/api/")


@pytest.fixture(autouse=True)
def _inject_local_auth(monkeypatch):
    """Authenticate TestClient requests to /api/* as the local operator.

    Only injects when the caller supplied no Authorization header, and
    only for /api/* paths. Health checks, websockets, and explicitly
    authenticated calls are untouched.
    """
    from starlette.testclient import TestClient as StarletteTestClient

    original_request = StarletteTestClient.request

    def request_with_auth(self, method, url, **kwargs):
        if _AUTO_AUTH["enabled"] and _is_api_path(url):
            headers = kwargs.get("headers")
            if headers is None:
                kwargs["headers"] = dict(AUTH_HEADERS)
            elif isinstance(headers, dict) and not any(
                k.lower() == "authorization" for k in headers
            ):
                kwargs["headers"] = {**headers, **AUTH_HEADERS}
        return original_request(self, method, url, **kwargs)

    monkeypatch.setattr(StarletteTestClient, "request", request_with_auth)
    yield
