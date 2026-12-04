"""Phase 2 item 2.16 (P2-23 / S4-02/04/03): connector health.

- The expected account email is stored at first connect; a live
  profile reporting a DIFFERENT address returns account_mismatch —
  the mission's account_email is never silently overwritten and the
  sync cursor is not reset.
- _gmail_search_answer / _gmail_list_answer fetch format="full" for
  the small returned set and parse the body locally, so deadlines in
  bodies are visible (not just snippets).
- A refresh transport failure is distinguished from a dead token:
  refresh_access_token raises RefreshTransportError, and
  verify_connection reports status "unknown" instead of "reconnect".
"""
from __future__ import annotations

import base64

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db
from app.connector_runner import _gmail_list_answer, _gmail_search_answer
from app.connectors.oauth import OAuthManager
from app.main import app
from conftest import AUTH_HEADERS


@pytest.fixture
def email_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / "email_216_test.db")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", db_file)
    db.init_db(db_file)
    return db_file


# ---------------------------------------------------------------------------
# Full-format fetch with local body parsing
# ---------------------------------------------------------------------------

def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


class _FakeGmail:
    """Stub with exactly list_messages + get_message; records formats."""

    def __init__(self, bodies: dict[str, str], snippets: dict[str, str] | None = None):
        self._bodies = bodies
        self._snippets = snippets or {}
        self.formats: list[str] = []

    def list_messages(self, query="", limit=50, page_token=None):
        return {"messages": [{"id": mid, "threadId": f"t-{mid}"} for mid in self._bodies]}

    def get_message(self, message_id, format="full"):
        self.formats.append(format)
        body = self._bodies.get(message_id, "")
        parts = []
        if body:
            parts = [{"mimeType": "text/plain", "body": {"data": _b64(body)}}]
        return {
            "id": message_id,
            "snippet": self._snippets.get(message_id, ""),
            "payload": {
                "headers": [
                    {"name": "From", "value": "hr@example.com"},
                    {"name": "Subject", "value": "Interview invite"},
                ],
                "parts": parts,
            },
        }


def test_216_search_answer_fetches_full_and_shows_body():
    conn = _FakeGmail({
        "m1": "Interview on Friday, 5 December at 10am. Bring your resume and portfolio.",
        "m2": "Your offer letter is attached. Please sign by Monday.",
    })
    answer = _gmail_search_answer(conn, "interview", limit=10)
    assert conn.formats == ["full", "full"], "the small set must be fetched format=full"
    assert "Interview on Friday, 5 December" in answer
    assert "Your offer letter is attached" in answer


def test_216_list_answer_fetches_full_and_shows_body():
    conn = _FakeGmail({"m1": "Assignment due 5 December: build the Zoho task board."})
    answer = _gmail_list_answer(conn, limit=10)
    assert conn.formats == ["full"]
    assert "Assignment due 5 December" in answer


def test_216_body_empty_falls_back_to_snippet():
    conn = _FakeGmail({"m1": ""}, snippets={"m1": "Only a snippet here"})
    answer = _gmail_search_answer(conn, "x", limit=10)
    assert "Only a snippet here" in answer


# ---------------------------------------------------------------------------
# Account mismatch: force_sync_tick
# ---------------------------------------------------------------------------

class _FakeOAuthManager:
    def __init__(self, profile_email: str | None):
        self._profile_email = profile_email

    def connector(self, key):
        from types import SimpleNamespace
        return SimpleNamespace(
            configured=self._profile_email is not None,
            get_profile=lambda: {"emailAddress": self._profile_email},
        )


def _make_mission(email: str):
    return db.create_email_mission(
        account_email=email, provider="gmail", frequency_seconds=300)


@pytest.mark.asyncio
async def test_216_sync_mismatch_reported_not_overwritten(email_db, monkeypatch):
    import app.connectors.oauth as oauth_module
    import app.email_api as email_api_module

    mission = _make_mission("expected@example.com")
    db.update_email_mission(mission["id"], {"sync_cursor": "cursor-123"})
    monkeypatch.setattr(oauth_module, "oauth_manager",
                        _FakeOAuthManager("other@example.com"))
    tick_calls: list[str] = []

    async def _fake_tick(mission_id, db_path=None):
        tick_calls.append(mission_id)
        return {"status": "ok"}

    monkeypatch.setattr(email_api_module, "run_email_mission_tick", _fake_tick)
    result = await email_api_module.force_sync_tick(mission["id"])
    assert result["error"] == "account_mismatch"
    assert result["expected_account"] == "expected@example.com"
    assert result["actual_account"] == "other@example.com"
    assert tick_calls == [], "a mismatched account must not run a tick"
    after = db.get_email_mission(mission["id"])
    assert after["account_email"] == "expected@example.com", "never silently overwrite"
    assert after["sync_cursor"] == "cursor-123", "sync cursor must survive a mismatch"


