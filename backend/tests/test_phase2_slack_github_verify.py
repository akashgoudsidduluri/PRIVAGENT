"""Phase 2 item 2.7 (P1-13 / S4-01): Slack/GitHub live verification.

The old `_compute_verify_connection` else-branch trusted token presence:
a revoked Slack/GitHub token still reported "connected". Now Slack is
live-probed via auth.test and GitHub via /user: 401/invalid -> disconnected
+ reconnect error; transport failure -> status "unknown", never "connected".

Fixture tests (httpx MockTransport) — no live network.
"""
from __future__ import annotations

import httpx

from app.connectors.oauth import OAuthManager


def _manager(handler):
    return OAuthManager(client=httpx.Client(transport=httpx.MockTransport(handler)))


def _slack_transport(mode: str):
    def respond(request):
        url = str(request.url)
        assert "slack.com/api/auth.test" in url, f"unexpected live call to {url}"
        if mode == "ok":
            return httpx.Response(200, json={"ok": True, "user": "U123", "team": "T1"})
        if mode == "invalid_auth":
            return httpx.Response(200, json={"ok": False, "error": "invalid_auth"})
        if mode == "unauthorized":
            return httpx.Response(401, json={"ok": False, "error": "invalid_auth"})
        if mode == "transport":
            raise httpx.ConnectError("boom", request=request)
        raise AssertionError(f"unknown mode {mode}")
    return respond


def _github_transport(mode: str):
    def respond(request):
        url = str(request.url)
        assert "api.github.com/user" in url, f"unexpected live call to {url}"
        if mode == "ok":
            return httpx.Response(200, json={"login": "octocat"})
        if mode == "unauthorized":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if mode == "transport":
            raise httpx.ConnectError("boom", request=request)
        raise AssertionError(f"unknown mode {mode}")
    return respond


def test_27_slack_live_probe_success_reports_connected_with_account():
    manager = _manager(_slack_transport("ok"))
    try:
        manager.set_tokens("slack", access_token="xoxb-good")
        result = manager.verify_connection("slack", force_check=True)
        assert result["connected"] is True
        assert result["account"] == "U123"
        assert result["error"] is None
        assert result["status"] == "connected"
    finally:
        manager.disconnect("slack")


def test_27_slack_401_reports_disconnected_with_reconnect_error():
    manager = _manager(_slack_transport("unauthorized"))
    try:
        manager.set_tokens("slack", access_token="xoxb-dead")
        result = manager.verify_connection("slack", force_check=True)
        assert result["connected"] is False
        assert result["account"] is None
        assert "reconnect" in (result["error"] or "").lower()
        assert result["status"] == "disconnected"
    finally:
        manager.disconnect("slack")


def test_27_slack_invalid_auth_ok_false_reports_disconnected_with_reconnect_error():
    manager = _manager(_slack_transport("invalid_auth"))
    try:
        manager.set_tokens("slack", access_token="xoxb-dead")
        result = manager.verify_connection("slack", force_check=True)
        assert result["connected"] is False
        assert "reconnect" in (result["error"] or "").lower()
    finally:
        manager.disconnect("slack")


def test_27_slack_transport_error_reports_unknown_not_connected():
    manager = _manager(_slack_transport("transport"))
    try:
        manager.set_tokens("slack", access_token="xoxb-good")
        result = manager.verify_connection("slack", force_check=True)
        assert result["connected"] is False
        assert result["status"] == "unknown"
        assert "unknown" in (result["error"] or "").lower()
        assert "reconnect" not in (result["error"] or "").lower()
    finally:
        manager.disconnect("slack")


def test_27_github_live_probe_success_reports_connected_with_login():
    manager = _manager(_github_transport("ok"))
    try:
        manager.set_tokens("github", access_token="ghp-good")
        result = manager.verify_connection("github", force_check=True)
        assert result["connected"] is True
        assert result["account"] == "octocat"
        assert result["error"] is None
        assert result["status"] == "connected"
    finally:
        manager.disconnect("github")


def test_27_github_401_reports_disconnected_with_reconnect_error():
    manager = _manager(_github_transport("unauthorized"))
    try:
        manager.set_tokens("github", access_token="ghp-dead")
        result = manager.verify_connection("github", force_check=True)
        assert result["connected"] is False
        assert result["account"] is None
        assert "reconnect" in (result["error"] or "").lower()
        assert result["status"] == "disconnected"
    finally:
        manager.disconnect("github")


def test_27_github_transport_error_reports_unknown_not_connected():
    manager = _manager(_github_transport("transport"))
    try:
        manager.set_tokens("github", access_token="ghp-good")
        result = manager.verify_connection("github", force_check=True)
        assert result["connected"] is False
        assert result["status"] == "unknown"
        assert "unknown" in (result["error"] or "").lower()
        assert "reconnect" not in (result["error"] or "").lower()
    finally:
        manager.disconnect("github")


def test_27_no_token_reports_disconnected_without_live_call():
    def _no_call(request):
        raise AssertionError(f"no live call expected, got {request.url}")

    manager = _manager(_no_call)
    try:
        result = manager.verify_connection("slack", force_check=True)
        assert result["connected"] is False
        assert "not connected" in (result["error"] or "").lower()
        result = manager.verify_connection("github", force_check=True)
        assert result["connected"] is False
        assert "not connected" in (result["error"] or "").lower()
    finally:
        manager.disconnect("slack")
        manager.disconnect("github")
