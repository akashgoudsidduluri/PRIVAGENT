import { Relay } from "./relay";
import { executeAction, extensionSessions, isDrivableTabUrl, setTakeoverActive } from "./actionExecutor";
import type { ActionResult } from "./contracts";
import { authorizedCompanionTab, emptyCompanionState, nextCompanionState } from "./companion/companionState";
import type { CompanionSnapshot } from "./companion/companionDrawer";

// Backend base URL — configurable, default preserves laptop behaviour.
// The extension used to hardcode http://localhost:8000 in every WS/REST
// call, which broke any install whose backend runs on another port (the
// VM: :8000 is the Eclipse server, PrivAgent runs on :8001 — the
// extension could not connect without a port proxy). Operator override
// (service worker console):
//   chrome.storage.local.set({ privagentBackendBase: "http://127.0.0.1:8001" })
// Read fresh on every (re)connect, so a late-set value takes effect on
// the next reconnect (~2s) without reloading the extension. An invalid
// value falls back to the default; a missing one is the default.
const BACKEND_BASE_STORAGE_KEY = "privagentBackendBase";
const DEFAULT_BACKEND_BASE = "http://localhost:8000";
async function getBackendBase(): Promise<string> {
  try {
    const value = await chrome.storage.local.get(BACKEND_BASE_STORAGE_KEY);
    const raw = value?.[BACKEND_BASE_STORAGE_KEY];
    if (typeof raw === "string") {
      const base = raw.trim().replace(/\/+$/, "");
      if (/^https?:\/\/[^/]+$/.test(base)) return base;
    }
  } catch { /* fall through to default */ }
  return DEFAULT_BACKEND_BASE;
}
function wsUrl(base: string, path: string): string {
  return `${base.replace(/^http/, "ws")}${path}`;
}
function apiUrl(base: string, path: string): string {
  return `${base}${path}`;
}

// Dashboard URL — same override pattern; default is the vite dev server.
//   chrome.storage.local.set({ privagentDashboardUrl: "http://localhost:4173/agent.html#agent-workspace" })
const DASHBOARD_URL_STORAGE_KEY = "privagentDashboardUrl";
const DEFAULT_DASHBOARD_URL = "http://localhost:5173/agent.html#agent-workspace";
async function getDashboardUrl(): Promise<string> {
  try {
    const value = await chrome.storage.local.get(DASHBOARD_URL_STORAGE_KEY);
    const raw = value?.[DASHBOARD_URL_STORAGE_KEY];
    if (typeof raw === "string" && /^https?:\/\/\S+$/.test(raw.trim())) return raw.trim();
  } catch { /* fall through to default */ }
  return DEFAULT_DASHBOARD_URL;
}

const TOKEN_STORAGE_KEY = "privagentLocalToken";
// Task 3: operator-attested isolated-profile flag. Chrome does not expose
// the profile directory to extensions, so this is set by the operator
// after launching Chrome with --user-data-dir=<agent profile dir>:
//   chrome.storage.local.set({ privagentIsolatedProfile: true })
// The backend reports it (unverified) at /api/isolation/status. Until
// it is set, the extension reports isolatedProfile: false.
const ISOLATED_PROFILE_STORAGE_KEY = "privagentIsolatedProfile";
const RECONNECT_MS = 2000;

// Local operator token (Task 1). The backend requires a bearer token on
// every /api/* route and a valid token on its websocket endpoints
// (C3: no token, no socket — an allow-listed Origin is not a
// substitute). The token is stored in chrome.storage.local under
// TOKEN_STORAGE_KEY. Manual first-run step: open the extension service
// worker console and run:
//   chrome.storage.local.set({ privagentLocalToken: "<token from backend/scripts/print_local_token.py>" })
// (A token-entry UI in the extension is follow-up work.) Until a token
// is stored, both sockets close with 1008 and the close handler below
// logs the pairing step once; REST calls without a token get 401.
async function getBackendToken(): Promise<string | null> {
  try {
    const value = await chrome.storage.local.get(TOKEN_STORAGE_KEY);
    const token = value?.[TOKEN_STORAGE_KEY];
    return typeof token === "string" && token ? token : null;
  } catch {
    return null;
  }
}

