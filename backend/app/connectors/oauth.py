"""Local OAuth authorization state and access tokens.

Token persistence (M11, verified): access/refresh tokens set via
``set_tokens`` ARE persisted across restarts — encrypted (Fernet) in
the secrets store (``backend/data/secrets.enc.json``) by ``_store_set``,
mirrored into ``os.environ`` for the running process only, and
re-hydrated at ``OAuthManager`` construction from env first, then the
store. ``disconnect`` deletes them from both. What was NOT persisted
was the in-flight ``_pending`` state (below): a restart between
``start()`` and the provider callback killed the flow. Pending state
is now persisted too (SQLite, verifier encrypted, 600 s expiry).
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)

from . import GmailConnector, OutlookConnector, GoogleCalendarConnector, GoogleDriveConnector, SlackConnector, GitHubConnector
from .base import ConnectorError

_PROVIDER = {
    # drive.readonly is required for search/extract on the user's EXISTING
    # files: drive.file only covers files this app created or opened, so
    # "find X in Drive" returned empty/403 on real accounts. drive.file
    # stays for uploads (upload_deliverable). Both are least-privilege:
    # readonly for reads, file-scoped for writes. Adding readonly needs
    # the user to re-consent on Google.
    "google": {"auth": "https://accounts.google.com/o/oauth2/v2/auth", "token": "https://oauth2.googleapis.com/token",
               "scopes": "https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/drive.readonly https://www.googleapis.com/auth/drive.file"},
    "microsoft": {"auth": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                  "token": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                  "scopes": "offline_access Mail.ReadWrite Calendars.ReadWrite"},
    "slack": {"auth": "https://slack.com/oauth/v2/authorize", "token": "https://slack.com/api/oauth.v2.access",
              "scopes": "channels:read,channels:history,groups:history,chat:write"},
    "github": {"auth": "https://github.com/login/oauth/authorize", "token": "https://github.com/login/oauth/access_token",
               "scopes": "repo"},
}


def _load_env_if_needed() -> None:
    """Ensure backend/.env is loaded into os.environ if not already loaded."""
    candidate_dirs = [
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        os.getcwd(),
        os.path.join(os.getcwd(), "backend"),
    ]
    for d in candidate_dirs:
        env_file = os.path.join(d, ".env")
        if os.path.exists(env_file):
            try:
                from dotenv import load_dotenv
                load_dotenv(dotenv_path=env_file, override=False)
                break
            except Exception:
                pass


def _store_get(env_key: str) -> str | None:
    """Read a secret that used to live in ``.env`` from the encrypted store.

    Best effort: a missing/corrupt store simply yields ``None`` and the
    caller falls back to the environment.
    """
    try:
        from .. import secrets as secrets_store
        return secrets_store.get_secret_for_env_key(env_key)
    except Exception:
        return None


def _store_set(env_key: str, value: str) -> None:
    """Write a secret to the encrypted store (never to ``.env``)."""
    from .. import secrets as secrets_store
    secrets_store.set_secret(secrets_store.ENV_TO_STORE_KEY[env_key], value)


def _store_delete(env_key: str) -> None:
    try:
        from .. import secrets as secrets_store
        secrets_store.delete_secret(secrets_store.ENV_TO_STORE_KEY[env_key])
    except Exception:
        pass


def _oauth_credential(provider: str, kind: str) -> str:
    """Resolve an OAuth client credential: environment first, store second.

    ``kind`` is ``"CLIENT_ID"`` or ``"CLIENT_SECRET"``. Client IDs are not
    secrets and still normally come from ``.env``; client secrets moved to
    the encrypted store in Task 2 (with ``.env`` migration on startup).
    """
    prefix = f"PRIVAGENT_{provider.upper()}_OAUTH_"
    env_value = os.environ.get(prefix + kind, "")
    if env_value:
        return env_value
    if kind == "CLIENT_SECRET":
        return _store_get(prefix + kind) or ""
    return ""


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def _validate_redirect_origin(origin: str) -> str:
    """Validate an OAuth redirect origin: http only, loopback host
    only, no path/query/fragment, port 1-65535 when present. Returns
    the normalized origin (no trailing slash). Raises ValueError on
    anything else — a non-loopback redirect origin must never be
    accepted, or the authorization code could be sent off-machine.
    """
    from urllib.parse import urlsplit

    raw = (origin or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme != "http":
        raise ValueError("OAuth redirect origin must be http on loopback")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("OAuth redirect origin must be the local backend")
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("OAuth redirect origin must have no path, query, or credentials")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("OAuth redirect origin port is out of range") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("OAuth redirect origin port is out of range")
    return raw


def _redirect_origin() -> str:
    """The origin the backend's OAuth callbacks live on.

    1. ``PRIVAGENT_OAUTH_REDIRECT_ORIGIN`` when set (explicit
       operator override — the way to run on :8001).
    2. Otherwise the server's actual port, from ``PRIVAGENT_PORT``
       / ``PORT`` when the launcher sets it, on loopback; there is no
       in-process record of the uvicorn ``--port`` flag, so a launcher
       that picks a non-default port must export one of these (or the
       override above) — without it the :8000 default applies and the
       provider will redirect to a port nothing listens on.
    3. Default ``http://localhost:8000``.
    """
    override = os.environ.get("PRIVAGENT_OAUTH_REDIRECT_ORIGIN", "").strip()
    if override:
        return _validate_redirect_origin(override)
    port_raw = (os.environ.get("PRIVAGENT_PORT") or os.environ.get("PORT") or "8000").strip()
    try:
        port = int(port_raw)
    except ValueError:
        raise ValueError("OAuth redirect origin port is not a number") from None
    if not 1 <= port <= 65535:
        raise ValueError("OAuth redirect origin port is out of range")
    host = (os.environ.get("PRIVAGENT_HOST") or "localhost").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("OAuth redirect origin must be the local backend")
    if host in ("::1", "[::1]"):
        host = "[::1]"
    return f"http://{host}:{port}"


class RefreshTransportError(RuntimeError):
    """The OAuth token endpoint could not be reached at all (2.16).

    Distinct from a dead token: a transport failure says nothing
    about the stored token, so callers must report "unknown / try
    again", never "reconnect".
    """


def _reconnect_error(provider_label: str, err_str: str) -> str:
    """Map an auth failure to the reconnect instruction (H4).

    A dead refresh token surfaces from the connector as either a 401
    or a "token refresh did not return a new token" / "authentication
    failed" error — all three mean the stored token is dead and only
    a reconnect fixes it, so all three must name reconnect instead of
    leaking the raw provider error. Non-auth errors pass through.
    """
    lowered = (err_str or "").lower()
    if "401" in lowered or "token refresh" in lowered or "authentication failed" in lowered:
        return (
            f"token refresh failed — reconnect {provider_label} in the "
            "Connectors tab (disconnect, then connect again and choose "
            "the right account) — never paste a token in chat."
        )
    return err_str


class OAuthManager:
    def __init__(self, client: httpx.Client | None = None, auto_hydrate: bool | None = None,
                 pending_db_path: str | None = None):
        self._client = client or httpx.Client(timeout=12, follow_redirects=False, trust_env=False)
        self._pending: dict[str, tuple[float, str, str]] = {}
        # M11: pending-state persistence. The production manager
        # (client=None) persists to SQLite so a backend restart
        # between start() and the provider callback does not kill the
        # flow; isolated test clients persist only when a db path is
        # given explicitly, so unit tests stay hermetic.
        self._pending_db_path = pending_db_path
        self._pending_persist = pending_db_path is not None or client is None
        self._tokens: dict[str, str] = {}
        self._refresh_tokens: dict[str, str] = {}
        self._verification_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._is_test_client = client is not None
        # Hydrate any previously stored access tokens and refresh tokens from env
        # Only auto-hydrate for live default client, not in isolated test clients
        should_hydrate = (client is None) if auto_hydrate is None else auto_hydrate
        if should_hydrate:
            _load_env_if_needed()
            for name in _PROVIDER:
                env_tok = os.environ.get(f"PRIVAGENT_{name.upper()}_ACCESS_TOKEN")
                if not env_tok:
                    env_tok = _store_get(f"PRIVAGENT_{name.upper()}_ACCESS_TOKEN")
                if env_tok:
                    self._tokens[name] = env_tok.strip()
                env_ref = os.environ.get(f"PRIVAGENT_{name.upper()}_REFRESH_TOKEN")
                if not env_ref:
                    env_ref = _store_get(f"PRIVAGENT_{name.upper()}_REFRESH_TOKEN")
                if env_ref:
                    self._refresh_tokens[name] = env_ref.strip()

    def configured(self, provider: str) -> bool:
        _load_env_if_needed()
        has_creds = bool(_oauth_credential(provider, "CLIENT_ID") and _oauth_credential(provider, "CLIENT_SECRET"))
        return provider in _PROVIDER and (has_creds or bool(self._tokens.get(provider)) or bool(self._refresh_tokens.get(provider)))

    def set_credentials(self, provider: str, client_id: str, client_secret: str) -> None:
        """Set OAuth client credentials.

        The client ID is not a secret and lives in process memory (operators
        may still keep it in ``.env``). The client secret is a secret: it is
        stored encrypted (Task 2) and never written to ``.env`` again.
        """
        if provider not in _PROVIDER:
            raise ValueError(f"Unknown provider '{provider}'")
        self._verification_cache.pop(provider, None)
        prefix = f"PRIVAGENT_{provider.upper()}_OAUTH_"
        cid = (client_id or "").strip()
        csec = (client_secret or "").strip()
        os.environ[prefix + "CLIENT_ID"] = cid
        os.environ[prefix + "CLIENT_SECRET"] = csec
        if not self._is_test_client and csec:
            _store_set(prefix + "CLIENT_SECRET", csec)

    def set_tokens(self, provider: str, access_token: str | None = None, refresh_token: str | None = None) -> None:
        """Set access/refresh tokens, stored encrypted (Task 2).

        Tokens are also mirrored into ``os.environ`` for this process only,
        so existing connector code that reads the environment keeps working;
        they are never written to ``.env`` again.
        """
        if provider not in _PROVIDER:
            raise ValueError(f"Unknown provider '{provider}'")
        self._verification_cache.pop(provider, None)
        if access_token is not None:
            clean_tok = access_token.strip()
            self._tokens[provider] = clean_tok
            prefix = f"PRIVAGENT_{provider.upper()}_ACCESS_TOKEN"
            os.environ[prefix] = clean_tok
            if not self._is_test_client:
                _store_set(prefix, clean_tok)
        if refresh_token is not None:
            clean_ref = refresh_token.strip()
            self._refresh_tokens[provider] = clean_ref
            prefix_ref = f"PRIVAGENT_{provider.upper()}_REFRESH_TOKEN"
            os.environ[prefix_ref] = clean_ref
            if not self._is_test_client:
                _store_set(prefix_ref, clean_ref)

    def set_token(self, provider: str, token: str) -> None:
        self.set_tokens(provider, access_token=token)

    def refresh_access_token(self, provider: str) -> str | None:
        """Exchange refresh_token for a fresh access_token via OAuth token endpoint."""
        if provider not in _PROVIDER:
            return None
        refresh_tok = self._refresh_tokens.get(provider)
        if not refresh_tok:
            return None

        prefix = f"PRIVAGENT_{provider.upper()}_OAUTH_"
        client_id = _oauth_credential(provider, "CLIENT_ID")
        client_secret = _oauth_credential(provider, "CLIENT_SECRET")

        token_url = _PROVIDER[provider]["token"]
        data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_tok,
        }
        if client_id:
            data["client_id"] = client_id
        if client_secret:
            data["client_secret"] = client_secret

        try:
            resp = self._client.post(token_url, data=data, headers={"Accept": "application/json"})
            if resp.status_code == 200:
                payload = resp.json()
                new_token = payload.get("access_token")
                if new_token:
                    self.set_tokens(provider, access_token=new_token)
                    return new_token
        except httpx.HTTPError as exc:
            # 2.16: the token endpoint could not be reached — that is
            # a transport failure, not a dead token. Callers must
            # report "unknown", never "reconnect".
            raise RefreshTransportError(
                f"{provider} token endpoint could not be reached ({exc.__class__.__name__})"
            ) from exc
        except Exception:
            pass
        return None

    def verify_connection(self, provider: str, force_check: bool = False) -> dict[str, Any]:
        """Test the real API connection and return account info or failure reason with caching."""
        now = time.time()
        if not force_check and provider in self._verification_cache:
            cached_at, cached_res = self._verification_cache[provider]
            if now - cached_at < 15.0:
                return dict(cached_res)

        res = self._compute_verify_connection(provider)
        self._verification_cache[provider] = (now, res)
        return dict(res)

    def _compute_verify_connection(self, provider: str) -> dict[str, Any]:
        is_cfg = self.configured(provider)
        client_cfg = bool(_oauth_credential(provider, "CLIENT_ID") and _oauth_credential(provider, "CLIENT_SECRET"))
        if provider == "google":
            conn = self.connector("gmail")
            if not conn.configured:
                # Try refresh if we have a refresh token
                try:
                    new_tok = self.refresh_access_token(provider)
                except RefreshTransportError:
                    # 2.16: token endpoint unreachable — status unknown,
                    # not a dead token; stored tokens left alone.
                    return {"configured": is_cfg, "connected": False, "account": None,
                            "error": "Google could not be reached — connection status unknown, try again",
                            "client_configured": client_cfg, "status": "unknown"}
                if not new_tok:
                    # H4: a refresh token that exists but fails (or no
                    # usable token at all) is a dead token, not a
                    # merely-unconfigured provider — say reconnect.
                    has_refresh = bool(self._refresh_tokens.get(provider))
                    err = (
                        _reconnect_error("Google", "token refresh failed")
                        if has_refresh
                        else "Google is not connected"
                    )
                    return {"configured": is_cfg, "connected": False, "account": None, "error": err,
                            "client_configured": client_cfg}
                conn = self.connector("gmail")
            try:
                prof = conn.get_profile()
                email = prof.get("emailAddress")
                return {"configured": True, "connected": True, "account": email, "error": None,
                        "client_configured": client_cfg}
            except Exception as exc:
                return {"configured": True, "connected": False, "account": None,
                        "error": _reconnect_error("Google", str(exc)), "client_configured": client_cfg}
        elif provider == "microsoft":
            conn = self.connector("outlook")
            if not conn.configured:
                try:
                    new_tok = self.refresh_access_token(provider)
                except RefreshTransportError:
                    # 2.16: token endpoint unreachable — status unknown,
                    # not a dead token; stored tokens left alone.
                    return {"configured": is_cfg, "connected": False, "account": None,
                            "error": "Outlook could not be reached — connection status unknown, try again",
                            "client_configured": client_cfg, "status": "unknown"}
                if not new_tok:
                    has_refresh = bool(self._refresh_tokens.get(provider))
                    err = (
                        _reconnect_error("Outlook", "token refresh failed")
                        if has_refresh
                        else "Outlook is not connected"
                    )
                    return {"configured": is_cfg, "connected": False, "account": None, "error": err,
                            "client_configured": client_cfg}
                conn = self.connector("outlook")
            try:
                prof = conn.get_profile()
                email = prof.get("mail") or prof.get("userPrincipalName")
                return {"configured": True, "connected": True, "account": email, "error": None,
                        "client_configured": client_cfg}
            except Exception as exc:
                return {"configured": True, "connected": False, "account": None,
                        "error": _reconnect_error("Outlook", str(exc)), "client_configured": client_cfg}
        elif provider in ("slack", "github"):
            # P1-13 / S4-01 (2.7): live-probe the provider instead of
            # trusting token presence — a revoked token used to report
            # "connected". Slack auth.test, GitHub /user. A 401/invalid
            # token is disconnected + reconnect error; a transport
            # failure is "unknown", never "connected" and never a
            # reconnect claim (the token may be fine).
            label = "Slack" if provider == "slack" else "GitHub"
            is_connected = bool(self._tokens.get(provider))
            if not is_connected:
                return {
                    "configured": is_cfg,
                    "connected": False,
                    "account": None,
                    "error": f"{label} is not connected",
                    "client_configured": client_cfg,
                    "status": "disconnected",
                }
            try:
                conn = self.connector(provider)
                if provider == "slack":
                    data = conn._request("GET", "/api/auth.test")
                    if data.get("ok"):
                        return {
                            "configured": True, "connected": True,
                            "account": data.get("user") or data.get("team"),
                            "error": None, "client_configured": client_cfg,
                            "status": "connected",
                        }
                    err_msg = data.get("error", "unknown_error")
                    if err_msg in ("invalid_auth", "token_revoked", "account_inactive"):
                        err = _reconnect_error(label, f"401 {err_msg}")
                    else:
                        err = _reconnect_error(label, err_msg)
                    return {
                        "configured": True, "connected": False, "account": None,
                        "error": err, "client_configured": client_cfg,
                        "status": "disconnected",
                    }
                data = conn._request("GET", "/user")
                return {
                    "configured": True, "connected": True,
                    "account": data.get("login"),
                    "error": None, "client_configured": client_cfg,
                    "status": "connected",
                }
            except ConnectorError as exc:
                return {
                    "configured": True, "connected": False, "account": None,
                    "error": _reconnect_error(label, str(exc)),
                    "client_configured": client_cfg, "status": "disconnected",
                }
            except httpx.HTTPError as exc:
                return {
                    "configured": True, "connected": False, "account": None,
                    "error": (
                        f"{label} could not be reached — connection status "
                        f"unknown ({exc.__class__.__name__}); the token was "
                        "not checked, try again."
                    ),
                    "client_configured": client_cfg, "status": "unknown",
                }
        else:
            is_connected = bool(self._tokens.get(provider))
            return {
                "configured": is_cfg or is_connected,
                "connected": is_connected,
                "account": None,
                "error": None if is_connected else f"{provider.capitalize()} is not connected",
                "client_configured": client_cfg,
            }

    def status(self) -> list[dict]:
        results = []
        for name in _PROVIDER:
            info = self.verify_connection(name)
            results.append({
                "provider": name,
                "configured": info["configured"],
                "connected": info["connected"],
                "account": info["account"],
                "error": info["error"],
                # D3: whether an OAuth client id/secret is stored, so
                # the UI can offer a one-click reconnect (start() needs
                # credentials) instead of forcing the user to re-paste
                # secrets the backend already holds.
                "client_configured": info.get("client_configured", False),
                # 2.7: slack/github live probes report "unknown" on a
                # transport failure — surfaced so the UI can tell it
                # apart from "disconnected".
                "status": info.get("status", "connected" if info["connected"] else "disconnected"),
            })
        return results

    # -- M11: durable pending OAuth state (SQLite) -------------------
    # A backend restart (the watchdog restarts it when it dies) used
    # to kill every pending OAuth flow: _pending was process memory.
    # The pending row stores the PKCE verifier ENCRYPTED (Fernet, via
    # the secrets store — the verifier is a credential-equivalent) and
    # a wall-clock expiry; the random `state` itself is the lookup
    # key (useless without the provider's authorization code, and
    # single-use: complete() deletes the row). All persistence is
    # best-effort: if SQLite is unavailable, start() still succeeds
    # in memory and complete() works until a restart — never worse
    # than before.

    _PENDING_TTL_S = 600.0

    def _pending_db(self) -> str | None:
        if not self._pending_persist:
            return None
        if self._pending_db_path:
            return self._pending_db_path
        try:
            from .. import db as _db

            return str(_db.get_default_db_path())
        except Exception:
            return None

    def _pending_store(self, state: str, provider: str, verifier: str) -> None:
        db_path = self._pending_db()
        if db_path is None:
            return
        try:
            from .. import db as _db
            from .. import secrets as _secrets

            enc = _secrets.encrypt_text(verifier)
            _db.init_db(db_path)
            with _db.get_connection(db_path) as conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS oauth_pending_states (
                        state TEXT PRIMARY KEY,
                        provider TEXT NOT NULL,
                        verifier_enc TEXT NOT NULL,
                        expires_at REAL NOT NULL
                    )"""
                )
                conn.execute(
                    "DELETE FROM oauth_pending_states WHERE expires_at < ?",
                    (time.time(),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO oauth_pending_states"
                    " (state, provider, verifier_enc, expires_at) VALUES (?, ?, ?, ?)",
                    (state, provider, enc, time.time() + self._PENDING_TTL_S),
                )
                conn.commit()
        except Exception:
            logger.warning("OAuth pending-state persistence failed (in-memory only)", exc_info=True)

    def _pending_load(self, state: str) -> tuple[str, str] | None:
        """Load (provider, verifier) for a state from SQLite, or None.

        Consumes the row on success (single-use); expired rows are
        deleted and report as missing.
        """
        db_path = self._pending_db()
        if db_path is None:
            return None
        try:
            from .. import db as _db
            from .. import secrets as _secrets

            with _db.get_connection(db_path) as conn:
                try:
                    row = conn.execute(
                        "SELECT provider, verifier_enc, expires_at"
                        " FROM oauth_pending_states WHERE state=?",
                        (state,),
                    ).fetchone()
                except Exception:
                    return None  # table does not exist yet
                if row is None:
                    return None
                conn.execute("DELETE FROM oauth_pending_states WHERE state=?", (state,))
                conn.commit()
            if float(row["expires_at"]) < time.time():
                return None
            verifier = _secrets.decrypt_text(row["verifier_enc"])
            if not verifier:
                return None
            return (str(row["provider"]), verifier)
        except Exception:
            logger.warning("OAuth pending-state load failed", exc_info=True)
            return None

    def _pending_discard(self, state: str) -> None:
        db_path = self._pending_db()
        if db_path is None:
            return
        try:
            from .. import db as _db

            with _db.get_connection(db_path) as conn:
                conn.execute("DELETE FROM oauth_pending_states WHERE state=?", (state,))
                conn.commit()
        except Exception:
            pass

    def _redirect(self, provider: str) -> str:
        return f"{_redirect_origin()}/api/connectors/{provider}/callback"

    def start(self, provider: str) -> str:
        if not self.configured(provider):
            raise ValueError("OAuth client is not configured")
        # D3: configured() is also True when only a (possibly dead)
        # refresh token is stored. An authorization URL built without
        # a client id is rejected by Google, so refuse honestly here
        # instead of handing the UI a useless URL.
        if not (_oauth_credential(provider, "CLIENT_ID") and _oauth_credential(provider, "CLIENT_SECRET")):
            raise ValueError(
                "OAuth client is not configured — enter the Client ID & Secret "
                "in the Connectors tab, then connect again (a stored token "
                "alone cannot start a new authorization)"
            )
        spec = _PROVIDER[provider]
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        self._pending[state] = (time.monotonic() + 600, provider, verifier)
        self._pending = {key: value for key, value in self._pending.items() if value[0] > time.monotonic()}
        # M11: durable copy, so a restart before the callback does not
        # kill the flow (best-effort — see _pending_store).
        self._pending_store(state, provider, verifier)
        params = {"client_id": _oauth_credential(provider, "CLIENT_ID"),
                  "redirect_uri": self._redirect(provider), "response_type": "code", "state": state,
                  "scope": spec["scopes"]}
        if provider in ("google", "microsoft"):
            params["code_challenge"] = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            params["code_challenge_method"] = "S256"
        if provider == "google":
            params["access_type"] = "offline"
        return spec["auth"] + "?" + urlencode(params)

    def complete(self, provider: str, code: str, state: str) -> None:
        pending = self._pending.pop(state, None)
        verifier: str | None = None
        if pending is not None:
            if pending[0] < time.monotonic() or pending[1] != provider or not code:
                raise PermissionError("OAuth state is invalid or expired")
            verifier = pending[2]
            # M11: consume the durable copy too — the state is single-use.
            self._pending_discard(state)
        else:
            # M11: not in process memory — the backend may have
            # restarted since start(). Recover the persisted state
            # (encrypted verifier, 600 s expiry) from SQLite.
            recovered = self._pending_load(state)
            if recovered is None or recovered[0] != provider or not code:
                raise PermissionError("OAuth state is invalid or expired")
            verifier = recovered[1]
        data = {"client_id": _oauth_credential(provider, "CLIENT_ID"),
                "client_secret": _oauth_credential(provider, "CLIENT_SECRET"),
                "code": code, "redirect_uri": self._redirect(provider)}
        if provider in ("google", "microsoft"):
            data.update({"grant_type": "authorization_code", "code_verifier": verifier})
        response = self._client.post(_PROVIDER[provider]["token"], data=data, headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise RuntimeError(f"OAuth token exchange failed with HTTP {response.status_code}")
        token = response.json().get("access_token")
        refresh_token = response.json().get("refresh_token")
        if not token:
            raise RuntimeError("OAuth provider did not return an access token")
        self.set_tokens(provider, access_token=token, refresh_token=refresh_token)

    def disconnect(self, provider: str) -> None:
        self._tokens.pop(provider, None)
        self._refresh_tokens.pop(provider, None)
        self._verification_cache.pop(provider, None)
        prefix = f"PRIVAGENT_{provider.upper()}_ACCESS_TOKEN"
        prefix_ref = f"PRIVAGENT_{provider.upper()}_REFRESH_TOKEN"
        os.environ.pop(prefix, None)
        os.environ.pop(prefix_ref, None)
        if not self._is_test_client:
            _store_delete(prefix)
            _store_delete(prefix_ref)

    def connector(self, name: str):
        mapping = {"gmail": ("google", GmailConnector), "outlook": ("microsoft", OutlookConnector),
                   "google_calendar": ("google", GoogleCalendarConnector), "google_drive": ("google", GoogleDriveConnector),
                   "slack": ("slack", SlackConnector), "github": ("github", GitHubConnector)}
        if name not in mapping:
            raise ValueError("unknown connector")
        provider, cls = mapping[name]
        return cls(self._tokens.get(provider), client=self._client, refresh_hook=lambda: self.refresh_access_token(provider))


oauth_manager = OAuthManager()
