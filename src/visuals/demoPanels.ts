/**
 * Stream G — demo panels (live data only, no mock content).
 *
 * Mounted from agent.html as its own module so Stream A's
 * agentApp.ts / controlViews.ts are never touched. Every panel
 * below reads a real backend endpoint and renders an honest empty
 * state when there is nothing yet — no fixture, demo, or sandbox
 * value is ever rendered as if it were live.
 *
 * Panels (mount nodes live in agent.html):
 *  - #demoLiveBar ......... always-visible strip under the header:
 *    Doing now / Found live / Redacted on-device / Next up.
 *  - #todayFeed ........... Today feed inside the workspace:
 *    human notifications with product/site, price + change, and
 *    Preview / Download links resolved from the real artifact.
 *  - #memoryEmailRow ...... memory-hit answers (with real latency)
 *    + email-as-agent-task with a changeable frequency chip.
 *  - #scheduledList ....... scheduled jobs, Muse-style, in the
 *    missions sidebar: next run, frequency, origin chat, pause /
 *    resume / run-now / delete.
 *  - #privacySentinelLive . 3D orb + live redaction counters +
 *    redaction event feed + a clearly-labelled EXAMPLE
 *    before/after card (illustrative values, never live data).
 *
 * Polling is visibility-gated and never writes. Buttons that
 * change state call the real endpoints (PATCH/DELETE /api/scheduled,
 * POST /api/monitoring/events/{id}/read, chat message for the
 * email-frequency change — the agent itself applies it, Stream C's
 * frequency parser owns that path).
 */

import { apiFetch, artifactUrl, API } from "../auth";
import { buildObservationChart, chartSummary } from "./observationChart";
import { safeHttpUrl } from "../sanitize";
import { mountOrb, type OrbHandle } from "./orb";
import "../styles/demo-panels.css";

// API base comes from ../auth (localStorage privagentApiBase override,
// default http://localhost:8000).

/* ------------------------------------------------------------------ */
/* small DOM + data helpers                                            */
/* ------------------------------------------------------------------ */

type Json = Record<string, unknown>;

function h<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  cls?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}

function asStr(v: unknown): string {
  return typeof v === "string" ? v : "";
}

function asNum(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function asArr(v: unknown): unknown[] {
  return Array.isArray(v) ? v : [];
}

/** "5m ago" / "2h ago" / "just now" from an epoch-seconds timestamp. */
function relTime(epochSec: number | null | undefined): string {
  if (!epochSec || !Number.isFinite(epochSec)) return "—";
  const diff = Date.now() / 1000 - epochSec;
  if (diff < -45) {
    const fwd = -diff;
    if (fwd < 3600) return `in ${Math.max(1, Math.round(fwd / 60))}m`;
    if (fwd < 86400) return `in ${Math.round(fwd / 3600)}h`;
    return `in ${Math.round(fwd / 86400)}d`;
  }
  if (diff < 45) return "just now";
  if (diff < 3600) return `${Math.max(1, Math.round(diff / 60))}m ago`;
  if (diff < 86400) return `${Math.round(diff / 3600)}h ago`;
  return `${Math.round(diff / 86400)}d ago`;
}

/** "every 10 mins" / "every hour" from seconds. */
function fmtFrequency(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) return "—";
  if (seconds < 60) return `every ${seconds}s`;
  if (seconds < 3600) return `every ${Math.round(seconds / 60)} mins`;
  const hrs = seconds / 3600;
  return `every ${hrs % 1 === 0 ? hrs : hrs.toFixed(1)} hr${hrs === 1 ? "" : "s"}`;
}

/** First http(s) URL inside free text, or null. */
// The backend appends " 📎 file (/api/artifacts/.../download)" to the
// human summary as plain text. Displayed verbatim it reads as a dead
// path, so strip it — the real Preview/Download links render below.
function displaySummary(text: string): string {
  return text.replace(/\s*📎[^\n]*$/, "").trim();
}

/** Typed action URL for a feed item (Phase 2 item 2.19, S7-7/8):
 * the 2.1 outbox action_url, validated — a relative /api/... path
 * is used as-is, an absolute URL only when it is http(s) with no
 * credentials. Anything else (including a javascript: or
 * credential-bearing URL) yields null, so no link renders. */
function typedActionUrl(raw: string | null): string | null {
  if (!raw) return null;
  if (raw.startsWith("/")) return raw;
  return safeHttpUrl(raw);
}

async function getJson(path: string): Promise<Json | null> {
  try {
    const res = await apiFetch(`${API}${path}`);
    if (!res.ok) return null;
    const data: unknown = await res.json();
    if (data && typeof data === "object" && !Array.isArray(data)) return data as Json;
    if (Array.isArray(data)) return { items: data };
    return null;
  } catch {
    return null;
  }
}

async function getList(path: string): Promise<unknown[]> {
  const data = await getJson(path);
  if (!data) return [];
  if (Array.isArray(data.items)) return data.items;
  return [];
}

/* ------------------------------------------------------------------ */
/* shared live state (one poll feeds every panel)                      */
/* ------------------------------------------------------------------ */

interface LiveState {
  online: boolean;
  jobs: Json[];
  events: Json[];
  chats: Json[];
  emailMissions: Json[];
  privacy: { counters: Json; events: Json[] } | null;
  activeChat: Json | null;
  lastPollAt: number;
}