/**
 * WebSocket auth (L1): the operator token travels as a
 * Sec-WebSocket-Protocol value, never in the URL query string
 * (?token= now exists only for artifact GETs). The token is offered
 * as the second subprotocol value after the fixed marker: the backend
 * checks it but selects only the marker, so the token is never
 * reflected in the handshake. The operator token is hex, which is a
 * valid subprotocol token.
 */
const WS_SUBPROTOCOL = "privagent.v1";
function wsProtocols(token: string | null): string[] | undefined {
  return token ? [WS_SUBPROTOCOL, token] : undefined;
}

async function getIsolatedProfileFlag(): Promise<boolean> {
  try {
    const value = await chrome.storage.local.get(ISOLATED_PROFILE_STORAGE_KEY);
    return value?.[ISOLATED_PROFILE_STORAGE_KEY] === true;
  } catch {
    return false;
  }
}

// Task 3: wipe agent-profile state once per service-worker lifetime when
// running in the isolated profile, so a previous mission's cookies /
// cache / storage cannot leak into the next one. Best-effort and
// guarded: the browsingData API may be unavailable in some contexts.
// This is wipe-on-start (not wipe-on-close — a service worker has no
// reliable "browser closed" signal), and it only runs when the operator
// has attested the isolated profile.
let profileWiped = false;
async function wipeAgentProfileStateOnce(): Promise<void> {
  if (profileWiped) return;
  profileWiped = true;
  try {
    const api = (chrome as unknown as { browsingData?: { remove: (options: unknown, data: unknown) => Promise<void> } }).browsingData;
    if (!api) return;
    await api.remove(
      { since: 0 },
      { cookies: true, cache: true, localStorage: true, indexedDB: true, serviceWorkers: true },
    );
  } catch {
    // Hygiene is best-effort; a failed wipe must not block the relay.
  }
}

async function authHeaders(): Promise<Record<string, string>> {
  const token = await getBackendToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

// REST call against the configured backend base (same override as the
// websockets). Merges the operator token in; caller headers win on
// non-auth keys, the token wins on Authorization.
async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  const base = await getBackendBase();
  const headers = await authHeaders();
  const initHeaders = (init?.headers ?? {}) as Record<string, string>;
  return fetch(apiUrl(base, path), {
    ...init,
    headers: { ...initHeaders, ...headers },
  });
}

const relay = new Relay();
let socket: WebSocket | null = null;
let isConnecting = false;
let companionState: CompanionSnapshot = emptyCompanionState();
let primaryTabId: number | null = null;
let childTabIds: number[] = [];
// Stream D: per-task companion snapshots. The drawer displays ONE task,
// so the globals above are only the DISPLAYED task's mirror. Every
// accepted PROGRESS packet updates its task's snapshot, so no task's
// progress is lost when two browser tasks run together; display
// ownership only moves when the displayed task is idle or terminal.
// (A stashed task's own tab does not get COMPANION_STATE broadcasts
// until it owns the display — the drawer is a single-task surface;
// that is the remaining limitation, see the handler below.)
const companionByTask = new Map<string, { state: CompanionSnapshot; primary: number | null; children: number[] }>();
const TERMINAL_TASK_STATES = new Set(["completed", "failed", "cancelled", "blocked"]);
// Bound the snapshot store: a long-lived service worker must not
// accumulate one entry per task forever. Oldest-first eviction is
// safe — an evicted task re-seeds from its next packet (timeline
// reset, the pre-Stream-D behaviour).
const COMPANION_SNAPSHOTS_MAX = 20;
function trimCompanionSnapshots(): void {
  while (companionByTask.size > COMPANION_SNAPSHOTS_MAX) {
    const first = companionByTask.keys().next().value;
    if (first === undefined) break;
    companionByTask.delete(first);
  }
}

