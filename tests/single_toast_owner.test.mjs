import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const root = new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const app = readFileSync(join(root, "src/agentApp.ts"), "utf8");
const panels = readFileSync(join(root, "src/visuals/demoPanels.ts"), "utf8");

// ---------------------------------------------------------------------------
// Phase 2 item 2.9 (P1-15 / S1-F5): single owner for toasting. The WS
// live path owns toasts; the demo-panels poll updates feed/badge
// only, toasting solely events that arrived while disconnected.
// ---------------------------------------------------------------------------

test("agentApp publishes the WS live flag on open/close/error", () => {
  assert.ok(
    app.includes("__privagentWsLive"),
    "agentApp never publishes __privagentWsLive",
  );
  const open = app.match(/ws\.onopen = \(\) => \{([\s\S]*?)\n  \};/);
  assert.ok(open, "no ws.onopen handler");
  assert.ok(
    open[1].includes("__privagentWsLive") || open[1].includes("setWsLive(true)"),
    "onopen does not set the live flag",
  );
  const close = app.match(/ws\.onclose = \(\) => \{([\s\S]*?)\n  \};/);
  assert.ok(close, "no ws.onclose handler");
  assert.ok(
    close[1].includes("__privagentWsLive") || close[1].includes("setWsLive(false)"),
    "onclose does not clear the live flag",
  );
  const error = app.match(/ws\.onerror = \(\) => \{([\s\S]*?)\n  \};/);
  assert.ok(error, "no ws.onerror handler");
  assert.ok(
    error[1].includes("__privagentWsLive") || error[1].includes("setWsLive(false)"),
    "onerror does not clear the live flag",
  );
});

test("agentApp records every WS toast in the shared toasted-ids set", () => {
  assert.ok(
    app.includes("__privagentToastedEventIds"),
    "agentApp never touches __privagentToastedEventIds",
  );
  const render = app.match(/if \(opts\?\.toast !== false\) \{([\s\S]*?)\n  \}/);
  assert.ok(render, "renderMonitorAlert toast branch not found");
  assert.ok(
    render[1].includes("__privagentToastedEventIds") || render[1].includes("sharedToastedEventIds"),
    "WS toast does not record the event id in the shared set",
  );
});

test("demoPanels poll never toasts while the WS is live", () => {
  const poll = panels.match(/Toasts for genuinely new unread events([\s\S]*?)if \(!orbHandle\)/);
  assert.ok(poll, "poll toast block not found in demoPanels");
  const body = poll[1];
  assert.ok(body.includes("__privagentWsLive"), "poll does not read __privagentWsLive");
  assert.ok(
    body.includes("if (wsLive) continue"),
    "poll does not skip toasting while the WS is live",
  );
});

test("demoPanels poll skips events the WS path already toasted", () => {
  assert.ok(
    panels.includes("__privagentToastedEventIds"),
    "demoPanels never reads __privagentToastedEventIds",
  );
  assert.ok(
    panels.includes("toastedIds?.has(id)"),
    "poll does not check the shared toasted-ids set before toasting",
  );
});

test("missed-event pull stays quiet (no toast storm on reconnect)", () => {
  assert.ok(
    app.includes("renderMonitorAlert(ev, { toast: false })"),
    "pullMissedEvents no longer renders missed alerts quietly",
  );
});
