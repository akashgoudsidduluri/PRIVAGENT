from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any, Optional

if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except Exception:
        pass

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import config, db
from . import file_uploads
from .auth import verify_token
from .hub import hub
from .monitoring_scheduler import monitoring_lifespan
from .schemas import TaskInput, ConfirmInput, ChatCreateInput, ChatMessageInput, VaultCredentialInput, PaymentValidateInput

logger = logging.getLogger("navigator.api")

db.init_db()


@asynccontextmanager
async def _lifespan(app_instance):
    # Task 2: one-time migration of plaintext secrets out of backend/.env
    # into the encrypted secret store. Idempotent (no-op once migrated)
    # and skipped under pytest. A failed migration is logged and the app
    # keeps running on the .env values — secrets are never deleted
    # without being safely stored first (see secrets.migrate_env_file).
    try:
        from . import secrets as secrets_store

        if not secrets_store.is_pytest():
            secrets_store.migrate_env_file()
    except Exception as exc:
        logger.warning("Secret migration from .env failed (continuing): %s", exc)
    # Task 4 (latency): warm the loop's one-time costs at boot — Fernet
    # key derivation + redaction modules' first imports — so the first
    # task after a (re)start does not pay ~200 ms extra on its first
    # step. Best-effort; a failure just means the first task pays the
    # cost as before. _run_loop warms again per task as a backstop for
    # paths that never went through this lifespan (~0 ms once warm).
    try:
        from .loop_helpers import warm_loop_caches

        warm_loop_caches()
    except Exception as exc:
        logger.warning("Loop warm-up failed (continuing): %s", exc)
    # Task 3: one-time setup for the isolated agent profile. The
    # directory is created (with a marker file so /api/isolation/status
    # can report that it exists); Chrome itself must still be launched
    # with --user-data-dir=<that dir> — see scripts/launch-agent-chrome.*.
    try:
        profile_dir = config.AGENT_PROFILE_DIR
        profile_dir.mkdir(parents=True, exist_ok=True)
        marker = profile_dir / ".privagent-agent-profile"
        if not marker.exists():
            marker.write_text(
                "PrivAgent isolated agent profile.\n"
                "Launch Chrome with --user-data-dir=<this directory> for agent work only.\n"
                "Never point a daily-use Chrome profile at this directory.\n",
                encoding="utf-8",
            )
    except Exception as exc:
        logger.warning("Could not prepare isolated agent profile dir: %s", exc)
    # Coordinator integration (Stream B, S3-R4): restore persisted
    # MCP servers at startup so specs are registered before the first
    # request. Best-effort — a failure just means lazy restore on
    # first API/registry use, as before.
    try:
        from .mcp.api import restore_servers

        restore_servers()
    except Exception as exc:
        logger.warning("MCP server restore at startup failed (continuing): %s", exc)
    # 3.5 O3: reconcile artifact orphans at startup — rows whose file
    # is missing are marked ``missing``; files with no row are logged
    # and kept. Best-effort and skipped under pytest (the reconciler
    # itself is unit-tested against a temp DB + temp dir).
    try:
        from . import secrets as _secrets_for_pytest_check

        if not _secrets_for_pytest_check.is_pytest():
            from .artifact_reconcile import reconcile_artifact_orphans

            _orphan_summary = reconcile_artifact_orphans(ARTIFACTS_DIR)
            if _orphan_summary["marked_missing"] or _orphan_summary["unrowed_files"]:
                logger.warning(
                    "Artifact orphan reconciliation: %d row(s) marked missing, "
                    "%d unrowed file(s) kept on disk",
                    len(_orphan_summary["marked_missing"]),
                    len(_orphan_summary["unrowed_files"]),
                )
    except Exception as exc:
        logger.warning("Artifact orphan reconciliation failed (continuing): %s", exc)
    async with monitoring_lifespan(app_instance):
        # Task 9: the in-process scheduler for scheduled tasks. It is
        # best-effort (a restart re-claims due jobs from SQLite); a
        # real deployment should use the OS scheduler instead — see
        # docs/MEMORY_LONG_HORIZON.md. Skipped under pytest.
        from .scheduler import scheduler_lifespan

        async with scheduler_lifespan(app_instance):
            yield

# Only local UIs and browser extensions may talk to this backend. Without
# this, any website the user visits can create tasks and read page data from
# localhost.
_ALLOWED_ORIGIN_PATTERN = (
    r"^(?:https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?"
    r"|(?:chrome|moz)-extension://[A-Za-z0-9_-]+)$"
)
_ALLOWED_ORIGIN_RE = re.compile(_ALLOWED_ORIGIN_PATTERN)

TERMINAL_STATES = {"completed", "failed", "cancelled"}

app = FastAPI(title="NAVIGATOR backend", version="0.1.0", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_origin_regex=_ALLOWED_ORIGIN_PATTERN,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    # "authorization" is required: the web UI sends the local operator
    # token as a Bearer header, and browsers preflight it.
    allow_headers=["content-type", "authorization"],
    allow_credentials=False,
)

# Fire-and-forget task handles kept alive for the lifetime of the process.
_background_tasks: set[asyncio.Task] = set()


def _origin_allowed(origin: Optional[str]) -> bool:
    # A missing Origin used to mean "non-browser client, allow". That
    # let any local process (curl, another local app) bypass the origin
    # check entirely. Missing Origin is now *not* an allow-list pass:
    # such requests must still present a valid auth token (see
    # ``security_guard``). Only an explicitly allow-listed Origin
    # passes this check.
    if not origin:
        return False
    return bool(_ALLOWED_ORIGIN_RE.fullmatch(origin))


# Paths that do not require a bearer token. /api/health is a liveness
# probe. The OAuth callback is a top-level browser redirect from the
# provider: it cannot carry an Authorization header, and its `state`
# parameter is validated server-side by oauth_manager.complete().
_AUTH_EXEMPT_PATHS = {"/api/health", "/health"}
_OAUTH_CALLBACK_RE = re.compile(r"^/api/connectors/[^/]+/callback$")
# L1: the only routes where ?token= is accepted (artifact preview /
# download — plain <a href> links cannot send an Authorization
# header). Every other /api/* GET must use the header.
_ARTIFACT_GET_RE = re.compile(r"^/api/artifacts/[^/]+(?:/(?:download|preview))?$")
_STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _auth_exempt(path: str) -> bool:
    return path in _AUTH_EXEMPT_PATHS or bool(_OAUTH_CALLBACK_RE.fullmatch(path))