function stashCompanion(taskId: string, packet: { taskState: string; stepsDone: number; message: string; instruction?: string; primaryTabId?: number | null; childTabIds?: number[] | null }): void {
  const prior = companionByTask.get(taskId);
  const state = nextCompanionState(prior?.state ?? emptyCompanionState(), { ...packet, taskId });
  // Delete-then-set refreshes Map order, so iteration yields the most
  // recently updated task last (used for post-terminal promotion).
  companionByTask.delete(taskId);
  companionByTask.set(taskId, {
    state,
    primary: typeof packet.primaryTabId === "number" ? packet.primaryTabId : (prior?.primary ?? null),
    children: Array.isArray(packet.childTabIds)
      ? packet.childTabIds.filter((id: unknown): id is number => typeof id === "number")
      : (prior?.children ?? []),
  });
  trimCompanionSnapshots();
}

const restored = chrome.storage.session.get("companion").then(value => {
  const prior = value.companion as { state?: CompanionSnapshot; primary?: number; children?: number[] } | undefined;
  if (prior?.state?.taskId) {
    companionState = prior.state;
    primaryTabId = prior.primary ?? null;
    childTabIds = prior.children ?? [];
    companionByTask.set(prior.state.taskId, { state: companionState, primary: primaryTabId, children: [...childTabIds] });
  }
}).catch(() => {});

function persistCompanion(): void {
  chrome.storage.session.set({ companion: { state: companionState, primary: primaryTabId, children: childTabIds } }).catch(() => {});
}

function broadcastCompanion(): void {
  for (const tabId of [primaryTabId, ...childTabIds]) {
    if (typeof tabId === "number") chrome.tabs.sendMessage(tabId, { type: "COMPANION_STATE", state: companionState }).catch(() => {});
  }
}

let progressSocket: WebSocket | null = null;

// Stream D (CONTRACTS3 §3, RC-LIVE-03): the backend broadcasts
// MISSION_EVENT_TRIGGERED (watch fired) — and NOTIFICATION /
// SCHEDULED_JOB_BLOCKED (outbox rows) — to every /ws/client socket,
// and this extension IS a client (connectProgress below). The old
// onmessage handler only accepted PROGRESS and returned early on
// anything else, so a fired watch never surfaced in the extension
// at all: no badge, no stored event, nothing for the operator to
// pull on reconnect. Surface it instead: persist the event in
// session storage (capped list the companion drawer / dashboard can
// read) and raise the action badge count. No `notifications`
// permission is declared in the manifest, so no OS notification is
// attempted — the badge + stored list is the surface. Best-effort
// throughout: surfacing must never break the relay.
const MISSION_EVENTS_STORAGE_KEY = "missionEvents";
const MISSION_EVENTS_MAX = 20;

async function surfaceMissionEvent(data: any): Promise<void> {
  const title = typeof data?.title === "string" && data.title ? data.title : "Watch alert";
  const message = typeof data?.message === "string" && data.message ? data.message : "";
  const event = {
    type: typeof data?.type === "string" ? data.type : "MISSION_EVENT_TRIGGERED",
    title,
    message,
    eventId: typeof data?.event_id === "string" ? data.event_id : null,
    missionId: typeof data?.mission_id === "string" ? data.mission_id : null,
    createdAt: typeof data?.created_at === "string" ? data.created_at : new Date().toISOString(),
  };
  try {
    const stored = await chrome.storage.session.get(MISSION_EVENTS_STORAGE_KEY);
    const list = Array.isArray(stored?.[MISSION_EVENTS_STORAGE_KEY])
      ? (stored[MISSION_EVENTS_STORAGE_KEY] as unknown[])
      : [];
    list.unshift(event);
    const trimmed = list.slice(0, MISSION_EVENTS_MAX);
    await chrome.storage.session.set({ [MISSION_EVENTS_STORAGE_KEY]: trimmed });
    try {
      chrome.action.setBadgeText({ text: trimmed.length > 0 ? String(Math.min(trimmed.length, 99)) : "" });
    } catch { /* Badge is best-effort. */ }
    try {
      chrome.action.setBadgeBackgroundColor({ color: "#b3261e" });
    } catch { /* Badge is best-effort. */ }
  } catch { /* Surfacing must never break the relay. */ }
}

