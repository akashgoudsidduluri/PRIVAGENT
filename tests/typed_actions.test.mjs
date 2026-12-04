import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const root = new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const app = readFileSync(join(root, "src/agentApp.ts"), "utf8");
const panels = readFileSync(join(root, "src/visuals/demoPanels.ts"), "utf8");

// ---------------------------------------------------------------------------
// Phase 2 item 2.19 (S7-7/8): typed actions + digest-vs-alert.
// The feed and the timeline render actions from the typed outbox
// fields (action_label/action_url) and never regex a URL out of
// prose; a daily_price digest gets its own DIGEST badge; an old row
// with no action fields renders no link.
// ---------------------------------------------------------------------------

test("feed badges a digest row as DIGEST", () => {
  assert.ok(panels.includes('"DIGEST"'), "feed never renders a DIGEST badge");
  const feed = panels.match(/function renderTodayFeed\(\)([\s\S]*?)\nfunction /);
  assert.ok(feed, "renderTodayFeed not found");
  assert.ok(
    feed[1].includes('scheduled_digest') && feed[1].includes('result_kind'),
    "feed badge does not distinguish digests by kind/result_kind",
  );
});

test("feed renders its link from typed action fields, never from prose", () => {
  const feed = panels.match(/function renderTodayFeed\(\)([\s\S]*?)\nfunction /);
  assert.ok(feed, "renderTodayFeed not found");
  assert.ok(feed[1].includes("typedActionUrl"), "feed does not use typedActionUrl");
  assert.ok(feed[1].includes("ev.action_url"), "feed does not read ev.action_url");
  assert.ok(feed[1].includes("ev.action_label"), "feed does not read ev.action_label");
  assert.ok(!feed[1].includes("firstUrl(summary)"), "feed still regexes a URL out of the prose summary");
  assert.ok(!panels.includes("function firstUrl"), "firstUrl prose-URL helper still exists");
});

test("typed action URLs are validated (relative as-is, absolute http(s) only)", () => {
  const helper = panels.match(/function typedActionUrl([\s\S]*?)\n}/);
  assert.ok(helper, "typedActionUrl helper not found");
  assert.ok(helper[1].includes('startsWith("/")'), "relative /api paths not passed through");
  assert.ok(helper[1].includes("safeHttpUrl"), "absolute URLs not validated via safeHttpUrl");
});

test("timeline alert renders the typed action link", () => {
  const render = app.match(/function renderMonitorAlert([\s\S]*?)\nasync function pullMissedEvents/);
  assert.ok(render, "renderMonitorAlert not found");
  assert.ok(render[1].includes("ev.action_url"), "timeline alert does not read ev.action_url");
  assert.ok(render[1].includes("ev.action_label"), "timeline alert does not read ev.action_label");
  assert.ok(render[1].includes("safeHttpUrl"), "timeline action URL not validated");
});

test("MonitorAlert carries the typed action fields", () => {
  const iface = app.match(/interface MonitorAlert \{([\s\S]*?)\n\}/);
  assert.ok(iface, "MonitorAlert interface not found");
  for (const field of ["action_label", "action_url", "result_kind", "status"]) {
    assert.ok(iface[1].includes(field), `MonitorAlert lacks ${field}`);
  }
});