@app.middleware("http")
async def security_guard(request, call_next):
    """Origin + CSRF + local-auth gate for every HTTP request.

    Order matters:
    1. A present-but-disallowed Origin (or Referer) is rejected with
       403, even for otherwise authenticated requests — the token is
       a local secret, and a cross-site page must never be able to
       spend it on the user's behalf.
    2. Every ``/api/*`` path except the exemptions above requires a
       valid bearer token (``Authorization: Bearer <token>``), checked
       in constant time. Only artifact GETs (preview/download) may alternatively carry a query token -- plain <a href> links cannot send headers, and that is the only reason the query form exists. A missing Origin does NOT bypass this step.
    3. State-changing requests additionally need an allow-listed
       Origin/Referer or a valid bearer token (already enforced by
       step 2 for /api/*), so a simple cross-site form post cannot
       mutate state.
    """
    origin = request.headers.get("origin")
    if origin is not None and not _origin_allowed(origin):
        # Task 10: audit — origin/referer rejections are security events.
        try:
            from .audit import append_event as _audit_event

            _audit_event("auth_failure", f"origin not allowed: {origin[:120]}", actor="system")
        except Exception:
            pass
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    referer = request.headers.get("referer")
    if referer is not None:
        referer_origin = re.match(r"^(https?://[^/]+)", referer)
        if referer_origin and not _origin_allowed(referer_origin.group(1)):
            try:
                from .audit import append_event as _audit_event2

                _audit_event2("auth_failure",
                              f"referer not allowed: {referer_origin.group(1)[:120]}", actor="system")
            except Exception:
                pass
            return JSONResponse({"detail": "referer not allowed"}, status_code=403)
    if request.method == "OPTIONS":
        # CORS preflight: browsers never send Authorization on a
        # preflight, so it cannot pass the token check below. Let
        # CORSMiddleware answer it — it only echoes allow-listed
        # origins, so a disallowed origin still gets no ACAO header
        # and the browser blocks the real request. Without this the
        # web UI is blocked by CORS on every authenticated call.
        return await call_next(request)
    path = request.url.path
    if path.startswith("/api/") and not _auth_exempt(path):
        token: Optional[str] = None
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        elif request.method == "GET" and _ARTIFACT_GET_RE.fullmatch(path):
            # Anchor-navigation fallback -- artifact preview/download
            # ONLY (L1). Plain <a href> links cannot send an
            # Authorization header, and that is the only reason the
            # query form exists at all: a query token on any other GET
            # (or any non-GET) is not accepted, so the token never
            # lands in logs/history/Referer for ordinary API calls.
            token = request.query_params.get("token")
        if not verify_token(token):
            # Task 10: audit — failed local-auth attempts (no token
            # value is ever recorded, only the path and method).
            try:
                from .audit import append_event as _audit_event3

                _audit_event3("auth_failure",
                              f"invalid local auth token for {request.method} {path}",
                              actor="system")
            except Exception:
                pass
            return JSONResponse(
                {"detail": "missing or invalid local auth token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
    return await call_next(request)


# Backwards-compatible alias: older code/tests referenced origin_guard.
origin_guard = security_guard


class TaskCreated(BaseModel):
    task_id: str = Field(alias="taskId")
    chat_id: Optional[str] = Field(default=None, alias="chatId")
    model_config = {"populate_by_name": True}


class AttachmentInput(BaseModel):
    file_name: str = Field(alias="fileName")
    base64: str


@app.get("/api/connectors")
def connector_status() -> list[dict]:
    from .connectors.oauth import oauth_manager
    return oauth_manager.status()


@app.post("/api/connectors/{provider}/start")
async def start_connector(provider: str) -> dict[str, str]:
    from .connectors.oauth import oauth_manager
    try:
        return {"authorizationUrl": oauth_manager.start(provider)}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


class ConnectorConfigureInput(BaseModel):
    client_id: Optional[str] = Field(default=None, alias="clientId")
    client_secret: Optional[str] = Field(default=None, alias="clientSecret")
    access_token: Optional[str] = Field(default=None, alias="accessToken")
    refresh_token: Optional[str] = Field(default=None, alias="refreshToken")
    model_config = {"populate_by_name": True}


@app.post("/api/connectors/{provider}/configure")
async def configure_connector(provider: str, body: ConnectorConfigureInput) -> dict[str, Any]:
    from .connectors.oauth import oauth_manager
    if provider not in {item["provider"] for item in oauth_manager.status()}:
        raise HTTPException(404, "unknown connector")
    auth_url = None
    # D3: client credentials must be stored whenever they are supplied,
    # even when a token is supplied too. The old if/elif stored tokens
    # and silently dropped the credentials, so pasting a refresh token
    # + Client ID/Secret together (exactly what the Connectors form
    # sends) left client_configured False and the one-click Reconnect
    # button never appeared.
    if body.client_id and body.client_secret:
        oauth_manager.set_credentials(provider, body.client_id, body.client_secret)
    # 2.16: set when a connect reports a different account than the
    # primary mission expects; returned to the caller, never a silent
    # overwrite of the mission's expected account.
    account_mismatch: dict[str, str] | None = None
    if body.access_token or body.refresh_token:
        oauth_manager.set_tokens(provider, access_token=body.access_token, refresh_token=body.refresh_token)
        # Automatically update active email mission account email —
        # first connect only. A different live account is a mismatch,
        # not a reason to re-point the mission at the wrong mailbox.
        try:
            conn = oauth_manager.connector("gmail" if provider == "google" else "outlook")
            if getattr(conn, "configured", False):
                prof = conn.get_profile()
                email_addr = prof.get("emailAddress") or prof.get("mail")
                if email_addr:
                    logger.info("Live OAuth connected for %s: %s", provider, email_addr)
                    from .email_intelligence.sync_engine import run_email_mission_tick
                    missions = db.list_email_missions()
                    if missions:
                        primary = missions[0]
                        stored_email = primary.get("account_email")
                        if not stored_email:
                            db.update_email_mission(primary["id"], {"account_email": email_addr, "sync_cursor": "", "status": "active"})
                            # Deactivate or clean up any redundant missions to avoid competing sync loops
                            for m in missions[1:]:
                                db.update_email_mission(m["id"], {"status": "paused"})
                            asyncio.create_task(run_email_mission_tick(primary["id"]))
                        elif stored_email.lower() == email_addr.lower():
                            db.update_email_mission(primary["id"], {"account_email": email_addr, "sync_cursor": "", "status": "active"})
                            # Deactivate or clean up any redundant missions to avoid competing sync loops
                            for m in missions[1:]:
                                db.update_email_mission(m["id"], {"status": "paused"})
                            asyncio.create_task(run_email_mission_tick(primary["id"]))
                        else:
                            account_mismatch = {"expected_account": stored_email, "actual_account": email_addr}
                            logger.warning("Account mismatch for mission %s: expected %s, got %s",
                                           primary["id"], stored_email, email_addr)
                    else:
                        new_m = db.create_email_mission(account_email=email_addr, provider="gmail" if provider == "google" else "outlook")
                        asyncio.create_task(run_email_mission_tick(new_m["id"]))
        except Exception as exc:
            logger.warning("Could not sync email profile for %s: %s", provider, exc)
    elif body.client_id and body.client_secret:
        try:
            auth_url = oauth_manager.start(provider)
        except Exception:
            pass
    else:
        raise HTTPException(400, "Must provide accessToken, refreshToken, or (clientId and clientSecret)")
    result: dict[str, Any] = {
        "ok": True,
        "authorizationUrl": auth_url,
        "status": [item for item in oauth_manager.status() if item["provider"] == provider][0],
    }
    if account_mismatch:
        result["account_mismatch"] = account_mismatch
    return result


@app.get("/api/connectors/{provider}/callback")
async def connector_callback(provider: str, code: str = "", state: str = ""):
    from .connectors.oauth import oauth_manager
    try:
        oauth_manager.complete(provider, code, state)
    except (PermissionError, RuntimeError, KeyError, ValueError) as exc:
        raise HTTPException(400, "OAuth authorization failed or expired") from None
    return RedirectResponse("http://localhost:5173/agent.html#connectors", status_code=303)


@app.delete("/api/connectors/{provider}")
async def disconnect_connector(provider: str) -> dict[str, bool]:
    from .connectors.oauth import oauth_manager
    if provider not in {item["provider"] for item in oauth_manager.status()}:
        raise HTTPException(404, "unknown connector")
    oauth_manager.disconnect(provider)
    return {"ok": True}


@app.post("/api/attachments")
async def create_attachment(body: AttachmentInput) -> dict[str, str]:
    try:
        token = file_uploads.put(body.file_name, body.base64)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"fileToken": token, "fileName": body.file_name}


@app.get("/health")
@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "provider": config.PROVIDER,
        "extensionConnected": bool(hub.extension_sockets),
        "maxSteps": config.MAX_STEPS,
        "allowScreenshots": config.ALLOW_SCREENSHOTS,
    }


@app.post("/api/extension/reload")
async def reload_extension() -> dict[str, Any]:
    if not hub.extension_sockets:
        raise HTTPException(status_code=503, detail="extension not connected")
    return await hub.send_action("reload", {"type": "reload_extension"}, timeout_s=5.0)


# ---------------------------------------------------------------------------
# LLM provider selection (/api/llm/*) — state lives in provider_settings.
# The API key is write-only from the API surface: no endpoint returns it.
# ---------------------------------------------------------------------------


class LLMConfigInput(BaseModel):
    provider: Optional[str] = None
    baseUrl: Optional[str] = None
    apiKey: Optional[str] = None
    model: Optional[str] = None
    reset: bool = False


@app.get("/api/llm/config")
async def get_llm_config() -> dict[str, Any]:
    from .providers import provider_settings
    return provider_settings.public_state()