// C3: a 1008 close means the backend refused the socket for missing
// / invalid operator token (or a disallowed Origin). Reconnecting
// every 2s would never fix that, so say once — loudly — how to pair,
// instead of silently retrying forever. The retry loop still runs so
// a token stored later takes effect on the next reconnect.
let wsAuthFailureLogged = false;
function logWsAuthFailureOnce(socketName: string): void {
  if (wsAuthFailureLogged) return;
  wsAuthFailureLogged = true;
  console.error(
    `[navigator] ${socketName} refused (1008): no valid operator token. ` +
      "Pair it once in the service worker console: " +
      'chrome.storage.local.set({ privagentLocalToken: "<token from backend/scripts/print_local_token.py>" }) ' +
      "then reload the extension.",
  );
}

async function connectProgress(): Promise<void> {
  if (progressSocket && progressSocket.readyState <= WebSocket.OPEN) return;
  const token = await getBackendToken();
  const base = await getBackendBase();
  const ws = new WebSocket(wsUrl(base, "/ws/client"), wsProtocols(token));
  progressSocket = ws;
  ws.onmessage = async event => {
    let data: any;
    try { data = JSON.parse(event.data); } catch { return; }
    // Stream D: notification envelopes are not progress packets —
    // surface them (badge + stored event) instead of dropping them.
    if (data?.type === "MISSION_EVENT_TRIGGERED" || data?.type === "NOTIFICATION" || data?.type === "SCHEDULED_JOB_BLOCKED") {
      await surfaceMissionEvent(data);
      return;
    }
    if (data?.type !== "PROGRESS" || typeof data.taskId !== "string") return;
    await restored;
    const packet = data.payload;
    if (!packet || packet.isBrowserTask === false) return;
    // Stream D: a packet for another task while one is displayed is
    // stashed, never allowed to yank the drawer mid-task. The old
    // guard below this (drop when no primaryTabId and a different
    // task) is subsumed: a stashed packet needs no mission tab to be
    // recorded, only to be displayed — and display requires the
    // displayed task to be idle or terminal, or the same task.
    const incomingId = data.taskId;
    const displayedId = companionState.taskId;
    const displayedDone = !displayedId || TERMINAL_TASK_STATES.has(companionState.status);
    if (incomingId !== displayedId && !displayedDone) {
      stashCompanion(incomingId, packet);
      return;
    }
    // This packet owns the display. When taking over from a finished
    // task, seed from the stashed snapshot so the task's earlier
    // steps (and tab pointers) survive the handover.
    const stashed = incomingId !== displayedId ? companionByTask.get(incomingId) : undefined;
    if (stashed) {
      companionState = stashed.state;
      primaryTabId = stashed.primary;
      childTabIds = [...stashed.children];
    }
    if (typeof packet.primaryTabId === "number") primaryTabId = packet.primaryTabId;
    if (Array.isArray(packet.childTabIds)) childTabIds = packet.childTabIds.filter((id: unknown) => typeof id === "number");
    companionState = nextCompanionState(companionState, { ...packet, taskId: data.taskId });
    companionByTask.delete(incomingId);
    companionByTask.set(incomingId, { state: companionState, primary: primaryTabId, children: [...childTabIds] });
    trimCompanionSnapshots();
    if (packet.taskState === "awaiting_confirmation") {
      try {
        const response = await apiFetch(`/api/task/${encodeURIComponent(data.taskId)}`);
        if (response.ok) {
          const detail = await response.json();
          companionState.pendingGate = detail.pending_confirmation
            ? { taskId: data.taskId, message: String(detail.pending_confirmation.message || "Approval required") } : null;
        }
      } catch { /* Gate stays unavailable until backend reconnects. */ }
    }
    persistCompanion(); broadcastCompanion();
    // Stream D: the displayed task just finished — if another task
    // has stashed progress, promote the most recently updated one so
    // its outcome surfaces in the drawer instead of waiting for a
    // packet that may never come (it may already be terminal).
    if (TERMINAL_TASK_STATES.has(companionState.status)) {
      const others = [...companionByTask.entries()].filter(([id]) => id !== incomingId);
      const next = others[others.length - 1];
      if (next) {
        companionState = next[1].state;
        primaryTabId = next[1].primary;
        childTabIds = [...next[1].children];
        persistCompanion(); broadcastCompanion();
      }
    }
  };
  ws.onclose = (event?: { code?: number }) => { if (progressSocket === ws) progressSocket = null; if (event?.code === 1008) logWsAuthFailureOnce("/ws/client"); setTimeout(connectProgress, RECONNECT_MS); };
  ws.onerror = () => { try { ws.close(); } catch {} };
}

