"""C3 (websocket auth bypass) + H3 (OAuth redirect locked to :8000)
+ H4 ("Connected" badge lies on a dead token).

Fixture tests (TestClient / httpx MockTransport) — no live network,
no real Gmail account. The extension-still-connects check is the
C3 valid-token websocket test plus the extension vitest in
extension/tests/wsAuthPairing.test.ts (fake WebSocket + chrome stubs).
"""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.connectors.oauth import OAuthManager, _redirect_origin, _validate_redirect_origin
from app.main import app
from conftest import TEST_TOKEN

ALLOWED_ORIGIN = {"Origin": "http://localhost:5173"}
EXT_ORIGIN = {"Origin": "chrome-extension://abcdefghijklmnop"}
EVIL_ORIGIN = {"Origin": "https://evil.example"}


def _ws_connect(client, path, headers=None, params="", subprotocols=None):
    # Copy the headers: TestClient.websocket_connect MUTATES the dict
    # passed in (headers.setdefault("sec-websocket-protocol", ...)),
    # so sharing a module-level dict (ALLOWED_ORIGIN / EXT_ORIGIN)
    # across tests would pin the FIRST test's subprotocols onto every
    # later connect — a bad-token test would poison every valid-token
    # connect after it with a stale "wrong-token" protocol.
    return client.websocket_connect(
        path + params, headers=dict(headers or {}), subprotocols=subprotocols
    )


# ---------------------------------------------------------------------------
# C3 — token required unconditionally on both websocket endpoints
# ---------------------------------------------------------------------------

def test_c3_ws_extension_no_token_allowed_origin_closes_1008():
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with _ws_connect(client, "/ws/extension", ALLOWED_ORIGIN):
                pass
        assert exc.value.code == 1008


def test_c3_ws_client_no_token_allowed_origin_closes_1008():
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with _ws_connect(client, "/ws/client", ALLOWED_ORIGIN):
                pass
        assert exc.value.code == 1008


def test_c3_ws_no_token_no_origin_closes_1008():
    # Extension service workers may connect without an Origin header;
    # that used to be the pairing loophole. No token still means 1008.
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with _ws_connect(client, "/ws/extension", {}):
                pass
        assert exc.value.code == 1008


def test_c3_ws_bad_token_allowed_origin_closes_1008():
    # L1: the bad token travels as a subprotocol value now, not ?token=.
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with _ws_connect(
                client, "/ws/extension", ALLOWED_ORIGIN,
                subprotocols=["privagent.v1", "wrong-token"],
            ):
                pass
        assert exc.value.code == 1008


def test_c3_ws_valid_token_allowed_origin_connects():
    # The legitimate extension / web UI path (L1): the token travels
    # as a Sec-WebSocket-Protocol value offered after the fixed
    # "privagent.v1" marker -- never in the URL -- + allow-listed Origin.
    with TestClient(app) as client:
        with _ws_connect(
            client, "/ws/extension", EXT_ORIGIN,
            subprotocols=["privagent.v1", TEST_TOKEN],
        ) as ws:
            ws.send_json({"type": "HELLO", "profile": {}})
        with _ws_connect(
            client, "/ws/client", ALLOWED_ORIGIN,
            subprotocols=["privagent.v1", TEST_TOKEN],
        ):
            pass


def test_l1_ws_query_token_is_rejected():
    # L1: ?token= no longer authenticates a websocket -- it exists
    # only for artifact GETs. A query-token socket must close 1008
    # exactly like a missing token.
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with _ws_connect(
                client, "/ws/extension", EXT_ORIGIN, f"?token={TEST_TOKEN}"
            ):
                pass
        assert exc.value.code == 1008


def test_c3_ws_valid_token_via_authorization_header_connects():
    with TestClient(app) as client:
        headers = {**ALLOWED_ORIGIN, "Authorization": f"Bearer {TEST_TOKEN}"}
        with _ws_connect(client, "/ws/client", headers):
            pass


def test_c3_ws_valid_token_via_subprotocol_connects():
    with TestClient(app) as client:
        headers = {**ALLOWED_ORIGIN, "Sec-WebSocket-Protocol": TEST_TOKEN}
        with _ws_connect(client, "/ws/client", headers):
            pass


def test_c3_ws_valid_token_disallowed_origin_still_rejected():
    # Origin stays an additional check: a valid token must not rescue
    # a cross-site Origin.
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with _ws_connect(
                client, "/ws/client", EVIL_ORIGIN,
                subprotocols=["privagent.v1", TEST_TOKEN],
            ):
                pass
        assert exc.value.code == 1008


# ---------------------------------------------------------------------------
# H3 — OAuth redirect origin follows the running backend
# ---------------------------------------------------------------------------

def test_h3_redirect_env_origin_8001(monkeypatch):
    monkeypatch.setenv("PRIVAGENT_OAUTH_REDIRECT_ORIGIN", "http://localhost:8001")
    monkeypatch.delenv("PRIVAGENT_PORT", raising=False)
    manager = OAuthManager(client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})) ))
    assert manager._redirect("google") == "http://localhost:8001/api/connectors/google/callback"