@pytest.mark.asyncio
async def test_216_sync_matching_account_runs_tick(email_db, monkeypatch):
    import app.connectors.oauth as oauth_module
    import app.email_api as email_api_module

    mission = _make_mission("expected@example.com")
    monkeypatch.setattr(oauth_module, "oauth_manager",
                        _FakeOAuthManager("Expected@Example.com"))
    tick_calls: list[str] = []

    async def _fake_tick(mission_id, db_path=None):
        tick_calls.append(mission_id)
        return {"status": "ok"}

    monkeypatch.setattr(email_api_module, "run_email_mission_tick", _fake_tick)
    result = await email_api_module.force_sync_tick(mission["id"])
    assert result == {"status": "ok"}
    assert tick_calls == [mission["id"]]


# ---------------------------------------------------------------------------
# Account mismatch: configure endpoint
# ---------------------------------------------------------------------------

def test_216_configure_mismatch_reported_and_mission_untouched(email_db, monkeypatch):
    import app.connectors.oauth as oauth_module
    import app.email_intelligence.sync_engine as sync_engine

    mission = _make_mission("expected@example.com")
    db.update_email_mission(mission["id"], {"sync_cursor": "cursor-123"})

    class _FakeManager:
        def set_tokens(self, provider, access_token=None, refresh_token=None):
            pass

        def set_credentials(self, provider, client_id, client_secret):
            pass

        def connector(self, key):
            from types import SimpleNamespace
            return SimpleNamespace(
                configured=True,
                get_profile=lambda: {"emailAddress": "other@example.com"},
            )

        def status(self):
            return [{"provider": "google", "configured": True, "connected": True,
                     "account": "other@example.com", "error": None,
                     "client_configured": False}]

    monkeypatch.setattr(oauth_module, "oauth_manager", _FakeManager())
    tick_calls: list[str] = []

    async def _fake_tick(mission_id, db_path=None):
        tick_calls.append(mission_id)
        return {"status": "ok"}

    monkeypatch.setattr(sync_engine, "run_email_mission_tick", _fake_tick)
    with TestClient(app) as client:
        resp = client.post("/api/connectors/google/configure", headers=AUTH_HEADERS,
                           json={"accessToken": "tok", "refreshToken": "ref"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["account_mismatch"] == {
        "expected_account": "expected@example.com",
        "actual_account": "other@example.com",
    }
    assert tick_calls == [], "no tick for a mismatched account"
    after = db.get_email_mission(mission["id"])
    assert after["account_email"] == "expected@example.com"
    assert after["sync_cursor"] == "cursor-123"


# ---------------------------------------------------------------------------
# Refresh transport error vs dead token
# ---------------------------------------------------------------------------

def _refresh_manager(handler):
    return OAuthManager(client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_216_refresh_transport_error_raises_not_none():
    # NOTE: resolve the exception class from the module at call time,
    # not at import time — test_ambient_proxy_env reloads
    # app.connectors.oauth in place, which rebinds the class; an
    # import-time reference would be the pre-reload class object and
    # pytest.raises would never match in the full suite.
    import app.connectors.oauth as oauth_module

    def _down(request):
        raise httpx.ConnectError("token endpoint down", request=request)

    manager = _refresh_manager(_down)
    try:
        manager.set_tokens("google", access_token="dead-access", refresh_token="dead-refresh")
        with pytest.raises(oauth_module.RefreshTransportError):
            manager.refresh_access_token("google")
    finally:
        manager.disconnect("google")


def test_216_refresh_dead_token_returns_none():
    def _invalid_grant(request):
        return httpx.Response(400, json={"error": "invalid_grant"})

    manager = _refresh_manager(_invalid_grant)
    try:
        manager.set_tokens("google", access_token="dead-access", refresh_token="dead-refresh")
        assert manager.refresh_access_token("google") is None
    finally:
        manager.disconnect("google")


def test_216_verify_transport_error_reports_unknown_not_reconnect():
    def _down(request):
        raise httpx.ConnectError("token endpoint down", request=request)

    manager = _refresh_manager(_down)
    try:
        manager.set_tokens("google", refresh_token="dead-refresh")
        result = manager.verify_connection("google", force_check=True)
        assert result["connected"] is False
        assert result["status"] == "unknown"
        assert "unknown" in (result["error"] or "").lower()
        assert "reconnect" not in (result["error"] or "").lower()
    finally:
        manager.disconnect("google")