async function connect(): Promise<void> {
  if (isConnecting) return;
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    return;
  }
  isConnecting = true;
  try {
    const token = await getBackendToken();
    const base = await getBackendBase();
    const ws = new WebSocket(wsUrl(base, "/ws/extension"), wsProtocols(token));
    socket = ws;
    ws.addEventListener("open", () => {
      console.log("[navigator] relay connected to backend");
      isConnecting = false;
      // Task 3: self-report the (operator-attested) isolated-profile
      // flag so the backend can show it at /api/isolation/status.
      void (async () => {
        const isolatedProfile = await getIsolatedProfileFlag();
        if (isolatedProfile) void wipeAgentProfileStateOnce();
        try {
          ws.send(JSON.stringify({
            type: "HELLO",
            profile: { isolatedProfile, reportedAt: new Date().toISOString() },
          }));
        } catch { /* HELLO is informational; the relay works without it. */ }
      })();
    });
    ws.addEventListener("close", (event?: { code?: number }) => {
      relay.detach(ws);
      if (socket === ws) socket = null;
      isConnecting = false;
      if (event?.code === 1008) logWsAuthFailureOnce("/ws/extension");
      setTimeout(connect, RECONNECT_MS);
    });
    ws.addEventListener("error", () => {
      try { ws.close(); } catch { /* ignore */ }
    });
    relay.attach(ws);
  } catch {
    socket = null;
    isConnecting = false;
    setTimeout(connect, RECONNECT_MS);
  }
}

function timeoutError(ms: number): ActionResult {
  return {
    ok: false,
    error: { code: "TIMEOUT", message: `action exceeded ${ms}ms`, recoverable: true },
  };
}

/** Run one action under a hard deadline so a stuck tab cannot block the
 * relay (and the backend's 45s slot) forever. The deadline also aborts
 * the in-flight action: without the signal, a timed-out click/type
 * keeps running and its side effects interleave with the next step. */