@app.post("/api/llm/config")
async def set_llm_config(body: LLMConfigInput) -> dict[str, Any]:
    from .providers import provider_settings
    try:
        return provider_settings.configure(
            provider=body.provider,
            base_url=body.baseUrl,
            api_key=body.apiKey,
            model=body.model,
            reset=body.reset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/llm/models")
async def discover_llm_models() -> dict[str, Any]:
    """Discover models from the configured OpenAI-compatible gateway.

    Never falls back silently: on failure we return the reason so the UI can
    offer manual model entry honestly, plus the static seed list either way.
    """
    from .providers import provider_settings
    from .providers.openai_compatible import seeded_models, DEEPAI_FREE_MODELS
    seeded = seeded_models()
    try:
        provider = provider_settings.provider_for_runtime()
    except Exception as exc:
        return {
            "discovered": False,
            "reason": str(exc),
            "seeded": seeded,
            "models": list(seeded),
            "free_models": DEEPAI_FREE_MODELS,
        }
    list_models = getattr(provider, "list_models", None)
    if list_models is None:
        return {
            "discovered": False,
            "reason": f"Provider '{provider.name() if hasattr(provider, 'name') else type(provider).__name__}' does not support model discovery.",
            "seeded": seeded,
            "models": list(seeded),
            "free_models": DEEPAI_FREE_MODELS,
        }
    try:
        models = list_models()
    except Exception as exc:
        return {
            "discovered": False,
            "reason": str(exc),
            "seeded": seeded,
            "models": list(seeded),
            "free_models": DEEPAI_FREE_MODELS,
        }
    merged: list[str] = []
    seen: set[str] = set()
    # Prioritize the 5 free models at top
    for m in seeded + list(models):
        if m not in seen:
            seen.add(m)
            merged.append(m)
    return {
        "discovered": True,
        "models": merged,
        "seeded": seeded,
        "free_models": DEEPAI_FREE_MODELS,
        "reason": None,
    }


# NOTE (Task 1, security): the former POST /api/test/execute_action
# endpoint was removed from the production app. It was unauthenticated
# and drove the extension directly, bypassing the planner, the privacy
# redaction, and the confirmation gate. Driving the extension directly
# is what the agent loop already does internally (hub.send_action);
# tests that need that behaviour should exercise the loop, not an
# unauthenticated HTTP backdoor. Do not re-add an unauthenticated
# action-execution endpoint. If a test-only endpoint is ever needed
# again, it must sit behind BOTH PRIVAGENT_ENABLE_TEST_ENDPOINTS=true
# AND a valid local auth token, and must still pass through privacy
# redaction and the confirmation gate.


@app.get("/api/chats")
async def get_chats() -> list[dict[str, Any]]:
    return db.list_chats()


@app.post("/api/chat")
async def create_chat_session(body: Optional[ChatCreateInput] = None) -> dict[str, Any]:
    title = body.title if body else None
    chat = db.create_chat(title=title)
    return {
        "chatId": chat["id"],
        "chat_id": chat["id"],
        "title": chat["title"],
        "status": chat["status"],
    }


@app.get("/api/chat/{chat_id}")
async def get_chat_session(chat_id: str) -> dict[str, Any]:
    chat = db.get_chat(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="chat not found")
    from .hub import TERMINAL_STATES
    active_task = None
    for t in hub.tasks.values():
        if getattr(t, "chat_id", None) == chat_id and t.state not in TERMINAL_STATES:
            cp = db.get_task_checkpoint(t.task_id)
            steps = []
            if cp and cp.get("history"):
                steps = db.format_history_steps(cp["history"])
            elif getattr(t, "steps", None):
                steps = t.steps
            active_task = {
                "taskId": t.task_id,
                "taskState": t.state,
                "stepsDone": t.steps_done,
                "message": t.message,
                "screenshot": t.screenshot,
                "intent": t.intent,
                "isBrowserTask": t.intent != "NON_BROWSER" if t.intent else True,
                "sessionId": t.session_id,
                "primaryTabId": t.primary_tab_id,
                "childTabIds": t.child_tab_ids,
                "steps": steps,
            }
            break
    chat["active_task"] = active_task
    return chat


@app.post("/api/chat/{chat_id}/message")
async def post_chat_message(chat_id: str, body: ChatMessageInput, request: Request) -> dict[str, Any]:
    chat = db.get_chat(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="chat not found")
    if body.file_token and not file_uploads.get(body.file_token):
        raise HTTPException(status_code=422, detail="attachment expired")
    # Stream D (RC-LIVE-04): ChatMessageInput has no `text` field —
    # a {"text": "..."} body used to parse with instruction/content
    # both None, and body.text then raised ValueError inside the
    # handler, surfacing as a bare 500. Accept `text` (the shape the
    # frontend and the demo drivers actually send) alongside
    # `instruction` / `content`, and fail with a meaningful 422 when
    # no usable text is present at all.
    text: Optional[str] = None
    try:
        text = body.text
    except ValueError:
        text = None
    if text is None:
        try:
            raw = await request.json()
        except Exception:
            raw = None
        if isinstance(raw, dict):
            candidate = raw.get("text")
            if isinstance(candidate, str) and candidate.strip():
                text = candidate.strip()
    if text is None:
        raise HTTPException(
            status_code=422,
            detail="message text must not be blank — send {\"text\": \"...\"} or {\"instruction\": \"...\"}",
        )
    # Task 3: chat messages inherit the global allow-list (no per-task
    # list is available on this route); None when unconfigured.
    task = hub.new_task(
        text,
        chat_id=chat_id,
        allowed_domains=list(config.ALLOWED_DOMAINS) if config.ALLOWED_DOMAINS else None,
    )
    task.file_token = body.file_token
    task.state = "planning"
    _spawn(hub.broadcast_progress(task))
    _spawn(_run_task_later(task.task_id))
    return {
        "taskId": task.task_id,
        "task_id": task.task_id,
        "chatId": chat_id,
        "chat_id": chat_id,
    }


@app.delete("/api/chat/{chat_id}")
async def delete_chat_session(chat_id: str) -> dict[str, bool]:
    ok = db.delete_chat(chat_id)
    if not ok:
        raise HTTPException(status_code=404, detail="chat not found")
    return {"ok": True}


@app.get("/api/preferences")
async def get_preferences() -> dict[str, str]:
    return db.get_user_preferences()


@app.post("/api/preferences")
async def set_preferences(body: dict[str, Any]) -> dict[str, str]:
    for k, v in body.items():
        if k and v is not None:
            try:
                db.set_user_preference(str(k), str(v))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
    return db.get_user_preferences()


@app.delete("/api/preferences/{key}")
async def delete_preference(key: str) -> dict[str, bool]:
    ok = db.delete_user_preference(key)
    return {"ok": ok}


@app.post("/api/task", response_model=TaskCreated)
async def create_task(body: TaskInput) -> TaskCreated:
    chat_id = body.chat_id
    if not chat_id:
        chat = db.create_chat(title=body.instruction[:48].strip() or "New Mission")
        chat_id = chat["id"]
    if body.file_token and not file_uploads.get(body.file_token):
        raise HTTPException(status_code=422, detail="attachment expired")
    # Task 3: per-task allow-list wins; otherwise the global
    # PRIVAGENT_ALLOWED_DOMAINS list; otherwise None (not configured).
    # An unconfigured allow-list is a warning, not an error — the
    # operator is expected to set one before real browsing tasks.
    from .allowlist import effective_allowlist

    effective = effective_allowlist(body.allowed_domains, config.ALLOWED_DOMAINS)
    if not effective:
        logger.warning(
            "no domain allow-list configured for task (set PRIVAGENT_ALLOWED_DOMAINS "
            "or pass allowedDomains); navigation is unrestricted for this task"
        )
    task = hub.new_task(body.instruction, chat_id=chat_id, allowed_domains=effective, long_horizon=body.long_horizon, background=body.background)
    task.file_token = body.file_token
    task.state = "planning"
    _spawn(hub.broadcast_progress(task))
    _spawn(_run_task_later(task.task_id))
    return TaskCreated(taskId=task.task_id, chatId=chat_id)


@app.get("/api/isolation/status")
async def isolation_status() -> dict[str, Any]:
    """Task 3: report the isolation posture honestly.

    ``profileVerified`` is True only when the connected extension
    self-reports that it runs in the isolated agent profile. Chrome
    does not expose the profile directory to extensions, so this is an
    operator-attested flag, not proof — the docs say so. ``cloudSandbox``
    is always False: there is no cloud VM in this design.
    """
    profile_dir = config.AGENT_PROFILE_DIR
    return {
        "profileDir": str(profile_dir),
        "profileDirExists": profile_dir.exists(),
        "profileVerified": bool(hub.extension_profile.get("isolatedProfile")),
        "extensionConnected": bool(hub.extension_sockets),
        "extensionProfile": dict(hub.extension_profile),
        "allowedDomainsConfigured": bool(config.ALLOWED_DOMAINS),
        "allowedDomains": list(config.ALLOWED_DOMAINS),
        "trackerBlocking": "declarativeNetRequest ruleset (best-effort, known tracker hosts only)",
        "cloudSandbox": False,
    }


def _spawn(coro) -> "asyncio.Task[Any]":
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def _run_task_later(task_id: str) -> None:
    await asyncio.sleep(0.08)
    try:
        from .agentLoop import run_task
        await run_task(task_id)
    except Exception as exc:
        task = hub.tasks.get(task_id)
        if task:
            # A cancellation that races with shutdown must not be reported as
            # a failure.
            from .agentLoop import is_cancelled
            cancelled = task.cancelled or is_cancelled(task_id)
            if task.state != "cancelled":
                task.state = "cancelled" if cancelled else "failed"
            task.message = "" if cancelled else "Backend task failed; inspect local diagnostics."
            await hub.broadcast_progress(task)


@app.get("/api/task/{task_id}")
async def get_task(task_id: str) -> dict[str, Any]:
    task = _require(task_id)
    from .privacy import scrub_persistent
    cp = db.get_task_checkpoint(task_id)
    steps = []
    if cp and cp.get("history"):
        steps = db.format_history_steps(cp["history"])
    elif getattr(task, "steps", None):
        steps = task.steps
    return {
        "taskId": task.task_id,
        "instruction": scrub_persistent(task.instruction),
        "taskState": task.state,
        "stepsDone": task.steps_done,
        "message": scrub_persistent(task.message),
        "pending_confirmation": scrub_persistent(task.pending_confirmation),
        # Task 4: the active takeover request, if any (kind/reason/url
        # only — never a secret). The UI shows its banner from this.
        "pending_takeover": task.takeover,
        "screenshot": task.screenshot,
        "plannerMs": task.planner_ms,
        "observeMs": task.observe_ms,
        "actMs": task.act_ms,
        # Task 11: per-step loop timings (durations + counts + action
        # types only — never page text, names, or values).
        "timings": task.timings,
        "intent": task.intent,
        "sessionId": task.session_id,
        "primaryTabId": task.primary_tab_id,
        "childTabIds": task.child_tab_ids,
        "isBrowserTask": task.intent != "NON_BROWSER" if task.intent else True,
        # Task 9: long-horizon / background flags, the task's tab
        # registry, and the persisted checkpoint (step, url, compaction
        # summary, memory proposals awaiting operator confirmation).
        "longHorizon": task.long_horizon,
        "background": task.background,
        "allowedDomains": task.allowed_domains,
        "tabs": task.tabs,
        # Task 14: routing decision (connector / browser / webmcp tool
        # / ucp checkout) — names and reasons only, never content.
        "route": scrub_persistent(task.route),
        "checkpoint": {
            "stepIndex": cp.get("step_index", 0) if cp else 0,
            "lastUrl": cp.get("last_url", "") if cp else "",
            "summary": (cp.get("working_memory") or {}).get("long_horizon_summary") if cp else None,
            "proposals": (cp.get("working_memory") or {}).get("memory_proposals") if cp else None,
        } if cp else None,
        "steps": steps,
    }


@app.post("/api/task/{task_id}/cancel")
async def cancel_task(task_id: str) -> dict[str, str]:
    task = _require(task_id)
    if task.state in TERMINAL_STATES:
        return {"taskState": task.state}

    # Task 9: checkpoint first, then cancel — so a cancelled task can
    # still be resumed from where it stopped. The loop already
    # checkpoints after every step; this only writes when no
    # checkpoint exists yet (cancelled before the first step).
    try:
        from .agentLoop import save_cancel_checkpoint

        last_url = ""
        obs = getattr(task, "last_observation", None)
        if isinstance(obs, dict):
            last_url = str(obs.get("url") or "")
        elif obs is not None:
            last_url = str(getattr(obs, "url", "") or "")
        save_cancel_checkpoint(task_id, task.instruction, task.steps_done, last_url)
    except Exception:
        pass

    # The loop only sees this marker; setting the UI state alone used to leave
    # the agent running and executing further actions.
    from .agentLoop import request_cancel
    request_cancel(task_id)

    task.cancelled = True
    task.state = "cancelled"
    task.pending_confirmation = None
    # Wake a pending confirmation gate and any in-flight extension action so
    # the loop observes cancellation immediately instead of after a timeout.
    task.confirm_decision = False
    task.confirm_event.set()
    # Task 4: a cancel must also resolve a pending takeover, or the loop
    # would wait out the whole takeover timeout.
    task.takeover = None
    task.takeover_decision = False
    task.takeover_event.set()
    # The extension's takeover flag is global: if the loop already
    # exited (or never entered its wait), no TAKEOVER_END would ever
    # arrive and every later task would fail its first observation
    # with TAKEOVER_ACTIVE. A cancel means the operator takes the
    # browser back, so clearing the flag here is correct — but only
    # when no OTHER task is waiting in takeover: clearing unconditionally
    # would let this task's cancel kill another task's genuine manual
    # step (password / payment in progress). Best effort — no socket,
    # no flag to clear.
    other_awaiting = any(
        getattr(t, "task_id", None) != task_id
        and getattr(t, "state", None) == "awaiting_takeover"
        for t in hub.tasks.values()
    )
    if not other_awaiting:
        try:
            await hub.notify_extension({"type": "TAKEOVER_END", "taskId": task_id})
        except Exception:
            pass
    hub.abort_task_actions(task_id)
    if getattr(task, "session_id", None):
        from .session_manager import session_manager
        session_manager.update_status(task.session_id, "cancelled")
    await hub.broadcast_progress(task)
    return {"taskState": "cancelled"}


@app.post("/api/task/{task_id}/pause")
async def pause_task(task_id: str) -> dict[str, str]:
    task = _require(task_id)
    if task.state not in {"running", "planning"}:
        raise HTTPException(409, f"task is {task.state}, cannot pause")
    from .agentLoop import request_pause
    request_pause(task_id)
    task.state = "paused"
    task.message = "Mission paused at the next action boundary."
    await hub.broadcast_progress(task)
    return {"taskState": "paused"}


@app.post("/api/task/{task_id}/resume")
async def resume_task(task_id: str) -> dict[str, str]:
    task = _require(task_id)
    if task.state not in ("paused", "interrupted"):
        raise HTTPException(409, f"task is {task.state}, cannot resume")
    from .agentLoop import request_resume, _pause_events
    is_in_memory_paused = task_id in _pause_events
    request_resume(task_id)
    task.state = "running"
    task.message = "Mission resumed."
    await hub.broadcast_progress(task)
    if not is_in_memory_paused:
        _spawn(_run_task_later(task.task_id))
    return {"taskState": "running"}


@app.post("/api/task/{task_id}/confirm")
async def confirm_task(task_id: str, body: ConfirmInput) -> dict[str, str]:
    task = _require(task_id)
    if task.state != "awaiting_confirmation":
        raise HTTPException(409, f"task is {task.state}, not awaiting_confirmation")
    task.confirm_decision = body.decision in ("approve", "approve_step")
    # Task 12: step-by-step approval — the loop consumes this in the
    # batch gate (no pending_batch is pinned after the approved step).
    # A plain approve or a reject clears any stale flag.
    task.confirm_step_only = body.decision == "approve_step"
    task.pending_confirmation = None
    task.confirm_event.set()
    # Task 10: audit — every confirmation decision, approved or denied.
    try:
        from .audit import append_event as _audit_event

        _audit_event(
            "confirmation_approved" if task.confirm_decision else "confirmation_denied",
            f"confirmation {body.decision} for task {task_id}",
            task_id=task_id,
        )
    except Exception:
        pass
    return {"received": "ok"}


# --- Ask-user (Stream D, RC-1.1 / CONTRACTS §2) ---------------------------
# A task paused in awaiting_input waits for the operator's answer to
# one structured question. These endpoints deliver the answer (or a
# cancel) to the paused task, which resumes from its checkpoint.
# Same auth guard as the confirmation/takeover endpoints above.
class AskUserAnswerInput(BaseModel):
    answer: str


@app.post("/api/task/{task_id}/ask-user/answer")
async def answer_ask_user_endpoint(task_id: str, body: AskUserAnswerInput) -> dict[str, Any]:
    _require(task_id)
    from .agentLoop import answer_ask_user

    if not answer_ask_user(task_id, body.answer):
        raise HTTPException(404, f"task {task_id} is not paused awaiting an answer")
    return {"ok": True, "taskId": task_id}


@app.post("/api/task/{task_id}/ask-user/cancel")
async def cancel_ask_user_endpoint(task_id: str) -> dict[str, Any]:
    _require(task_id)
    from .agentLoop import cancel_ask_user

    if not cancel_ask_user(task_id):
        raise HTTPException(404, f"task {task_id} is not paused awaiting an answer")
    return {"ok": True, "taskId": task_id, "cancelled": True}


# --- Task 4: takeover -------------------------------------------------------
# When the loop reaches a login / payment / OTP / CAPTCHA / 2FA surface it
# stops observing and hands the browser to the operator. These endpoints
# are the operator's side of that handoff: read what is waiting, say
# "I finished it, resume", or cancel the task. All routes are behind the
# security_guard bearer auth (see the middleware above).
@app.get("/api/task/{task_id}/takeover")
async def get_takeover(task_id: str) -> dict[str, Any]:
    task = _require(task_id)
    return {"taskId": task.task_id, "taskState": task.state, "takeover": task.takeover}


@app.post("/api/task/{task_id}/takeover/resume")
async def resume_takeover(task_id: str) -> dict[str, str]:
    task = _require(task_id)
    if task.state != "awaiting_takeover":
        raise HTTPException(409, f"task is {task.state}, not awaiting_takeover")
    # The operator completed the manual step (login / OTP / payment) in
    # the tab. The loop re-observes from scratch on resume; its first
    # post-takeover observation carries no screenshot (see agentLoop).
    task.takeover_decision = True
    task.takeover = None
    task.state = "running"
    task.message = "Takeover complete — resuming."
    task.takeover_event.set()
    await hub.notify_extension({"type": "TAKEOVER_END", "taskId": task_id})
    await hub.broadcast_progress(task)
    return {"taskState": "running"}


@app.post("/api/task/{task_id}/takeover/cancel")
async def cancel_takeover(task_id: str) -> dict[str, str]:
    task = _require(task_id)
    if task.state != "awaiting_takeover":
        raise HTTPException(409, f"task is {task.state}, not awaiting_takeover")
    task.takeover_decision = False
    task.takeover = None
    task.state = "cancelled"
    task.message = "Takeover cancelled by the operator."
    task.takeover_event.set()
    await hub.notify_extension({"type": "TAKEOVER_END", "taskId": task_id})
    await hub.broadcast_progress(task)
    return {"taskState": "cancelled"}


# --- Task 4: credential vault ----------------------------------------------
# Metadata only, always. Values are stored encrypted (Task 2 store) and
# are never returned, logged, or shown in the UI after saving.
@app.post("/api/vault/credentials")
async def add_vault_credential(body: VaultCredentialInput) -> dict[str, Any]:
    from .vault import add_credential

    try:
        meta = add_credential(
            domain=body.domain, kind=body.kind, label=body.label,
            username=body.username, value=body.value,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"stored": True, "credential": meta.to_dict()}


@app.get("/api/vault/credentials")
async def list_vault_credentials() -> dict[str, Any]:
    from .vault import list_credentials

    return {"credentials": [m.to_dict() for m in list_credentials()]}


@app.delete("/api/vault/credentials/{domain}/{kind}/{label}")
async def delete_vault_credential(domain: str, kind: str, label: str) -> dict[str, Any]:
    from .vault import delete_credential

    removed = delete_credential(domain, kind, label)
    if not removed:
        raise HTTPException(status_code=404, detail="no such credential")
    return {"deleted": True}


# --- Task 4: payments (mock-first) ------------------------------------------
# No real card processing. These endpoints expose the configured limit
# and the fail-closed validation the loop uses, and the audit log
# (amount / merchant / last-4 / approval id only — never card details).
@app.get("/api/payments/config")
async def payments_config() -> dict[str, Any]:
    return {
        "provider": "mock",
        "maxPaymentAmount": config.MAX_PAYMENT_AMOUNT,
        "currency": config.PAYMENT_CURRENCY,
        "requiresApproval": True,
        "requiresTakeover": True,
        "note": "Mock provider only. No live Stripe integration exists yet; see docs/CREDENTIALS_PAYMENTS.md.",
    }


@app.post("/api/payments/validate")
async def validate_payment(body: PaymentValidateInput) -> dict[str, Any]:
    from .payments import validate_payment

    decision = validate_payment(
        amount=body.amount,
        currency=body.currency,
        merchant_domain=body.merchant_domain,
        max_amount=config.MAX_PAYMENT_AMOUNT,
        expected_currency=config.PAYMENT_CURRENCY,
    )
    # Task 10: audit — every payment validation attempt (amount /
    # merchant / decision only; never card details).
    try:
        from .audit import append_event as _audit_event

        _audit_event(
            "payment_attempt",
            f"payment validation: {body.amount} {body.currency} at "
            f"{body.merchant_domain} -> {'allowed' if decision.allowed else 'blocked'}"
            f"{'' if decision.allowed else ': ' + (decision.reason or '')}",
        )
    except Exception:
        pass
    return decision.to_dict()


@app.get("/api/payments/audit")
async def payments_audit() -> dict[str, Any]:
    from .payments import read_audit_log

    return {"entries": read_audit_log()}


# --- Task 10: audit log -----------------------------------------------------
# Append-only, hash-chained record of security-relevant events. Behind
# the Task 1 local-auth guard like every other /api route. Use
# GET /api/audit?event=confirmation_denied&limit=50 to filter.
@app.get("/api/audit")
async def get_audit_log(event: Optional[str] = None, limit: int = 100) -> dict[str, Any]:
    from .audit import read_events, verify_chain

    limit = max(1, min(int(limit or 100), 1000))
    ok, broken = verify_chain()
    return {
        "entries": read_events(event=event, limit=limit),
        "chainOk": ok,
        "brokenIndex": broken,
    }


# --- Task 9: scheduled tasks ----------------------------------------------
# Jobs are instructions + a human schedule ("every 6h", "daily 09:00"
# UTC, or a 5-field cron), stored in SQLite. The in-process runner
# claims due jobs and runs them as normal background tasks — through
# the SAME gates as interactive tasks (allow-list, confirmation,
# takeover, payment limits). A scheduled run that needs the operator
# halts in awaiting_confirmation / awaiting_takeover; it never
# self-approves. The runner is best-effort: see docs/MEMORY_LONG_HORIZON.md.
class ScheduledJobInput(BaseModel):
    instruction: str = Field(min_length=1, max_length=config.MAX_INSTRUCTION_CHARS)
    schedule: str = Field(min_length=1, max_length=64)
    allowed_domains: Optional[list[str]] = Field(default=None, alias="allowedDomains")
    long_horizon: bool = Field(default=False, alias="longHorizon")
    # Stream A: the chat the job was created from (direct API callers
    # only; chat-created jobs go through agentLoop). The run's
    # completion is posted back into this chat only.
    conversation_id: Optional[str] = Field(default=None, alias="conversationId")
    model_config = {"populate_by_name": True}


@app.post("/api/scheduled", status_code=201)
async def create_scheduled_job(body: ScheduledJobInput) -> dict[str, Any]:
    from .scheduler import create_job

    try:
        return create_job(
            body.instruction, body.schedule,
            allowed_domains=body.allowed_domains,
            long_horizon=body.long_horizon,
            conversation_id=body.conversation_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/scheduled")
async def list_scheduled_jobs() -> dict[str, Any]:
    from .scheduler import list_jobs

    return {"jobs": [_public_job(job) for job in list_jobs()]}


@app.delete("/api/scheduled/{job_id}")
async def delete_scheduled_job(job_id: str) -> dict[str, bool]:
    from .scheduler import delete_job

    if not delete_job(job_id):
        raise HTTPException(status_code=404, detail="scheduled job not found")
    return {"deleted": True}


@app.post("/api/scheduled/{job_id}/run-now")
async def run_scheduled_job_now(job_id: str) -> dict[str, Any]:
    from .scheduler import JobAlreadyRunning, get_job, start_job

    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="scheduled job not found")
    try:
        task_id, _task = start_job(job)
    except JobAlreadyRunning as exc:
        # Phase 1.7 (S1-F6): a run is already in flight for this job
        # — refuse the duplicate instead of executing twice.
        detail: dict[str, Any] = {
            "message": f"scheduled job {job_id} is already running"}
        if exc.task_id:
            detail["taskId"] = exc.task_id
        raise HTTPException(status_code=409, detail=detail)
    record = hub.tasks.get(task_id)
    if record is not None:
        await hub.broadcast_progress(record)
    return {"taskId": task_id}


@app.patch("/api/scheduled/{job_id}")
async def update_scheduled_job(job_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Edit / pause / resume / cancel a scheduled job (Stream C, task 6).

    Body: {"instruction"?, "schedule"?, "status"?} — status is
    active | paused | cancelled. A new schedule recomputes next_run_at.
    """
    from .scheduler import get_job, set_job_status, update_job

    job = get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="scheduled job not found")
    try:
        if isinstance(body, dict) and body.get("status"):
            set_job_status(job_id, str(body["status"]))
        if isinstance(body, dict) and (body.get("instruction") is not None or body.get("schedule") is not None):
            updated = update_job(
                job_id,
                instruction=body.get("instruction"),
                schedule=body.get("schedule"),
            )
            if updated is None:
                raise HTTPException(status_code=404, detail="scheduled job not found")
            job = updated
        else:
            job = get_job(job_id) or job
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _public_job(job)


@app.get("/api/scheduled/{job_id}/runs")
async def list_scheduled_job_runs(job_id: str) -> dict[str, Any]:
    """Observation history for a scheduled job (Phase 2 item 2.11,
    P2-25 / S7-5/10) — the series the watch card and the 2.20 charts
    render from. Runs are oldest first; ``baseline`` is the earliest
    run, never the latest and never a single stored state: a watch
    that has never alerted still has a baseline (its first read).
    A job with no runs yet returns an empty series and a null
    baseline."""
    from .scheduler import get_job

    job = get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="scheduled job not found")
    runs = db.list_observation_runs(job_id)
    return {"job_id": job_id, "baseline": runs[0] if runs else None,
            "runs": runs}


@app.get("/api/scheduled/{job_id}/runs/{run_id}/export")
async def export_scheduled_job_run(
    job_id: str, run_id: str, format: str = "md"
) -> dict[str, Any]:
    """Export ONE scheduled observation run as a versioned artifact
    (Phase 3, item 3.4): a Markdown run report or a CSV field/value
    report (run metadata, baseline vs current, condition verdict,
    observation text/price). Published through the same atomic
    versioned step as research artifacts — a re-export of the same
    run+format becomes v(n+1) and supersedes v(n)."""
    from .monitoring_export import ExportNotFoundError, export_scheduled_run

    fmt = (format or "").lower().strip(".")
    if fmt not in ("md", "csv"):
        raise HTTPException(
            status_code=422, detail="format must be md or csv for a run export"
        )
    try:
        return export_scheduled_run(job_id, run_id, fmt)
    except ExportNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    """A scheduled job with IST display times (Stream C, R-11).

    Storage stays UTC epoch; every display time is IST with the offset
    stated, per contract §3.
    """
    from .monitoring_scheduler import format_ist_short

    out = dict(job)
    out["next_run_ist"] = format_ist_short(job.get("next_run_at"))
    out["last_run_ist"] = format_ist_short(job.get("last_run_at"))
    out["last_outcome_at_ist"] = format_ist_short(job.get("last_run_outcome_at"))
    return out


# --- Stream C: monitoring events (missed-event pull + outbox) ---------
# Contract §3: GET /api/monitoring/events?since=&unread=true returns
# stored events; the frontend calls it on connect and marks them read
# via POST /api/monitoring/events/{id}/read. An event is not
# "delivered" until a client acknowledges it or this pull returns it —
# the pull marks the returned rows delivered (notification_sent=1,
# delivered_at=now); `acknowledged` stays 0 until read, which is what
# the unread badge counts.
@app.get("/api/monitoring/events")
async def list_monitoring_events(since: Optional[str] = None, unread: bool = False,
                                 limit: int = 100) -> dict[str, Any]:
    from .monitoring_scheduler import (
        count_unread_events,
        list_unread_events,
        mark_events_delivered,
    )

    since_ts: float | None = None
    if since:
        try:
            since_ts = float(since)
        except ValueError:
            try:
                from datetime import datetime

                since_ts = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()
            except ValueError:
                raise HTTPException(status_code=422, detail="since must be an epoch or ISO-8601 time") from None
    events = list_unread_events(
        since=since_ts, unread_only=unread, limit=max(1, min(int(limit), 500)),
    )
    # The pull itself counts as delivery (contract §3).
    mark_events_delivered([e["id"] for e in events])
    return {"events": events, "unread": count_unread_events()}


@app.post("/api/monitoring/events/{event_id}/read")
async def mark_monitoring_event_read(event_id: str) -> dict[str, bool]:
    from .monitoring_scheduler import mark_event_read

    if not mark_event_read(event_id):
        raise HTTPException(status_code=404, detail="event not found")
    return {"ok": True}


@app.get("/api/monitoring/missions/{mission_id}")
async def get_monitoring_mission(mission_id: str) -> dict[str, Any]:
    """Full watch detail for the watch card (Stream C, task 6).

    Source URL, condition, next check (UTC + IST), baseline
    observation, latest observation, alert history. Baseline is the
    earliest stored observation excerpt; latest is the stored state
    from the most recent check.
    """
    from .monitoring_scheduler import format_ist_short

    db.init_db()
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="mission not found")
        mission = dict(row)
        events = [
            {**dict(r), "diff_data": json.loads(r["diff_data"] or "{}"),
             "detected_ist": format_ist_short(r["detected_at"])}
            for r in conn.execute(
                "SELECT * FROM monitoring_events WHERE mission_id=? ORDER BY detected_at DESC LIMIT 20",
                (mission_id,),
            ).fetchall()
        ]
    mission["condition_params"] = json.loads(mission.get("condition_params") or "{}")
    try:
        latest_state = json.loads(mission.pop("last_state_json") or "{}")
    except Exception:
        latest_state = {}
    mission.pop("last_state_hash", None)
    mission["next_run_ist"] = format_ist_short(mission.get("next_run_at"))
    mission["last_run_ist"] = format_ist_short(mission.get("last_run_at"))
    mission["last_alert_ist"] = format_ist_short(mission.get("last_alert_at"))
    # Baseline: the earliest event's before-excerpt, else the latest
    # state (a watch that never alerted has only ever seen one state).
    baseline_text = ""
    baseline_price = None
    if events:
        earliest = events[-1]
        baseline_text = (earliest.get("diff_data") or {}).get("before") or ""
        baseline_price = (earliest.get("diff_data") or {}).get("old_price")
    latest = {
        "text": (latest_state.get("text") or "")[:500],
        "price": latest_state.get("price"),
        "elements": (latest_state.get("elements") or [])[:10],
    }
    mission["baseline"] = {"text": (baseline_text or latest["text"])[:500], "price": baseline_price}
    mission["latest"] = latest
    mission["events"] = events
    return mission


def _parse_export_ts(raw: Optional[str], name: str) -> Optional[float]:
    """A from/to query value: epoch seconds or ISO-8601, else 422."""
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        from datetime import datetime

        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=f"{name} must be an epoch or ISO-8601 time",
        ) from None


@app.get("/api/monitoring/{mission_id}/history/export")
async def export_monitoring_history_endpoint(
    mission_id: str,
    format: str = "xlsx",
    from_: Optional[str] = Query(default=None, alias="from"),
    to: Optional[str] = None,
) -> dict[str, Any]:
    """Export a monitoring mission's event history as a versioned
    artifact (Phase 3, item 3.4): XLSX (one row per event) or CSV
    (the same rows). Published through the same atomic versioned
    step as research artifacts — a re-export of the same
    mission+format becomes v(n+1) and supersedes v(n). Histories
    over the row cap (5000) require a from/to window; without one
    the export is refused with 422."""
    from .monitoring_export import (
        ExportNotFoundError,
        HistoryTooLargeError,
        export_monitoring_history,
    )

    fmt = (format or "").lower().strip(".")
    if fmt not in ("xlsx", "csv"):
        raise HTTPException(
            status_code=422, detail="format must be xlsx or csv for a history export"
        )
    try:
        return export_monitoring_history(
            mission_id,
            fmt,
            from_ts=_parse_export_ts(from_, "from"),
            to_ts=_parse_export_ts(to, "to"),
        )
    except ExportNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except HistoryTooLargeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _require(task_id: str):
    task = hub.tasks.get(task_id)
    if task is not None:
        return task
    # Restore from SQLite task_checkpoints if task was saved but pruned from memory
    try:
        from . import db
        from .hub import TaskRecord
        cp = db.get_task_checkpoint(task_id)
        if cp:
            sess_id = cp.get("session_id")
            primary_tab = None
            child_tabs = []
            if sess_id:
                sess_data = db.get_browser_session(sess_id)
                if sess_data:
                    primary_tab = sess_data.get("primary_tab_id")
                    child_tabs = sess_data.get("child_tab_ids", [])
            # A checkpoint alone only proves progress, not completion. Derive the
            # restored state from the recorded final agent message instead of
            # assuming "completed" whenever step_index > 0 (which used to report
            # crashed/interrupted tasks as successful).
            state = "interrupted"
            message = (
                f"Backend restarted before this task finished; "
                f"progress preserved at step {cp.get('step_index', 0)}."
            )
            wm = cp.get("working_memory") or {}
            # REVIEW (Task 9 audit): the loop now records its terminal
            # outcome in the checkpoint (final_state). Trust it first:
            # the message heuristic below cannot see scheduled tasks
            # (they have no chat), so they used to come back as
            # "interrupted" even when they had completed. Also restore
            # the allow-list, long-horizon flag, background flag and
            # tab registry the loop checkpointed — without the
            # allow-list a resumed task would run unrestricted.
            final_state = wm.get("final_state")
            if final_state in ("completed", "failed", "cancelled", "blocked"):
                state = final_state
                message = (
                    f"Task {final_state} before the backend restarted; "
                    f"progress preserved at step {cp.get('step_index', 0)}."
                    if final_state != "completed"
                    else "Task completed."
                )
            chat = None
            if cp.get("conversation_id"):
                try:
                    chat = db.get_chat(cp["conversation_id"])
                except Exception:
                    chat = None
            messages = (chat or {}).get("messages") or []
            last_agent = next(
                (m for m in reversed(messages) if m.get("role") == "agent"), None
            )
            if last_agent:
                evidence = (last_agent.get("evidence") or "").lower()
                if evidence.startswith("completed"):
                    state = "completed"
                    message = last_agent.get("content") or "Task completed."
                elif last_agent.get("content"):
                    message = last_agent["content"]
            restored = TaskRecord(
                task_id=task_id,
                instruction=cp.get("working_memory", {}).get("instruction") or "Task",
                chat_id=cp.get("conversation_id"),
                state=state,
                steps_done=cp.get("step_index", 0),
                message=message,
                session_id=sess_id,
                primary_tab_id=primary_tab,
                child_tab_ids=child_tabs,
                allowed_domains=list(wm["allowed_domains"]) if isinstance(wm.get("allowed_domains"), list) else None,
                long_horizon=bool(wm.get("long_horizon")),
                background=bool(wm.get("background")),
                tabs=[dict(t) for t in (wm.get("tabs") or []) if isinstance(t, dict)],
            )
            hub.tasks[task_id] = restored
            return restored
    except Exception:
        pass
    raise HTTPException(404, "task not found")


# ---------------------------------------------------------------------------
# Artifact Deliverables & Storage API
# ---------------------------------------------------------------------------

ARTIFACTS_DIR = (Path(__file__).resolve().parents[1] / "data" / "artifacts").resolve()
ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)


def _verify_artifact_file(art: dict[str, Any], file_path: Path) -> None:
    """3.5 O3: verify a file on disk against its artifact row before
    serving it. The sha256 + size stored at registration (computed
    from the file itself — see ``loop_research._file_sha256_and_size``)
    must still match: a mismatch means the file was changed or
    replaced after registration, and serving it would hand out bytes
    no record vouches for. Raises HTTP 409; nothing is served.
    Legacy rows with no stored hash skip the hash check; rows with
    no stored size skip the size check."""
    stored_size = int(art.get("file_size_bytes") or 0)
    if stored_size and file_path.stat().st_size != stored_size:
        raise HTTPException(
            status_code=409,
            detail="Artifact file on disk does not match its record (size changed)",
        )
    stored_sha = art.get("sha256")
    if stored_sha:
        digest = hashlib.sha256()
        with file_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != stored_sha:
            raise HTTPException(
                status_code=409,
                detail="Artifact file on disk does not match its record (content changed)",
            )


@app.get("/api/tasks/{task_id}/artifacts")
async def get_task_artifacts(task_id: str) -> list[dict[str, Any]]:
    return db.list_task_artifacts(task_id)


@app.get("/api/chats/{chat_id}/artifacts")
async def get_chat_artifacts(chat_id: str) -> list[dict[str, Any]]:
    return db.list_conversation_artifacts(chat_id)


@app.get("/api/artifacts")
async def list_all_artifacts(
    format: Optional[str] = None,
    conversation_id: Optional[str] = None,
    job_id: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    sort: str = "newest",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Global artifacts list (3.1): every deliverable in the workspace,
    paged, filterable, and guaranteed live — rows whose file no longer
    exists on disk are never returned or counted (see
    ``db.list_artifacts``). ``sort`` is newest|oldest|name|size."""
    try:
        return db.list_artifacts(
            file_format=format,
            conversation_id=conversation_id,
            job_id=job_id,
            status=status,
            q=q,
            sort=sort,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/api/artifacts/{artifact_id}")
async def get_artifact_metadata(artifact_id: str) -> dict[str, Any]:
    art = db.get_artifact(artifact_id)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return art


@app.get("/api/artifacts/{artifact_id}/download")
async def download_artifact(artifact_id: str) -> FileResponse:
    art = db.get_artifact(artifact_id)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")

    file_path = Path(art.get("filepath", "")).resolve()

    # Path traversal validation: file must reside strictly inside ARTIFACTS_DIR
    try:
        file_path.relative_to(ARTIFACTS_DIR)
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied: path traversal attempt")

    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Artifact file not found on disk")

    # 3.5 O3: refuse to serve a file whose bytes no longer match its row.
    _verify_artifact_file(art, file_path)

    # 3.5 O4: the stored filename is interpolated into the
    # Content-Disposition header — validate it with the same rules as
    # the 3.3 PATCH rename before serving under it.
    safe_name = _validated_disposition_filename(art)

    return FileResponse(
        path=str(file_path),
        media_type=art["mime_type"],
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# 3.5 O4: MIME types the preview endpoint may serve inline. Everything
# else — including text/html (never inline: an attacker-controlled
# artifact rendered as a page in this origin could run script) and
# the office formats browsers cannot render natively — is served as
# an attachment. SVG is deliberately absent: it is scriptable XML.
_PREVIEW_INLINE_MIME_ALLOWLIST = frozenset({
    "application/pdf",
    "text/plain",
    "text/csv",
    "text/markdown",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
})


def _validated_disposition_filename(art: dict[str, Any]) -> str:
    """Validate the stored filename before it is interpolated into a
    Content-Disposition header (3.5 O4).

    Reuses the 3.3 PATCH rename refusal rules — basename only, no
    separators, no NUL — plus no CR, LF or double-quote (header /
    CRLF injection). A bad stored name is REFUSED (422): the file is
    never served under an unsafe name, and the raw name never reaches
    a response header."""
    name = str(art.get("filename") or "")
    if (
        not name
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or "\r" in name
        or "\n" in name
        or '"' in name
        or Path(name).name != name
        or name in (".", "..")
    ):
        raise HTTPException(
            status_code=422, detail="Artifact filename is unsafe to serve"
        )
    return name


@app.get("/api/artifacts/{artifact_id}/preview")
async def preview_artifact(artifact_id: str) -> FileResponse:
    art = db.get_artifact(artifact_id)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")

    file_path = Path(art.get("filepath", "")).resolve()

    # Path traversal validation: file must reside strictly inside ARTIFACTS_DIR
    try:
        file_path.relative_to(ARTIFACTS_DIR)
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied: path traversal attempt")

    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Artifact file not found on disk")

    # 3.5 O3: same integrity check as download — a preview serves the
    # same bytes, so a tampered file must not render either.
    _verify_artifact_file(art, file_path)

    # 3.5 O4: inline ONLY for the MIME allow-list; text/html (and
    # everything not listed) is an attachment, so a rendered artifact
    # can never execute script in this origin. CSP sandbox + nosniff
    # apply to every preview response.
    safe_name = _validated_disposition_filename(art)
    mime = (art.get("mime_type") or "application/octet-stream").split(";")[0].strip().lower()
    disposition = "inline" if mime in _PREVIEW_INLINE_MIME_ALLOWLIST else "attachment"
    return FileResponse(
        path=str(file_path),
        media_type=art["mime_type"],
        headers={
            "Content-Disposition": f'{disposition}; filename="{safe_name}"',
            "Content-Security-Policy": "sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


class ArtifactRenameInput(BaseModel):
    """PATCH /api/artifacts/{id} body (3.3): rename only — a new
    title and/or a new filename. Anything else (format, version,
    status, logical key) is not renamable through this endpoint."""

    title: Optional[str] = None
    filename: Optional[str] = None


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so a rename survives a crash.
    Durability is best-effort (like the audit log's never-raise
    rule): a failed fsync must not turn a completed rename into a
    500 — the rename itself already happened via os.replace."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


class ArtifactReexportInput(BaseModel):
    """POST /api/artifacts/{id}/re-export body (3.5 O2/O6): the target
    format. Aliases are canonicalised; anything outside the supported
    set is a 400, never a silent render in another format."""

    format: str


# 3.5 O2: canonical deliverable formats for re-export. Aliases map to
# these; anything else is rejected with HTTP 400.
_REEXPORT_FORMAT_ALIASES = {
    "doc": "docx", "word": "docx", "document": "docx",
    "ppt": "pptx", "presentation": "pptx", "slides": "pptx",
    "xls": "xlsx", "excel": "xlsx", "spreadsheet": "xlsx",
    "md": "markdown", "htm": "html", "text": "txt",
}
_REEXPORT_FORMATS = {
    "docx": (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "pdf": (".pdf", "application/pdf"),
    "pptx": (".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "xlsx": (".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "csv": (".csv", "text/csv; charset=utf-8"),
    "markdown": (".md", "text/markdown; charset=utf-8"),
    "html": (".html", "text/html; charset=utf-8"),
    "txt": (".txt", "text/plain; charset=utf-8"),
}


@app.post("/api/artifacts/{artifact_id}/re-export")
async def reexport_artifact(artifact_id: str, payload: ArtifactReexportInput) -> dict[str, Any]:
    """Re-render an artifact's stored research package in another
    supported format (3.5 O2/O6).

    The new file is a new version in the target format's chain
    (``task_id:<format>``) via the same versioned registration as a
    fresh render, so a re-export of the same format supersedes the
    previous version. An unknown format returns HTTP 400; a missing
    artifact or a task with no stored research package returns 404.
    Rendering still goes through ``render_artifact`` (3.2 scrub +
    byte-scan) and the read-back gate — a failed read-back is a 422,
    not a registered artifact."""
    from .loop_research import (
        _file_sha256_and_size,
        _versioned_filename,
        register_rendered_artifact,
        verify_rendered_artifact,
    )
    from .research.models import ResearchKnowledgePackage
    from .research.renderers import render_artifact

    raw_fmt = (payload.format or "").lower().strip(" .")
    canon_fmt = _REEXPORT_FORMAT_ALIASES.get(raw_fmt, raw_fmt)
    if canon_fmt not in _REEXPORT_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported deliverable format: {payload.format!r} "
            f"(supported: {', '.join(sorted(_REEXPORT_FORMATS))})",
        )
    art = db.get_artifact(artifact_id)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    pkg_row = db.get_latest_package_for_task(str(art.get("task_id") or ""))
    if not pkg_row or not pkg_row.get("data"):
        raise HTTPException(
            status_code=404,
            detail="No stored research package for this artifact's task — it cannot be re-exported",
        )
    try:
        pkg = ResearchKnowledgePackage.from_dict(pkg_row["data"])
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Stored research package is unreadable: {exc}") from exc
    task_id = str(art.get("task_id") or "")
    logical_key = f"{task_id}:{canon_fmt}"
    current = db.get_current_artifact(task_id, canon_fmt, logical_key=logical_key)
    version = (current["version"] + 1) if current else 1
    parent_id = current["artifact_id"] if current else None
    ext, mime = _REEXPORT_FORMATS[canon_fmt]
    clean_slug = re.sub(r"[^a-zA-Z0-9_\-]", "_", (pkg.topic.title or "Research_Report").strip())[:40] or "Research_Report"
    artifacts_dir = ARTIFACTS_DIR / task_id
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    out_file = artifacts_dir / _versioned_filename(clean_slug, version, ext)
    try:
        render_artifact(pkg, canon_fmt, str(out_file))
    except ValueError as exc:  # pragma: no cover — format validated above
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    verified, verify_detail = verify_rendered_artifact(str(out_file), canon_fmt, pkg)
    if not verified:
        out_file.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail=f"read-back verification failed: {verify_detail}")
    # 3.5 O3: hash/size measured right after the read-back gate —
    # registration must match them.
    _verified_sha256, _verified_size = _file_sha256_and_size(out_file)
    record = register_rendered_artifact(
        task_id=task_id,
        conversation_id=str(art.get("conversation_id") or "default"),
        out_file=out_file,
        file_format=canon_fmt,
        mime_type=mime,
        title=f"{pkg.topic.title} ({canon_fmt.upper()})",
        summary=f"Re-export of {art.get('filename')} in {canon_fmt.upper()} format.",
        metadata={
            "sources_count": len(pkg.sources),
            "claims_count": len(pkg.claims),
            "tables_count": len(pkg.tables),
            "read_back_verified": True,
            "read_back_detail": verify_detail,
            "reexport_of": artifact_id,
        },
        logical_key=logical_key,
        version=version,
        parent_artifact_id=parent_id,
        job_id=art.get("job_id") or None,
        run_id=task_id,
        expected_sha256=_verified_sha256,
        expected_size=_verified_size,
    )
    return record


@app.get("/api/artifacts/{artifact_id}/versions")
async def get_artifact_versions(artifact_id: str) -> dict[str, Any]:
    """Version history of one artifact's chain (3.5 O6): every row
    sharing its logical key, newest first, superseded versions
    included with their status. 404 when the artifact is unknown."""
    versions = db.list_artifact_versions(artifact_id)
    if versions is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return {"artifact_id": artifact_id, "versions": versions}


@app.get("/api/artifacts/by-task/{task_id}/{file_format}")
async def get_artifact_by_format(
    task_id: str, file_format: str, version: Optional[int] = None
) -> dict[str, Any]:
    """Resolve an artifact by (task_id, format, version) (3.3).

    ``version`` omitted resolves the current version; an explicit
    version resolves that version, superseded ones included, and a
    pre-3.3 deterministic id (``art_<task>_<format>``) still
    resolves as v1 — old references never go dangling."""
    art = db.get_artifact_by_task_format_version(task_id, file_format, version)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return art


@app.delete("/api/artifacts/{artifact_id}")
async def delete_artifact_endpoint(artifact_id: str) -> dict[str, Any]:
    """Delete an artifact's row AND its file together (3.3).

    The tombstone is an ``artifact_deleted`` event in the
    append-only, hash-chained audit log (``app.audit`` — the same
    pattern as auth failures and confirmation decisions), readable
    at GET /api/audit?event=artifact_deleted. No new audit table:
    the log already is the tamper-evident record."""
    art = db.get_artifact(artifact_id)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    deleted = db.delete_artifact_and_file(artifact_id)
    if deleted is None:  # pragma: no cover — row existed above
        raise HTTPException(status_code=404, detail="Artifact not found")
    from .audit import append_event

    append_event(
        "artifact_deleted",
        f"artifact {artifact_id} deleted "
        f"(file {art.get('filename')!r}, version {art.get('version')})",
        actor="operator",
        task_id=art.get("task_id") or None,
    )
    return {
        "deleted": artifact_id,
        "filename": art.get("filename"),
        "version": art.get("version"),
        "file_deleted": bool(deleted.get("file_deleted")),
        "audit_event": "artifact_deleted",
    }


@app.patch("/api/artifacts/{artifact_id}")
async def rename_artifact_endpoint(
    artifact_id: str, payload: ArtifactRenameInput
) -> dict[str, Any]:
    """Rename an artifact (3.3): new title and/or new filename.

    The file move is atomic (``os.replace`` + directory fsync, the
    same pattern as the cumulative writer) and the row update is
    rolled back together with the file if either half fails, so a
    rename can never leave the row pointing at the old name or the
    file at a name the row does not know. The 3.2 byte-scan still
    applies: the renamed file is scanned, and a hit rolls the
    rename back instead of publishing a flagged file under a new
    name. A superseded version cannot be renamed (409) — renaming
    must not resurrect an old version — and the extension may not
    change: a rename is not a reformat."""
    from .privacy import classify_sensitivity, scrub_persistent, Sensitivity
    from .research.artifact_privacy import (
        ArtifactBlockedError,
        check_rendered_artifact,
    )

    new_title = (payload.title or "").strip() or None
    new_filename = (payload.filename or "").strip() or None
    if new_title is None and new_filename is None:
        raise HTTPException(status_code=422, detail="Nothing to rename: provide title and/or filename")
    art = db.get_artifact(artifact_id)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    if art.get("status") == "superseded":
        raise HTTPException(
            status_code=409, detail="Cannot rename a superseded artifact version"
        )
    if new_title is not None:
        new_title = scrub_persistent(new_title)
        if not new_title:
            raise HTTPException(status_code=422, detail="Title is empty after sanitization")

    current_filename = str(art.get("filename") or "")
    src_path: Optional[Path] = None
    dst_path: Optional[Path] = None
    if new_filename is not None and new_filename != current_filename:
        # Basename only: no separators, no dot-dots, no NUL.
        if (
            "/" in new_filename
            or "\\" in new_filename
            or "\x00" in new_filename
            or Path(new_filename).name != new_filename
            or new_filename in (".", "..")
        ):
            raise HTTPException(status_code=422, detail="Filename must be a plain file name")
        if Path(new_filename).suffix.lower() != Path(current_filename).suffix.lower():
            raise HTTPException(
                status_code=422,
                detail="Rename keeps the file format: the extension may not change",
            )
        if classify_sensitivity(new_filename) >= Sensitivity.RESTRICTED_PII:
            raise HTTPException(
                status_code=422, detail="Filename cannot contain credentials or PII"
            )
        src_path = Path(str(art.get("filepath") or "")).resolve()
        try:
            src_path.relative_to(ARTIFACTS_DIR)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied: path traversal attempt")
        if not src_path.exists() or not src_path.is_file():
            raise HTTPException(status_code=404, detail="Artifact file not found on disk")
        # A rename stays in the same directory: only the name
        # changes, never the location.
        dst_path = src_path.with_name(new_filename).resolve()
        try:
            dst_path.relative_to(ARTIFACTS_DIR)
        except ValueError:  # pragma: no cover — basename check above
            raise HTTPException(status_code=403, detail="Access denied: path traversal attempt")
        if dst_path.exists():
            raise HTTPException(status_code=409, detail="An artifact file with that name already exists")

    moved = False
    if dst_path is not None and src_path is not None:
        os.replace(src_path, dst_path)
        moved = True
        _fsync_dir(ARTIFACTS_DIR)
        # 3.2 byte-scan, applied to the renamed file: a rename must
        # not become a way to publish a flagged file under a new
        # name. Content is unchanged by a rename, so a hit means
        # the file was already flagged — roll the rename back.
        try:
            check_rendered_artifact(str(dst_path))
        except ArtifactBlockedError as exc:
            os.replace(dst_path, src_path)
            _fsync_dir(ARTIFACTS_DIR)
            raise HTTPException(
                status_code=422, detail=f"Renamed file failed the content safety scan: {exc}"
            ) from exc
        except Exception:
            # Scan I/O failure, etc.: same rollback, real error kept.
            os.replace(dst_path, src_path)
            _fsync_dir(ARTIFACTS_DIR)
            raise
    try:
        updated = db.rename_artifact(
            artifact_id,
            title=new_title,
            filename=new_filename,
            filepath=str(dst_path) if dst_path is not None else None,
            file_size_bytes=dst_path.stat().st_size if dst_path is not None else None,
        )
    except ValueError as exc:
        # Superseded in a race with the pre-check above.
        if moved and dst_path is not None and src_path is not None:
            os.replace(dst_path, src_path)
            _fsync_dir(ARTIFACTS_DIR)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:  # pragma: no cover — row existed above
        if moved and dst_path is not None and src_path is not None:
            os.replace(dst_path, src_path)
            _fsync_dir(ARTIFACTS_DIR)
        raise HTTPException(status_code=404, detail="Artifact not found") from exc
    except Exception:
        # Gateway review (3.3): any other DB failure must roll the
        # file move back too, or the row would point at a name the
        # file no longer has. Re-raised, not masked: the real error
        # belongs in the 500, not a generic message.
        if moved and dst_path is not None and src_path is not None:
            os.replace(dst_path, src_path)
            _fsync_dir(ARTIFACTS_DIR)
        raise
    from .audit import append_event

    append_event(
        "artifact_renamed",
        f"artifact {artifact_id} renamed to "
        f"{(new_filename or current_filename)!r}",
        actor="operator",
        task_id=art.get("task_id") or None,
    )
    return updated


# L1: the WebSocket subprotocol the browser clients offer alongside
# the operator token: ["privagent.v1", <token>]. The token is the
# second offered protocol value — it is CHECKED, never selected, so
# it is not reflected in the handshake; the server selects only the
# fixed marker (see _ws_accept). The operator token is hex, which is
# a valid subprotocol token.
_WS_SUBPROTOCOL = "privagent.v1"


def _ws_token_valid(ws: WebSocket) -> bool:
    """Check the operator token on a websocket handshake, from any
    transport a client can actually send.

    L1: ``?token=`` is NOT accepted here any more — query strings land
    in server access logs, browser history, and Referer headers, and
    the query form now exists only for artifact GETs (see
    security_guard). Browser clients send the token as a
    ``Sec-WebSocket-Protocol`` value (offered as
    ["privagent.v1", <token>] — the token is only ever *checked*,
    never selected as the accepted subprotocol, so it is not reflected
    in the handshake); non-browser clients use ``Authorization:
    Bearer``. Any one valid candidate passes; a missing token never
    does.
    """
    candidates: list[str] = []
    auth = ws.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        candidates.append(auth[7:].strip())
    for part in (ws.headers.get("sec-websocket-protocol") or "").split(","):
        part = part.strip()
        if part:
            candidates.append(part)
    return any(verify_token(candidate) for candidate in candidates)


def _ws_accept_subprotocol(ws: WebSocket) -> str | None:
    """The subprotocol to select on accept, or None.

    A browser that offers protocols REQUIRES the server to select one
    — accepting with no selection fails the handshake. Select the
    fixed marker when the client offered it; the token value is never
    selected (it would be reflected in the handshake response).
    """
    offered = {
        part.strip()
        for part in (ws.headers.get("sec-websocket-protocol") or "").split(",")
    }
    return _WS_SUBPROTOCOL if _WS_SUBPROTOCOL in offered else None


@app.websocket("/ws/extension")
async def ws_extension(ws: WebSocket) -> None:
    # C3: a token is required unconditionally. An allow-listed Origin
    # is an additional check, never a substitute for the token — any
    # page served from localhost (or any extension id) could otherwise
    # drive the relay with no token at all. There is no first-run
    # pairing exception: without a stored operator token the socket
    # closes 1008 and the extension/UI must tell the operator to pair
    # (token from backend/scripts/print_local_token.py, stored as
    # privagentLocalToken in the extension / privagentLocalToken in
    # the web UI's localStorage — see src/auth.ts).
    if not _origin_allowed(ws.headers.get("origin")):
        await ws.close(code=1008, reason="origin not allowed")
        return
    if not _ws_token_valid(ws):
        await ws.close(code=1008, reason="missing or invalid local auth token — pair the operator token first")
        return
    await ws.accept(subprotocol=_ws_accept_subprotocol(ws))
    hub.set_extension(ws)
    try:
        while True:
            msg = await ws.receive_json()
            if not isinstance(msg, dict):
                continue
            # Task 3: the extension self-reports its profile on connect
            # (HELLO). Chrome does not expose the profile directory to
            # extensions, so this is operator-attested, not verified —
            # see /api/isolation/status.
            if msg.get("type") == "HELLO":
                profile = msg.get("profile") or {}
                if isinstance(profile, dict):
                    hub.set_extension_profile(profile)
                continue
            if msg.get("type") != "RESULT":
                continue
            action_id = msg.get("taskId")
            payload = msg.get("payload")
            if isinstance(action_id, str) and isinstance(payload, dict):
                hub.resolve_action(action_id, payload)
            else:
                logger.warning("dropped malformed RESULT message")
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 — never crash the socket handler
        logger.exception("extension websocket failed")
    finally:
        hub.drop_extension(ws)


@app.websocket("/ws/client")
async def ws_client(ws: WebSocket) -> None:
    # C3: same unconditional token gate as /ws/extension (see above).
    if not _origin_allowed(ws.headers.get("origin")):
        await ws.close(code=1008, reason="origin not allowed")
        return
    if not _ws_token_valid(ws):
        await ws.close(code=1008, reason="missing or invalid local auth token — pair the operator token first")
        return
    await ws.accept(subprotocol=_ws_accept_subprotocol(ws))
    hub.client_sockets.append(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    except (ConnectionResetError, BrokenPipeError, OSError):
        pass
    except Exception:  # noqa: BLE001
        logger.exception("client websocket failed")
    finally:
        if ws in hub.client_sockets:
            hub.client_sockets.remove(ws)

# Local control-center surfaces share the application's origin guard.
from .control_center import router as control_center_router
app.include_router(control_center_router)

from .mcp.api import router as mcp_router
app.include_router(mcp_router)
from .capabilities_api import router as capabilities_router
app.include_router(capabilities_router)
from .memory.api import router as memory_router
app.include_router(memory_router)
from .long_memory import router as long_memory_router
app.include_router(long_memory_router)
from .email_api import router as email_router
app.include_router(email_router)