def test_h3_redirect_port_env_8001(monkeypatch):
    monkeypatch.delenv("PRIVAGENT_OAUTH_REDIRECT_ORIGIN", raising=False)
    monkeypatch.setenv("PRIVAGENT_PORT", "8001")
    assert _redirect_origin() == "http://localhost:8001"


def test_h3_redirect_defaults_to_8000(monkeypatch):
    monkeypatch.delenv("PRIVAGENT_OAUTH_REDIRECT_ORIGIN", raising=False)
    monkeypatch.delenv("PRIVAGENT_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    assert _redirect_origin() == "http://localhost:8000"


def test_h3_redirect_rejects_non_loopback(monkeypatch):
    monkeypatch.setenv("PRIVAGENT_OAUTH_REDIRECT_ORIGIN", "https://example.com")
    with pytest.raises(ValueError):
        _redirect_origin()
    monkeypatch.setenv("PRIVAGENT_OAUTH_REDIRECT_ORIGIN", "http://192.168.1.5:8000")
    with pytest.raises(ValueError):
        _redirect_origin()


def test_h3_redirect_rejects_https_path_and_bad_port():
    for bad in (
        "https://localhost:8000",
        "http://localhost:8000/extra",
        "http://localhost:8000?x=1",
        "http://localhost:99999",
        "http://localhost:abc",
        "http://localhost:8000#frag",
    ):
        with pytest.raises(ValueError, match="OAuth redirect origin"):
            _validate_redirect_origin(bad)
    assert _validate_redirect_origin("http://127.0.0.1:8001") == "http://127.0.0.1:8001"
    assert _validate_redirect_origin("http://localhost:8001/") == "http://localhost:8001"


def test_h3_control_views_guide_urls_follow_api_base():
    # The Connectors setup guide must show the callback for the API
    # base the UI actually talks to, not a hardcoded :8000.
    src = (Path(__file__).resolve().parents[2] / "src" / "controlViews.ts").read_text(encoding="utf-8")
    assert "http://localhost:8000/api/connectors/" not in src
    for provider in ("google", "microsoft", "slack", "github"):
        assert f"API + '/api/connectors/{provider}/callback'" in src


# ---------------------------------------------------------------------------
# H4 — dead refresh token reports configured, not connected
# ---------------------------------------------------------------------------

def _google_transport(profile_status=401, token_status=400):
    def respond(request):
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(token_status, json={"error": "invalid_grant"})
        if "gmail.googleapis.com" in url:
            if profile_status == 200:
                return httpx.Response(200, json={"emailAddress": "akash@example.com"})
            return httpx.Response(profile_status, json={"error": "unauthorized"})
        raise AssertionError(f"unexpected live call to {url}")
    return httpx.MockTransport(respond)


def _dead_token_manager():
    manager = OAuthManager(client=httpx.Client(transport=_google_transport()))
    manager.set_tokens("google", access_token="dead-access", refresh_token="dead-refresh")
    return manager


def test_h3_start_requires_client_credentials(monkeypatch):
    # D3: a stored (dead) refresh token alone used to produce an
    # authorization URL with an empty client_id, which Google rejects
    # — the reconnect click then failed at Google with no local error.
    manager = _dead_token_manager()
    try:
        with pytest.raises(ValueError, match="not configured"):
            manager.start("google")
        monkeypatch.setenv("PRIVAGENT_GOOGLE_OAUTH_CLIENT_ID", "test-client")
        monkeypatch.setenv("PRIVAGENT_GOOGLE_OAUTH_CLIENT_SECRET", "test-secret")
        url = manager.start("google")
        assert "accounts.google.com" in url
        assert "client_id=test-client" in url
        assert "redirect_uri=http" in url
    finally:
        manager.disconnect("google")


def test_h4_status_reports_client_configured(monkeypatch):
    # D3: /api/connectors must tell the UI whether client credentials
    # exist, so it can offer a one-click reconnect only when start()
    # can actually succeed.
    manager = _dead_token_manager()
    try:
        google = [item for item in manager.status() if item["provider"] == "google"][0]
        assert google["configured"] is True
        assert google["connected"] is False
        assert google["client_configured"] is False
    finally:
        manager.disconnect("google")
    monkeypatch.setenv("PRIVAGENT_GOOGLE_OAUTH_CLIENT_ID", "test-client")
    monkeypatch.setenv("PRIVAGENT_GOOGLE_OAUTH_CLIENT_SECRET", "test-secret")
    manager2 = _dead_token_manager()
    try:
        google = [item for item in manager2.status() if item["provider"] == "google"][0]
        assert google["client_configured"] is True
    finally:
        manager2.disconnect("google")


def test_d3_configure_with_token_and_credentials_keeps_both(monkeypatch):
    # D3: POST /api/connectors/google/configure with a refresh token
    # AND client credentials used to store only the token and silently
    # drop the credentials — exactly what the Connectors form sends —
    # so client_configured stayed False and the one-click Reconnect
    # button never appeared. Network is stubbed at the manager's
    # httpx client: the dead refresh token must fail the refresh.
    import os

    import httpx as _httpx

    from app.connectors.oauth import oauth_manager
    from conftest import AUTH_HEADERS

    monkeypatch.setattr(
        oauth_manager._client, "post",
        lambda url, **kwargs: _httpx.Response(400, json={"error": "invalid_grant"}),
    )
    oauth_manager._verification_cache.clear()
    try:
        with TestClient(app) as client:
            resp = client.post("/api/connectors/google/configure", headers=AUTH_HEADERS, json={
                "refreshToken": "dead-refresh-for-test",
                "clientId": "d3-test-client.apps.googleusercontent.com",
                "clientSecret": "d3-test-secret",
            })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["status"]["configured"] is True
        assert body["status"]["connected"] is False
        assert body["status"]["client_configured"] is True
        # And a reconnect can now start: the credentials survived.
        with TestClient(app) as client:
            start = client.post("/api/connectors/google/start", headers=AUTH_HEADERS)
        assert start.status_code == 200, start.text
        assert "client_id=d3-test-client.apps.googleusercontent.com" in start.json()["authorizationUrl"]
    finally:
        oauth_manager.disconnect("google")
        oauth_manager._verification_cache.clear()
        for key in ("PRIVAGENT_GOOGLE_OAUTH_CLIENT_ID", "PRIVAGENT_GOOGLE_OAUTH_CLIENT_SECRET"):
            os.environ.pop(key, None)


def test_h4_dead_refresh_token_reports_configured_not_connected():
    manager = _dead_token_manager()
    try:
        assert manager.configured("google") is True
        result = manager.verify_connection("google", force_check=True)
        assert result["configured"] is True
        assert result["connected"] is False
        assert result["account"] is None
        assert "reconnect" in (result["error"] or "").lower()
        assert "token refresh failed" in (result["error"] or "").lower()
    finally:
        manager.disconnect("google")


def test_h4_dead_refresh_token_only_reports_configured_not_connected():
    # No access token at all, only a dead refresh token: the refresh
    # attempt fails and the error must still name reconnect.
    manager = OAuthManager(client=httpx.Client(transport=_google_transport()))
    try:
        manager.set_tokens("google", refresh_token="dead-refresh")
        result = manager.verify_connection("google", force_check=True)
        assert result["configured"] is True
        assert result["connected"] is False
        assert "reconnect" in (result["error"] or "").lower()
    finally:
        manager.disconnect("google")


def test_h4_dead_token_status_list_reports_not_connected():
    manager = _dead_token_manager()
    try:
        google = [item for item in manager.status() if item["provider"] == "google"][0]
        assert google["configured"] is True
        assert google["connected"] is False
        assert "reconnect" in (google["error"] or "").lower()
    finally:
        manager.disconnect("google")


def test_h4_working_token_reports_connected_with_account():
    manager = OAuthManager(client=httpx.Client(transport=_google_transport(profile_status=200)))
    try:
        manager.set_tokens("google", access_token="good-access", refresh_token="good-refresh")
        result = manager.verify_connection("google", force_check=True)
        assert result["connected"] is True
        assert result["account"] == "akash@example.com"
        assert result["error"] is None
    finally:
        manager.disconnect("google")


def test_h4_capability_state_uses_live_check_not_presence(monkeypatch):
    # capabilities.py used configured("gmail") — "gmail" is not an
    # OAuth provider, so Gmail always read False there. With the live
    # check + provider map, a working Google token shows Gmail
    # connected and a dead one shows it not connected.
    import app.connectors.oauth as oauth_module
    from app.capabilities import gather_live_capability_state

    dead = _dead_token_manager()
    try:
        monkeypatch.setattr(oauth_module, "oauth_manager", dead)
        state = gather_live_capability_state()
        assert state.connectors["gmail"] is False
        assert state.connectors["google_calendar"] is False
    finally:
        dead.disconnect("google")

    live = OAuthManager(client=httpx.Client(transport=_google_transport(profile_status=200)))
    try:
        live.set_tokens("google", access_token="good-access")
        monkeypatch.setattr(oauth_module, "oauth_manager", live)
        state = gather_live_capability_state()
        assert state.connectors["gmail"] is True
        assert state.connectors["google_calendar"] is True
        assert state.connectors["google_drive"] is True
    finally:
        live.disconnect("google")


def test_h4_privacy_endpoint_uses_live_check(monkeypatch):
    # /api/control/privacy imported `from .oauth import` — a module
    # that does not exist — so it always reported configured False.
    # With the fixed import + verify_connection, a dead token reports
    # configured True, connected False, error naming reconnect.
    import app.connectors.oauth as oauth_module

    dead = _dead_token_manager()
    monkeypatch.setattr(oauth_module, "oauth_manager", dead)
    try:
        with TestClient(app) as client:
            r = client.get("/api/control/privacy")
            assert r.status_code == 200
            google = r.json()["connectors"]["google"]
            assert google["configured"] is True
            assert google["connected"] is False
            assert "reconnect" in (google["error"] or "").lower()
    finally:
        dead.disconnect("google")