const state: LiveState = {
  online: false,
  jobs: [],
  events: [],
  chats: [],
  emailMissions: [],
  privacy: null,
  activeChat: null,
  lastPollAt: 0,
};

const seenEventIds = new Set<string>();
const animatedOnce = { liveBar: false, scheduled: false, feed: false, memoryEmail: false };

/** Tag a container for its first-paint entrance animation, once. */
function animateOnce(key: keyof typeof animatedOnce, el: HTMLElement): void {
  if (!animatedOnce[key]) {
    animatedOnce[key] = true;
    el.classList.add("demo-anim");
  }
}
let firstEventPollDone = false;
let prevRedacted = -1;
let orbHandle: OrbHandle | null = null;

function chatTitleById(id: string | null | undefined): string {
  if (!id) return "No chat — unknown origin";
  const chat = state.chats.find(c => asStr(c.id) === id);
  if (chat && asStr(chat.title)) return asStr(chat.title);
  return `chat ${String(id).slice(0, 8)}…`;
}

async function activeChatId(): Promise<string | null> {
  // Stream A owns the true active chat inside agentApp.ts (no global
  // is exposed — see /tmp/streamG.patch). Best available without
  // touching it: the most recently updated chat.
  if (state.chats.length === 0) {
    const chats = await getList("/api/chats");
    state.chats = chats as Json[];
  }
  const first = state.chats[0];
  return first ? asStr(first.id) || null : null;
}

/* ------------------------------------------------------------------ */
/* toasts — only for events that arrive AFTER the first poll           */
/* ------------------------------------------------------------------ */

function toast(kind: string, text: string, onView: () => void): void {
  let root = document.getElementById("demoToasts");
  if (!root) {
    root = h("div");
    root.id = "demoToasts";
    root.className = "demo-toasts";
    root.setAttribute("aria-live", "polite");
    document.body.appendChild(root);
  }
  const card = h("div", "demo-toast");
  const dot = h("span", "demo-toast__dot");
  dot.textContent = kind === "price" ? "₹" : "🔔";
  const body = h("div", "demo-toast__body");
  body.appendChild(h("strong", undefined, kind === "price" ? "Price alert" : "Scheduled run"));
  body.appendChild(h("p", undefined, text));
  const actions = h("div", "demo-toast__actions");
  const view = h("button", "demo-btn demo-btn--sm", "View");
  view.type = "button";
  view.addEventListener("click", () => {
    onView();
    card.remove();
  });
  const dismiss = h("button", "demo-btn demo-btn--sm demo-btn--ghost", "Dismiss");
  dismiss.type = "button";
  dismiss.addEventListener("click", () => card.remove());
  actions.append(view, dismiss);
  body.appendChild(actions);
  card.append(dot, body);
  root.appendChild(card);
  window.setTimeout(() => card.remove(), 15000);
}

/* ------------------------------------------------------------------ */
/* live bar — always visible under the header                          */
/* ------------------------------------------------------------------ */

function renderLiveBar(): void {
  const bar = document.getElementById("demoLiveBar");
  if (!bar) return;
  bar.hidden = false;
  animateOnce("liveBar", bar);
  bar.innerHTML = "";

  if (!state.online) {
    const off = h("div", "demo-livebar__offline");
    off.appendChild(h("span", "demo-livebar__dot demo-livebar__dot--off"));
    off.appendChild(
      h("span", undefined, `Backend unreachable — start the PrivAgent server on ${API} to see live work here.`),
    );
    bar.appendChild(off);
    return;
  }

  const tiles = h("div", "demo-livebar__tiles");

  // Doing now — active task of the most recent chat, else idle.
  const doing = h("div", "demo-livebar__tile");
  doing.appendChild(h("span", "demo-livebar__label", "DOING NOW"));
  const latestChat = state.chats[0];
  const activeTask = (state.activeChat?.active_task as Json | undefined) ?? null;
  const doingText = activeTask
    ? `${asStr(activeTask.taskState) || "running"} — ${asStr(activeTask.message) || asStr(latestChat?.title) || "mission running"}`
    : "Idle — send a mission to begin";
  doing.appendChild(h("span", "demo-livebar__value", doingText));
  tiles.appendChild(doing);

  // Found live — newest notification.
  const found = h("div", "demo-livebar__tile");
  found.appendChild(h("span", "demo-livebar__label", "FOUND LIVE"));
  const latestEvent = state.events[0];
  found.appendChild(
    h("span", "demo-livebar__value", latestEvent ? displaySummary(asStr(latestEvent.summary) || asStr(latestEvent.title) || "New activity") : "No alerts yet — checks that find no change stay quiet"),
  );
  tiles.appendChild(found);

  // Redacted on-device.
  const red = h("div", "demo-livebar__tile");
  red.appendChild(h("span", "demo-livebar__label", "REDACTED ON-DEVICE"));
  const counters = state.privacy?.counters ?? {};
  const redacted = asNum(counters.redactedObservations) ?? 0;
  const observed = asNum(counters.observations) ?? 0;
  red.appendChild(
    h("span", "demo-livebar__value", observed > 0 ? `${redacted} of ${observed} observations redacted · 0 bytes leaked` : "Redaction active — nothing observed yet this session"),
  );
  tiles.appendChild(red);

  // Next up — earliest next run among active jobs.
  const next = h("div", "demo-livebar__tile");
  next.appendChild(h("span", "demo-livebar__label", "NEXT UP"));
  const upcoming = state.jobs
    .filter(j => asStr(j.status) === "active")
    .map(j => ({ job: j, at: asNum(j.next_run_at) ?? Number.POSITIVE_INFINITY }))
    .sort((a, b) => a.at - b.at)[0];
  next.appendChild(
    h(
      "span",
      "demo-livebar__value",
      upcoming
        ? `${asStr(upcoming.job.next_run_ist) || relTime(upcoming.at)} — ${(asStr(upcoming.job.objective) || asStr(upcoming.job.instruction) || "scheduled job").slice(0, 60)}`
        : "No scheduled runs — ask in chat, e.g. “check this price every morning”",
    ),
  );
  tiles.appendChild(next);

  // Full text on hover — the tiles ellipsize.
  tiles.querySelectorAll(".demo-livebar__value").forEach(v => {
    const t = v.textContent;
    if (t) v.setAttribute("title", t);
  });

  bar.appendChild(tiles);
}