async function withDeadline(promise: Promise<ActionResult>, ms: number, onTimeout?: () => void): Promise<ActionResult> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<ActionResult>(resolve => {
    timer = setTimeout(() => { onTimeout?.(); resolve(timeoutError(ms)); }, ms);
  });
  try {
    return await Promise.race([promise, deadline]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

async function handleMessage(taskId: string, raw: unknown, allowedDomains?: string[]): Promise<void> {
  const action = raw as { type?: string; timeoutMs?: number } | null;
  if (action?.type === "reload_extension") {
    relay.send({ type: "RESULT", taskId, payload: { ok: true, evidence: "reloading extension" } });
    setTimeout(() => {
      try {
        chrome.runtime?.reload?.();
      } catch {}
    }, 50);
    return;
  }
  const requestedMs = typeof action?.timeoutMs === "number" && action.timeoutMs > 0
    ? Math.min(action.timeoutMs, 60_000)
    : 10_000;
  // Navigation actions must load the remote page, wait for settlement, and
  // observe/capture the DOM. Short or default budgets (e.g. 3s-10s + 5s)
  // abort valid page loads mid-observe on heavy sites like Wikipedia.
  const isNavAction = action?.type === "navigate" || action?.type === "new_tab";
  const actionMs = isNavAction ? Math.max(requestedMs, 20_000) : requestedMs;
  try {
    const controller = new AbortController();
    const result = await withDeadline(
      executeAction(action as Parameters<typeof executeAction>[0], taskId, allowedDomains, controller.signal),
      actionMs + 5_000,
      () => controller.abort(),
    );
    if (action?.type === "init_session" && typeof (result as any)?.primaryTabId === "number") {
      primaryTabId = (result as any).primaryTabId;
      persistCompanion();
    }
    relay.send({ type: "RESULT", taskId, payload: result });
    // Completion state is driven solely by backend PROGRESS, after verification.
  } catch (e) {
    relay.send({
      type: "RESULT",
      taskId,
      payload: { ok: false, error: { code: "UNKNOWN", message: String(e), recoverable: true } },
    });
  }
}

// Serialize actions: two EXECUTE_ACTION frames must never interleave clicks
// in the same tab.
let queue: Promise<void> = Promise.resolve();
relay.onMessage(m => {
  // Task 4: takeover notifications are not actions — they flip the
  // extension's observe/screenshot flag and never enter the queue.
  // Stream D: scoped to the session the backend names; without a
  // session id the global flag is used (old behaviour).
  if (m.type === "TAKEOVER_START") {
    setTakeoverActive(true, m.sessionId);
    return;
  }
  if (m.type === "TAKEOVER_END") {
    setTakeoverActive(false, m.sessionId);
    return;
  }
  // The TAKEOVER variant's discriminant is itself a union
  // ("TAKEOVER_START" | "TAKEOVER_END"), so the two equality checks above
  // do not narrow `m` away from it for the type checker. This guard does:
  // after it, `m` is the EXECUTE_ACTION variant.
  if (m.type !== "EXECUTE_ACTION") return;
  // Copy the fields into consts so the narrowing survives into the queued
  // closure — TypeScript resets parameter narrowing inside closures.
  const { taskId, payload, allowedDomains } = m;
  queue = queue.then(() => handleMessage(taskId, payload, allowedDomains)).catch(() => { /* handled */ });
});

// Alarm heartbeat keeps service worker connected to the backend
chrome.alarms?.create("keepAlive", { periodInMinutes: 0.25 });
chrome.alarms?.onAlarm.addListener(alarm => {
  if (alarm.name === "keepAlive") {
    connect();
    connectProgress();
  }
});

connect();
connectProgress();

function isAuthorizedCompanionTab(tabId: number | undefined): boolean {
  if (typeof tabId !== "number") return false;
  if (authorizedCompanionTab(tabId, primaryTabId, childTabIds)) return true;
  for (const sess of extensionSessions.values()) {
    if (sess.primaryTabId === tabId || sess.childTabIds.has(tabId)) return true;
  }
  return false;
}

async function reinjectCompanion(tabId: number): Promise<void> {
  await restored;
  if (!isAuthorizedCompanionTab(tabId)) return;
  try {
    const tab = await chrome.tabs.get(tabId);
    if (!isDrivableTabUrl(tab.url || "") || !/^https?:\/\//.test(tab.url || "")) return;
    await chrome.scripting.executeScript({ target: { tabId }, files: ["companion.js"] });
    await chrome.tabs.sendMessage(tabId, { type: "COMPANION_STATE", state: companionState }).catch(() => {});
  } catch { /* Restricted or loading page; onCompleted will retry. */ }
}

chrome.webNavigation.onCommitted.addListener(details => {
  if (details.frameId === 0) void reinjectCompanion(details.tabId);
});
chrome.webNavigation.onCompleted.addListener(details => {
  if (details.frameId === 0) void reinjectCompanion(details.tabId);
});

// The page cannot choose URLs or invoke mission approvals through this channel.
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== chrome.runtime.id || !sender.tab) return;
  if (message.type === "COMPANION_SYNC") {
    void restored.then(() => reply(isAuthorizedCompanionTab(sender.tab?.id) ? companionState : null));
    return true;
  }
  void restored.then(() => {
    if (!isAuthorizedCompanionTab(sender.tab?.id)) return;
  if (message.type === "COMPANION_OPEN_DASHBOARD") {
    void getDashboardUrl().then(url => { chrome.tabs.create({ url }); });
    return;
  }
  if (message.taskId !== companionState.taskId || !message.taskId) return;
  if (message.type === "COMPANION_GATE") {
    if (companionState.pendingGate?.taskId !== message.taskId || !["approve", "reject"].includes(message.decision)) return;
    void apiFetch(`/api/task/${encodeURIComponent(message.taskId)}/confirm`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ decision: message.decision }),
    }).then(response => { if (response.ok) { companionState.pendingGate = null; persistCompanion(); broadcastCompanion(); } });
  }
  if (message.type === "COMPANION_CONTROL" && ["pause", "resume", "cancel"].includes(message.action)) {
    void apiFetch(`/api/task/${encodeURIComponent(message.taskId)}/${message.action}`, { method: "POST" });
  }
  });
});
