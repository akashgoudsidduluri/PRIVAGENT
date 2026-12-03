/**
 * Local operator auth for the web UI (Task 1).
 *
 * The backend requires `Authorization: Bearer <token>` on every
 * /api/* route (except /api/health). The token is a single local
 * operator secret — see backend/app/auth.py and the README security
 * section. It is NOT a user account and must never be committed.
 *
 * First run (manual step, once):
 *   1. Start the backend, then read the token from the backend dir:
 *        venv\Scripts\python.exe scripts\print_local_token.py   (Windows)
 *        ./venv/bin/python scripts/print_local_token.py          (Linux/macOS)
 *      (or use the PRIVAGENT_LOCAL_TOKEN value in backend/.env)
 *   2. Open the workspace once; on the first 401 the UI prompts for
 *      the token and stores it in localStorage. Paste it there.
 * The token lives in localStorage under `privagentLocalToken` and is
 * sent only to the configured backend base (see getApiBase).
 */

/**
 * Backend base URL — configurable, default preserves laptop behaviour.
 * The UI used to hardcode http://localhost:8000 in every module, which
 * broke any install whose backend runs on another port (the VM: :8000
 * is the Eclipse server, PrivAgent runs on :8001 — every workspace
 * call failed CORS against Eclipse and the UI showed "Backend
 * unreachable"). Operator override (Settings overlay → Connection,
 * or devtools console, then reload):
 *   localStorage.setItem("privagentApiBase", "http://127.0.0.1:8001")
 * Read once per page load; an invalid value falls back to the default.
 */
export const DEFAULT_API_BASE = "http://localhost:8000";
export function getApiBase(): string {
  try {
    const raw = window.localStorage.getItem("privagentApiBase");
    if (raw) {
      const base = raw.trim().replace(/\/+$/, "");
      if (/^https?:\/\/[^/]+$/.test(base)) return base;
    }
  } catch { /* fall through to default */ }
  return DEFAULT_API_BASE;
}
export const API = getApiBase();

/**
 * Store a new backend base URL (M6: visible Connection setting in the
 * UI, not console-only). The base is not a secret — localStorage is
 * fine for it. Returns false and stores nothing for an invalid value.
 * Takes effect on the next page load (`API` is read once per load),
 * so the caller reloads after a successful save.
 */
export function setApiBase(raw: string): boolean {
  const base = (raw || "").trim().replace(/\/+$/, "");
  if (!/^https?:\/\/[^/]+$/.test(base)) return false;
  try {
    window.localStorage.setItem("privagentApiBase", base);
  } catch {
    return false;
  }
  return true;
}

/** WebSocket base derived from the configured API base. */
export function wsBase(): string {
  return API.replace(/^http/, "ws");
}

export const TOKEN_STORAGE_KEY = "privagentLocalToken";

export function getToken(): string | null {
  try {
    return window.localStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string): void {
  try {
    window.localStorage.setItem(TOKEN_STORAGE_KEY, token.trim());
  } catch {
    // Private mode etc: the caller still gets one in-memory attempt.
  }
}

export function authHeaders(): Record<string, string> {
  const token = getToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** Prompt for the token on a 401 and store it. Returns null if the user cancels.
 *
 * A cancelled prompt does NOT latch the prompt off forever (the old
 * `promptShown` flag did — one dismiss left the workspace 401ing with
 * no way back short of reload). Instead, re-prompting is throttled:
 * at most one prompt per cooldown window, so a polling loop cannot
 * nag the operator every second. A successful (non-401) response
 * clears the cooldown, so a later token rotation prompts at once. */
let promptOpen = false;
let lastPromptAt = 0;
const PROMPT_COOLDOWN_MS = 60_000;

function promptForToken(): string | null {
  if (promptOpen) return null;
  if (Date.now() - lastPromptAt < PROMPT_COOLDOWN_MS) return null;
  promptOpen = true;
  lastPromptAt = Date.now();
  try {
    const entered = window.prompt(
      "This workspace now needs the local operator token.\n" +
        "Find it with (from backend/): venv\\Scripts\\python.exe scripts\\print_local_token.py\n" +
        "(or the PRIVAGENT_LOCAL_TOKEN value in backend/.env)",
    );
    if (entered && entered.trim()) {
      setToken(entered);
      return entered.trim();
    }
    return null;
  } finally {
    promptOpen = false;
  }
}

/**
 * fetch() wrapper for backend calls. Adds the Authorization header and,
 * on a 401, prompts for the token (throttled, see promptForToken) and
 * retries once.
 */
export async function apiFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const withAuth = (extra?: RequestInit): RequestInit => ({
    ...init,
    ...extra,
    headers: { ...(init?.headers as Record<string, string> | undefined), ...authHeaders(), ...((extra?.headers as Record<string, string> | undefined) ?? {}) },
  });
  let res = await fetch(input, withAuth());
  if (res.status === 401) {
    const token = promptForToken();
    if (token) {
      res = await fetch(input, {
        ...init,
        headers: { ...(init?.headers as Record<string, string> | undefined), Authorization: `Bearer ${token}` },
      });
    }
  } else {
    // Healthy again: a later 401 (e.g. token rotation) prompts at once
    // instead of waiting out a cooldown from an old dismissal.
    lastPromptAt = 0;
  }
  return res;
}

/**
 * WebSocket auth (L1): the operator token travels as a
 * Sec-WebSocket-Protocol value, never in the URL query string
 * (?token= now exists only for artifact GETs — see artifactUrl).
 * Browsers cannot set an Authorization header on a WebSocket
 * handshake, so the token is offered as the second subprotocol value
 * after the fixed marker: the backend checks it but selects only the
 * marker, so the token is never reflected in the handshake response.
 * The operator token is hex, which is a valid subprotocol token.
 */
export const WS_SUBPROTOCOL = "privagent.v1";
export function wsProtocols(): string[] | undefined {
  const token = getToken();
  return token ? [WS_SUBPROTOCOL, token] : undefined;
}

/**
 * Append ?token= to an artifact preview/download URL for plain <a href>
 * navigations, which cannot send an Authorization header. Only used for
 * those anchor links; fetch() calls use apiFetch() instead.
 */
export function artifactUrl(url: string): string {
  const token = getToken();
  if (!token) return url;
  const sep = url.includes("?") ? "&" : "?";
  return `${url}${sep}token=${encodeURIComponent(token)}`;
}