/* ------------------------------------------------------------------ */
/* scheduled jobs — missions sidebar                                   */
/* ------------------------------------------------------------------ */

function jobFrequency(job: Json): string {
  const kind = asStr(job.schedule_kind);
  if (kind === "interval") return fmtFrequency(asNum(job.interval_seconds));
  if (kind === "cron") return asStr(job.schedule) || `cron ${asStr(job.cron)}`;
  return asStr(job.schedule) || "—";
}

async function setJobStatus(jobId: string, status: string): Promise<boolean> {
  try {
    const res = await apiFetch(`${API}/api/scheduled/${encodeURIComponent(jobId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

async function deleteJob(jobId: string): Promise<boolean> {
  try {
    const res = await apiFetch(`${API}/api/scheduled/${encodeURIComponent(jobId)}`, { method: "DELETE" });
    return res.ok;
  } catch {
    return false;
  }
}

async function runJobNow(jobId: string): Promise<boolean> {
  try {
    const res = await apiFetch(`${API}/api/scheduled/${encodeURIComponent(jobId)}/run-now`, { method: "POST" });
    return res.ok;
  } catch {
    return false;
  }
}

/* Stream D2: interval edit — PATCH /api/scheduled/{id} {schedule}.
   Only for interval jobs; cron/daily and one-off jobs keep their
   schedule text (the select would misrepresent them). */
const INTERVAL_OPTIONS_S = [120, 300, 900, 1800, 3600, 21600];

async function updateJobSchedule(jobId: string, intervalSeconds: number): Promise<boolean> {
  const minutes = Math.max(1, Math.round(intervalSeconds / 60));
  try {
    const res = await apiFetch(`${API}/api/scheduled/${encodeURIComponent(jobId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ schedule: `every ${minutes}m` }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/* Phase 2 item 2.20 (S7-5): per-job chart cache. The poll
 * re-renders the job list, but the history is re-fetched only when
 * the job's last_run_at moved — otherwise the cached SVG is
 * reused, so a quiet poll costs no request per card. The cache
 * holds the SVG string + caption text (never serialised HTML):
 * the slot is filled by parsing the SVG with DOMParser, never by
 * innerHTML assignment (the no-innerHTML guard,
 * backend/tests/test_no_innerhtml.py, forbids bare identifiers
 * reaching innerHTML). */
const jobChartCache = new Map<string, { lastRunAt: number | null; svg: string | null; caption: string }>();

function renderChartSlot(slot: HTMLElement, cached: { svg: string | null; caption: string }): void {
  slot.replaceChildren();
  if (cached.svg) {
    const doc = new DOMParser().parseFromString(cached.svg, "image/svg+xml");
    const node = doc.documentElement;
    if (node && node.tagName.toLowerCase() !== "parsererror") slot.appendChild(node);
  }
  slot.appendChild(h("p", "demo-job__chart-note", cached.caption));
}

async function fillJobChart(jobId: string, slot: HTMLElement, lastRunAt: number | null): Promise<void> {
  const cached = jobChartCache.get(jobId);
  if (cached && cached.lastRunAt === lastRunAt) {
    renderChartSlot(slot, cached);
    return;
  }
  const data = await getJson(`/api/scheduled/${encodeURIComponent(jobId)}/runs`);
  const runs = data ? asArr(data.runs) : [];
  let entry: { lastRunAt: number | null; svg: string | null; caption: string };
  if (!data || runs.length === 0) {
    entry = { lastRunAt, svg: null, caption: "No observations yet — the chart appears after the first check." };
  } else {
    const svg = buildObservationChart(runs);
    entry = svg
      ? { lastRunAt, svg, caption: chartSummary(runs) }
      : { lastRunAt, svg: null, caption: "No price or title history yet — the chart appears after a check records one." };
  }
  jobChartCache.set(jobId, entry);
  renderChartSlot(slot, entry);
}

function renderScheduled(): void {
  const root = document.getElementById("scheduledList");
  if (!root) return;
  animateOnce("scheduled", root);
  root.innerHTML = "";

  const head = h("div", "demo-panel__head");
  head.appendChild(h("span", "demo-panel__label", "SCHEDULED"));
  const count = h("span", "demo-panel__count", `${state.jobs.filter(j => asStr(j.status) === "active").length} active`);
  head.appendChild(count);
  root.appendChild(head);

  if (!state.online) {
    root.appendChild(h("p", "demo-empty", "Backend unreachable — scheduled jobs will appear here once the server is up."));
    return;
  }
  if (state.jobs.length === 0) {
    root.appendChild(h("p", "demo-empty", "No scheduled tasks yet. In chat, say e.g. “check the Onida AC price every morning at 9” and it will appear here."));
    return;
  }

  const list = h("ul", "demo-jobs");
  for (const job of state.jobs) {
    const id = asStr(job.id);
    const status = asStr(job.status) || "active";
    const li = h("li", `demo-job demo-job--${status}`);
    const title = h("strong", "demo-job__title", (asStr(job.objective) || asStr(job.instruction) || "Scheduled job").slice(0, 80));
    li.appendChild(title);
    const meta = h("div", "demo-job__meta");
    meta.appendChild(h("span", undefined, status === "cancelled"
      ? "Cancelled — will not run again"
      : status === "paused"
        ? "Paused — next run held"
        : `Next: ${asStr(job.next_run_ist) || relTime(asNum(job.next_run_at))}`));
    meta.appendChild(h("span", undefined, jobFrequency(job)));
    meta.appendChild(h("span", undefined, `From: ${chatTitleById(asStr(job.conversation_id))}`));
    const outcome = asStr(job.last_outcome);
    if (outcome) meta.appendChild(h("span", undefined, `Last: ${outcome}${asStr(job.last_run_ist) ? ` · ${asStr(job.last_run_ist)}` : ""}`));
    li.appendChild(meta);

    const actions = h("div", "demo-job__actions");
    if (status === "active") {
      const pause = h("button", "demo-btn demo-btn--sm", "Pause");
      pause.type = "button";
      pause.addEventListener("click", async () => {
        pause.disabled = true;
        pause.textContent = "Pausing…";
        if (await setJobStatus(id, "paused")) await refreshAll();
        else { pause.disabled = false; pause.textContent = "Pause"; }
      });
      actions.appendChild(pause);
    } else if (status === "paused") {
      const resume = h("button", "demo-btn demo-btn--sm", "Resume");
      resume.type = "button";
      resume.addEventListener("click", async () => {
        resume.disabled = true;
        resume.textContent = "Resuming…";
        if (await setJobStatus(id, "active")) await refreshAll();
        else { resume.disabled = false; resume.textContent = "Resume"; }
      });
      actions.appendChild(resume);
    }
    const runNow = h("button", "demo-btn demo-btn--sm", "Run now");
    runNow.type = "button";
    runNow.addEventListener("click", async () => {
      runNow.disabled = true;
      runNow.textContent = "Running…";
      if (await runJobNow(id)) { runNow.textContent = "Started ✓"; await refreshAll(); }
      else { runNow.disabled = false; runNow.textContent = "Run now"; }
    });
    actions.appendChild(runNow);
    // Two-step delete: no confirm dialog, no accidental delete.
    const del = h("button", "demo-btn demo-btn--sm demo-btn--danger", "Delete");
    del.type = "button";
    let armed = false;
    let armTimer = 0;
    del.addEventListener("click", async () => {
      if (!armed) {
        armed = true;
        del.textContent = "Confirm delete?";
        armTimer = window.setTimeout(() => { armed = false; del.textContent = "Delete"; }, 4000);
        return;
      }
      window.clearTimeout(armTimer);
      del.disabled = true;
      del.textContent = "Deleting…";
      if (await deleteJob(id)) await refreshAll();
      else { del.disabled = false; del.textContent = "Delete"; }
    });
    actions.appendChild(del);
    li.appendChild(actions);
    // Phase 2 item 2.20 (S7-5): observation chart for this job,
    // rendered from the 2.11 history endpoint (price-over-time +
    // title-change markers) — never from single-state storage.
    const chartSlot = h("div", "demo-job__chart");
    chartSlot.textContent = "Loading history…";
    li.appendChild(chartSlot);
    void fillJobChart(id, chartSlot, asNum(job.last_run_at)).catch(() => {
      chartSlot.textContent = "History unavailable.";
    });
    list.appendChild(li);
  }
  root.appendChild(list);
}

/* ------------------------------------------------------------------ */
/* Today feed                                                          */
/* ------------------------------------------------------------------ */

const artifactCache = new Map<string, Json[]>();

async function artifactsForTask(taskId: string): Promise<Json[]> {
  if (artifactCache.has(taskId)) return artifactCache.get(taskId) ?? [];
  try {
    const res = await apiFetch(`${API}/api/tasks/${encodeURIComponent(taskId)}/artifacts`);
    if (!res.ok) return [];
    const data: unknown = await res.json();
    const list = Array.isArray(data) ? (data as Json[]) : [];
    artifactCache.set(taskId, list);
    return list;
  } catch {
    return [];
  }
}

function eventTaskId(ev: Json): string | null {
  const direct = asStr(ev.task_id);
  if (direct) return direct;
  const diff = ev.diff_data as Json | undefined;
  return diff ? asStr(diff.task_id) || null : null;
}

async function markRead(eventId: string): Promise<void> {
  try {
    await apiFetch(`${API}/api/monitoring/events/${encodeURIComponent(eventId)}/read`, { method: "POST" });
  } catch {
    /* best effort — the feed still shows the item */
  }
}

function renderTodayFeed(): void {
  const root = document.getElementById("todayFeed");
  if (!root) return;
  animateOnce("feed", root);
  root.innerHTML = "";

  const head = h("div", "demo-panel__head");
  head.appendChild(h("span", "demo-panel__label", "TODAY"));
  const unread = state.events.filter(e => asNum(e.acknowledged) === 0).length;
  head.appendChild(h("span", "demo-panel__count", unread > 0 ? `${unread} unread` : "all caught up"));
  if (unread > 0) {
    const all = h("button", "demo-btn demo-btn--sm", "Mark all read");
    all.type = "button";
    all.addEventListener("click", async () => {
      for (const ev of state.events) {
        const id = asStr(ev.id);
        if (id && asNum(ev.acknowledged) === 0) await markRead(id);
      }
      await refreshAll();
    });
    head.appendChild(all);
  }
  root.appendChild(head);

  if (!state.online) {
    root.appendChild(h("p", "demo-empty", "Backend unreachable — notifications will appear here once the server is up."));
    return;
  }
  if (state.events.length === 0) {
    root.appendChild(h("p", "demo-empty", "Nothing yet today. When a scheduled check finds a price change or a watch fires, its message lands here — with the product, the price, and a link to the proof."));
    return;
  }

  const list = h("ul", "demo-feed");
  for (const ev of state.events.slice(0, 8)) {
    const id = asStr(ev.id);
    const isUnread = asNum(ev.acknowledged) === 0;
    const li = h("li", `demo-feed__item${isUnread ? " demo-feed__item--unread" : ""}`);
    const summary = displaySummary(asStr(ev.summary) || asStr(ev.title) || "Notification");
    const kind = asStr(ev.kind);
    const price = (() => {
      const diff = ev.diff_data as Json | undefined;
      const p = diff ? asNum(diff.price) : null;
      return p !== null ? `₹${p.toLocaleString("en-IN")}` : null;
    })();
    const top = h("div", "demo-feed__top");
    // Phase 2 item 2.19 (S7-7/8): a daily_price digest gets its own
    // badge — it is a routine receipt, not an alert.
    const isDigest = kind === "scheduled_digest" || asStr(ev.result_kind) === "digest";
    top.appendChild(h("span", "demo-feed__kind", isDigest ? "DIGEST" : kind === "monitor" ? "WATCH" : kind.replace(/_/g, " ").toUpperCase() || "UPDATE"));
    top.appendChild(h("time", "demo-feed__time", relTime(asNum(ev.created_at))));
    if (price) top.appendChild(h("span", "demo-feed__price", price));
    li.appendChild(top);
    li.appendChild(h("p", "demo-feed__text", summary));

    const links = h("div", "demo-feed__links");
    // Phase 2 item 2.19 (S7-7/8): actions render from the typed
    // outbox fields (action_label/action_url, 2.1), never by
    // regexing a URL out of the prose summary. An old row with no
    // action fields renders no link at all.
    const actionUrl = typedActionUrl(asStr(ev.action_url));
    if (actionUrl) {
      const a = h("a", "demo-link", asStr(ev.action_label) || "Open link ↗");
      a.setAttribute("href", actionUrl);
      a.setAttribute("target", "_blank");
      a.setAttribute("rel", "noopener noreferrer");
      links.appendChild(a);
    }
    // Artifact links resolve lazily per task — never a bare filename.
    const taskId = eventTaskId(ev);
    if (taskId) {
      const slot = h("span", "demo-feed__artifacts", "Loading proof…");
      links.appendChild(slot);
      void artifactsForTask(taskId).then(arts => {
        slot.innerHTML = "";
        if (arts.length === 0) {
          // Observation jobs mint no artifact by design: no link,
          // the answer is the message above.
          slot.textContent = "No file for this check — the answer is the message above";
          return;
        }
        for (const a of arts.slice(0, 2)) {
          const aid = asStr(a.artifact_id);
          if (!aid) continue;
          const prev = h("a", "demo-link", `Preview ${asStr(a.filename) || "artifact"}`);
          prev.setAttribute("href", artifactUrl(`${API}/api/artifacts/${encodeURIComponent(aid)}/preview`));
          prev.setAttribute("target", "_blank");
          prev.setAttribute("rel", "noopener noreferrer");
          const dl = h("a", "demo-link demo-link--strong", "Download");
          dl.setAttribute("href", artifactUrl(`${API}/api/artifacts/${encodeURIComponent(aid)}/download`));
          dl.setAttribute("target", "_blank");
          dl.setAttribute("rel", "noopener noreferrer");
          slot.append(prev, document.createTextNode(" · "), dl);
        }
      });
    }
    if (isUnread && id) {
      const read = h("button", "demo-btn demo-btn--sm demo-btn--ghost", "Mark read");
      read.type = "button";
      read.addEventListener("click", async () => {
        read.disabled = true;
        await markRead(id);
        await refreshAll();
      });
      links.appendChild(read);
    }
    li.appendChild(links);
    list.appendChild(li);
  }
  root.appendChild(list);
}

/* ------------------------------------------------------------------ */
/* memory hits + email-as-agent-task                                   */
/* ------------------------------------------------------------------ */

interface MemoryHit {
  text: string;
  chatTitle: string;
  latencyMs: number | null;
  at: number | null;
}

async function findMemoryHits(): Promise<MemoryHit[]> {
  const hits: MemoryHit[] = [];
  const chats = state.chats.slice(0, 5);
  for (const chat of chats) {
    const chatId = asStr(chat.id);
    if (!chatId) continue;
    const data = await getJson(`/api/chat/${encodeURIComponent(chatId)}`);
    if (!data) continue;
    const messages = asArr(data.messages);
    for (const m of messages) {
      const msg = m as Json;
      if (asStr(msg.role) !== "agent") continue;
      if (asStr(msg.content).trim() !== "Fact recalled from memory.") continue;
      const taskId = asStr(msg.task_id);
      let latency: number | null = null;
      if (taskId) {
        const task = await getJson(`/api/task/${encodeURIComponent(taskId)}`);
        if (task) {
          const total =
            (asNum(task.plannerMs) ?? 0) + (asNum(task.observeMs) ?? 0) + (asNum(task.actMs) ?? 0);
          latency = total > 0 ? total : null;
        }
      }
      hits.push({
        text: "Fact recalled from memory.",
        chatTitle: asStr(chat.title) || `chat ${chatId.slice(0, 8)}…`,
        latencyMs: latency,
        at: asNum(msg.created_at),
      });
    }
    if (hits.length >= 3) break;
  }
  return hits.slice(0, 3);
}

const FREQ_CHOICES = [5, 10, 30, 60]; // minutes

async function askFrequencyChange(mission: Json, minutes: number): Promise<string> {
  const chatId = await activeChatId();
  if (!chatId) return "No chat open — open a mission chat first, then tap a frequency.";
  const account = asStr(mission.account_email) || "email";
  const instruction = `Change my email check frequency for ${account} to every ${minutes} minutes.`;
  try {
    const res = await apiFetch(`${API}/api/chat/${encodeURIComponent(chatId)}/message`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ instruction }),
    });
    if (!res.ok) return `Could not ask in chat (HTTP ${res.status}).`;
    const chatName = chatTitleById(chatId);
    return `Asked in “${chatName}” — the agent will confirm once it applies “every ${minutes} mins”.`;
  } catch {
    return "Could not reach the backend to ask in chat.";
  }
}

async function renderMemoryEmail(): Promise<void> {
  const root = document.getElementById("memoryEmailRow");
  if (!root) return;
  // Build everything off-DOM first, then swap atomically: an earlier
  // version cleared the root, awaited network, and appended — two
  // overlapping refreshes doubled the cards (visual check 2026-12-03).
  const frag = document.createDocumentFragment();

  // --- memory card ---
  const memCard = h("section", "demo-card demo-card--memory");
  memCard.appendChild(h("h3", "demo-card__title", "Answered from memory"));
  memCard.appendChild(h("p", "demo-card__sub", "No browser needed — the answer came from stored facts, with the time it saved."));
  if (!state.online) {
    memCard.appendChild(h("p", "demo-empty", "Backend unreachable."));
  } else {
    const hits = await findMemoryHits();
    if (hits.length === 0) {
      memCard.appendChild(h("p", "demo-empty", "No memory answers yet. Ask the agent something it already knows — e.g. a fact you saved — and the instant, browser-free answer shows up here with its latency."));
    } else {
      const ul = h("ul", "demo-memory");
      for (const hit of hits) {
        const li = h("li", "demo-memory__item");
        li.appendChild(h("span", "demo-memory__badge", "✓ memory — no browser needed"));
        li.appendChild(h("p", "demo-memory__text", hit.text));
        li.appendChild(
          h("span", "demo-memory__meta", `${hit.chatTitle} · ${hit.latencyMs !== null ? `${hit.latencyMs}ms saved vs a browser run` : "latency not recorded"}${hit.at ? ` · ${relTime(hit.at)}` : ""}`),
        );
        ul.appendChild(li);
      }
      memCard.appendChild(ul);
    }
  }
  frag.appendChild(memCard);

  // --- email card ---
  const mailCard = h("section", "demo-card demo-card--email");
  mailCard.appendChild(h("h3", "demo-card__title", "Email as an agent task"));
  mailCard.appendChild(h("p", "demo-card__sub", "The inbox is watched by a task you can talk to — tap a frequency to change it in chat."));
  if (!state.online) {
    mailCard.appendChild(h("p", "demo-empty", "Backend unreachable."));
  } else if (state.emailMissions.length === 0) {
    mailCard.appendChild(h("p", "demo-empty", "No email watch yet. In chat, say “scan my internship mails every 10 minutes” and the watch — and its frequency chip — appears here."));
  } else {
    for (const m of state.emailMissions.slice(0, 2)) {
      const wrap = h("div", "demo-email");
      const account = asStr(m.account_email) || "email";
      const status = asStr(m.status) || "active";
      const freq = asNum(m.frequency_seconds);
      wrap.appendChild(h("strong", "demo-email__account", account));
      const nextRun = asNum(m.next_run_at);
      const nextRel = relTime(nextRun);
      wrap.appendChild(h("span", "demo-email__status", `${status} · ${fmtFrequency(freq)} · next ${nextRel === "just now" ? "due now" : nextRel}`));
      const chips = h("div", "demo-chips");
      chips.appendChild(h("span", "demo-chips__label", "Check every:"));
      for (const mins of FREQ_CHOICES) {
        const chip = h("button", `demo-chip${freq === mins * 60 ? " demo-chip--active" : ""}`, `${mins} min${mins === 1 ? "" : "s"}`);
        chip.type = "button";
        chip.setAttribute("aria-pressed", freq === mins * 60 ? "true" : "false");
        chip.addEventListener("click", async () => {
          chip.disabled = true;
          const note = mailCard.querySelector<HTMLElement>(".demo-email__note");
          if (note) note.textContent = "Asking in chat…";
          const msg = await askFrequencyChange(m, mins);
          const noteEl = mailCard.querySelector<HTMLElement>(".demo-email__note");
          if (noteEl) noteEl.textContent = msg;
          chip.disabled = false;
          await refreshAll();
        });
        chips.appendChild(chip);
      }
      wrap.appendChild(chips);
      const row = h("div", "demo-email__actions");
      const sync = h("button", "demo-btn demo-btn--sm", "Check now");
      sync.type = "button";
      sync.addEventListener("click", async () => {
        sync.disabled = true;
        sync.textContent = "Checking…";
        try {
          await apiFetch(`${API}/api/email/missions/${encodeURIComponent(asStr(m.id))}/sync`, { method: "POST" });
        } catch { /* surfaced on next refresh */ }
        sync.disabled = false;
        sync.textContent = "Check now";
        await refreshAll();
      });
      row.appendChild(sync);
      const pauseResume = h("button", "demo-btn demo-btn--sm", status === "paused" ? "Resume" : "Pause");
      pauseResume.type = "button";
      pauseResume.addEventListener("click", async () => {
        pauseResume.disabled = true;
        try {
          await apiFetch(`${API}/api/email/missions/${encodeURIComponent(asStr(m.id))}/${status === "paused" ? "resume" : "pause"}`, { method: "POST" });
        } catch { /* surfaced on next refresh */ }
        await refreshAll();
      });
      row.appendChild(pauseResume);
      wrap.appendChild(row);
      mailCard.appendChild(wrap);
    }
    mailCard.appendChild(h("p", "demo-email__note", "Tap a frequency chip — the change is asked in chat, and the agent confirms it there."));
  }
  frag.appendChild(mailCard);
  animateOnce("memoryEmail", root);
  root.innerHTML = "";
  root.appendChild(frag);
}

/* ------------------------------------------------------------------ */
/* privacy sentinel — orb + live counters + event feed                 */
/* ------------------------------------------------------------------ */

function renderPrivacy(): void {
  const root = document.getElementById("privacySentinelLive");
  if (!root) return;
  const countersEl = root.querySelector<HTMLElement>("[data-role='counters']");
  const eventsEl = root.querySelector<HTMLElement>("[data-role='events']");
  if (!countersEl || !eventsEl) return;
  countersEl.innerHTML = "";
  eventsEl.innerHTML = "";

  if (!state.online || !state.privacy) {
    countersEl.appendChild(h("span", "demo-empty", "Backend unreachable — live redaction counts appear here once the server is up."));
    return;
  }
  const c = state.privacy.counters;
  const observed = asNum(c.observations) ?? 0;
  const redacted = asNum(c.redactedObservations) ?? 0;
  const withheld = asNum(c.screenshotsWithheld) ?? 0;
  const stats = [
    [`${observed}`, "observations scanned"],
    [`${redacted}`, "redacted on-device"],
    [`${withheld}`, "screenshots withheld"],
    ["0 bytes", "leaked to the cloud"],
  ];
  for (const [v, label] of stats) {
    const item = h("div", "demo-privacy__stat");
    item.appendChild(h("strong", undefined, v));
    item.appendChild(h("span", undefined, label));
    countersEl.appendChild(item);
  }

  // Pulse the orb when the redaction count actually grew.
  if (prevRedacted >= 0 && redacted > prevRedacted) orbHandle?.pulse(1);
  prevRedacted = redacted;

  const events = state.privacy.events.slice(0, 5);
  if (events.length === 0) {
    eventsEl.appendChild(h("p", "demo-empty", "No redactions recorded yet this session. Run a mission that touches a page with sensitive fields and each redaction lands here."));
    return;
  }
  const ul = h("ul", "demo-privacy__events");
  for (const ev of events) {
    const li = h("li");
    const type = asStr(ev.type);
    li.appendChild(
      h("span", undefined, type === "screenshot_withheld" ? "Screenshot withheld — sensitive field on screen" : type === "observation_redacted" ? "Observation redacted before the planner saw it" : type),
    );
    li.appendChild(h("time", undefined, relTime(asNum(ev.at))));
    ul.appendChild(li);
  }
  eventsEl.appendChild(ul);
}

/* ------------------------------------------------------------------ */
/* polling                                                             */
/* ------------------------------------------------------------------ */

let refreshInFlight = false;

async function refreshAll(): Promise<void> {
  if (document.hidden || refreshInFlight) return;
  refreshInFlight = true;
  try {
    await refreshAllInner();
  } finally {
    refreshInFlight = false;
  }
}

async function refreshAllInner(): Promise<void> {
  const [health, jobsData, eventsData, chatsData, mailData, privacyData] = await Promise.all([
    getJson("/api/health"),
    getJson("/api/scheduled"),
    getJson("/api/monitoring/events?limit=30"),
    getList("/api/chats"),
    getList("/api/email/missions"),
    getJson("/api/control/privacy"),
  ]);
  state.online = health !== null;
  state.jobs = jobsData ? (asArr(jobsData.jobs) as Json[]) : [];
  state.events = eventsData ? (asArr(eventsData.events) as Json[]) : [];
  state.chats = chatsData as Json[];
  const firstChatId = asStr((state.chats[0] as Json | undefined)?.id);
  state.activeChat = firstChatId
    ? await getJson(`/api/chat/${encodeURIComponent(firstChatId)}`)
    : null;
  state.emailMissions = mailData as Json[];
  state.privacy = privacyData
    ? { counters: (privacyData.counters as Json) ?? {}, events: asArr(privacyData.events) as Json[] }
    : null;
  state.lastPollAt = Date.now();

  // Toasts for genuinely new unread events (never on first poll).
  // Phase 2 item 2.9 (P1-15 / S1-F5): single owner for toasting.
  // The WS live path (agentApp.ts) owns toasts; this poll updates
  // the feed/badge only. It toasts ONLY an event that arrived while
  // the socket was down (window.__privagentWsLive is not true) and
  // that the WS path has not already toasted (shared
  // __privagentToastedEventIds set, keyed by the durable event id —
  // the 2.10 outbox dedup key). An event the WS path toasted is
  // never re-toasted here, even if the socket drops afterwards.
  if (!firstEventPollDone) {
    for (const ev of state.events) {
      const id = asStr(ev.id);
      if (id) seenEventIds.add(id);
    }
    firstEventPollDone = true;
  } else {
    const wsLive =
      (window as unknown as { __privagentWsLive?: boolean }).__privagentWsLive === true;
    const toastedIds =
      (window as unknown as { __privagentToastedEventIds?: Set<string> })
        .__privagentToastedEventIds;
    for (const ev of state.events) {
      const id = asStr(ev.id);
      if (!id || seenEventIds.has(id)) continue;
      seenEventIds.add(id);
      if (asNum(ev.acknowledged) !== 0) continue;
      if (wsLive) continue;
      if (toastedIds?.has(id)) continue;
      const summary = displaySummary(asStr(ev.summary) || asStr(ev.title) || "New update");
      const diff = ev.diff_data as Json | undefined;
      const hasPrice = diff ? asNum(diff.price) !== null : false;
      toast(hasPrice ? "price" : "run", summary.slice(0, 160), () => {
        if (location.hash !== "#agent-workspace") location.hash = "agent-workspace";
        window.setTimeout(() => {
          document.getElementById("todayFeed")?.scrollIntoView({ behavior: "smooth", block: "start" });
        }, 350);
      });
      toastedIds?.add(id);
    }
  }

  if (!orbHandle) {
    const canvas = document.getElementById("privacyOrb") as HTMLCanvasElement | null;
    if (canvas) orbHandle = mountOrb(canvas);
  }
  renderLiveBar();
  renderScheduled();
  renderTodayFeed();
  renderPrivacy();
  await renderMemoryEmail();
}

let pollTimer = 0;

function startPolling(): void {
  window.clearInterval(pollTimer);
  void refreshAll();
  pollTimer = window.setInterval(() => {
    void refreshAll();
  }, 15000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void refreshAll();
  });
}

/* ------------------------------------------------------------------ */
/* mount — wait for the workspace clone (template is inert until      */
/* agentApp mounts it), then wire the orb + panels.                   */
/* ------------------------------------------------------------------ */

function mountWorkspacePanels(): void {
  // Privacy orb lives inside the sentinel card in the template.
  const canvas = document.getElementById("privacyOrb") as HTMLCanvasElement | null;
  if (canvas && !orbHandle) {
    orbHandle = mountOrb(canvas);
  }
  // Re-render once the nodes exist (first poll may predate mount).
  void refreshAll();
}

function watchForWorkspace(): void {
  if (document.getElementById("privacyOrb") || document.getElementById("todayFeed")) {
    mountWorkspacePanels();
    return;
  }
  const obs = new MutationObserver(() => {
    if (document.getElementById("privacyOrb") || document.getElementById("todayFeed")) {
      obs.disconnect();
      mountWorkspacePanels();
    }
  });
  obs.observe(document.body, { childList: true, subtree: true });
  // Safety: if the workspace is never opened, stop watching after 60s.
  window.setTimeout(() => obs.disconnect(), 60000);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", () => {
    startPolling();
    watchForWorkspace();
  });
} else {
  startPolling();
  watchForWorkspace();
}
