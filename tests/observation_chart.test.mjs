import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { buildObservationChart, chartSummary, titleChangeMarkers } from "../src/visuals/observationChart.ts";

const root = new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const panels = readFileSync(join(root, "src/visuals/demoPanels.ts"), "utf8");

// ---------------------------------------------------------------------------
// Phase 2 item 2.20 (S7-5): observation charts. The chart renders
// from the 2.11 history endpoint payload (GET /api/scheduled/{id}/runs
// -> { runs: [...] oldest first, baseline = runs[0] }) — never from
// single-state storage. Price-over-time as a line + dots; title
// changes as markers.
// ---------------------------------------------------------------------------

// Endpoint-shaped payload: two price runs, baseline then a drop.
const PRICE_RUNS = [
  { id: "r1", run_at: 1765000000, outcome: "completed", status: "observed", kind: "price", price: 45990, previous_price: null, text_hash: "a".repeat(64), page_title: "Onida AC", result_id: "res-1" },
  { id: "r2", run_at: 1765086400, outcome: "completed", status: "changed", kind: "price", price: 32990, previous_price: 45990, text_hash: "b".repeat(64), page_title: "Onida AC", result_id: "res-2" },
];

test("price series renders a line through both runs with the baseline dot first", () => {
  const svg = buildObservationChart(PRICE_RUNS);
  assert.ok(svg, "no SVG for a priced series");
  assert.ok(svg.includes("<polyline"), "price line missing");
  assert.ok(svg.includes("Baseline: ₹45,990"), "first dot is not labelled Baseline");
  assert.ok(svg.includes("Check: ₹32,990"), "second dot missing");
  // The line goes down: the second point's y is greater (SVG y grows down).
  const pts = svg.match(/points="([^"]+)"/)[1].split(" ").map((p) => p.split(",").map(Number));
  assert.equal(pts.length, 2);
  assert.ok(pts[1][1] > pts[0][1], "price drop should slope down");
  assert.ok(svg.includes("2 runs · price ₹45,990 → ₹32,990"), "aria-label summary wrong");
});

test("title change between runs renders a marker; the baseline never does", () => {
  const runs = [
    { run_at: 1765000000, page_title: "Welcome to Python.org", text_hash: "a".repeat(64) },
    { run_at: 1765086400, page_title: "Welcome to Python.org — new release", text_hash: "b".repeat(64) },
    { run_at: 1765172800, page_title: "Welcome to Python.org — new release", text_hash: "b".repeat(64) },
  ];
  const markers = titleChangeMarkers(runs);
  assert.equal(markers.length, 1, "exactly one title change");
  assert.equal(markers[0].label, "Welcome to Python.org — new release");
  const svg = buildObservationChart(runs);
  assert.ok(svg.includes("Title changed: Welcome to Python.org — new release"), "marker missing from SVG");
  assert.ok(svg.includes("1 title change"), "summary missing the marker count");
});

test("no marker when titles are equal or both absent with equal hashes", () => {
  const sameTitle = [
    { run_at: 1, page_title: "Same", text_hash: "a" },
    { run_at: 2, page_title: "Same", text_hash: "a" },
  ];
  assert.deepEqual(titleChangeMarkers(sameTitle), []);
  const noTitle = [
    { run_at: 1, page_title: null, text_hash: "a" },
    { run_at: 2, page_title: null, text_hash: "a" },
  ];
  assert.deepEqual(titleChangeMarkers(noTitle), []);
  // Hash-only change (no titles recorded) still marks.
  const hashChange = [
    { run_at: 1, page_title: null, text_hash: "a" },
    { run_at: 2, page_title: null, text_hash: "b" },
  ];
  assert.equal(titleChangeMarkers(hashChange).length, 1);
});

test("single priced run renders one dot, no line, no divide-by-zero", () => {
  const svg = buildObservationChart([PRICE_RUNS[0]]);
  assert.ok(svg, "no SVG for a single run");
  assert.ok(!svg.includes("<polyline"), "single point must not draw a line");
  assert.ok(svg.includes("Baseline: ₹45,990"));
  assert.ok(svg.includes("1 run · price ₹45,990"));
});

test("empty series and nothing-to-draw series return null", () => {
  assert.equal(buildObservationChart([]), null);
  assert.equal(buildObservationChart(null), null);
  assert.equal(buildObservationChart([
    { run_at: 1, price: null, page_title: null, text_hash: "a" },
    { run_at: 2, price: null, page_title: null, text_hash: "a" },
  ]), null);
});

test("chartSummary reads the series, not a single state", () => {
  assert.equal(chartSummary(PRICE_RUNS), "2 runs · price ₹45,990 → ₹32,990");
  assert.equal(chartSummary([PRICE_RUNS[0]]), "1 run · price ₹45,990");
});

test("job card fetches the runs endpoint and renders the chart from it", () => {
  assert.ok(panels.includes("buildObservationChart"), "demoPanels never calls the chart builder");
  assert.ok(
    panels.includes("/api/scheduled/${encodeURIComponent(jobId)}/runs"),
    "job card does not fetch the runs endpoint",
  );
  const fill = panels.match(/async function fillJobChart([\s\S]*?)\nfunction renderScheduled/);
  assert.ok(fill, "fillJobChart not found");
  assert.ok(!fill[1].includes("last_outcome"), "chart reads single-state last_outcome instead of the series");
  assert.ok(!fill[1].includes("innerHTML ="), "chart slot uses innerHTML assignment");
  assert.ok(panels.includes('h("div", "demo-job__chart")'), "chart slot missing from the job card");
  assert.ok(panels.includes("fillJobChart(id, chartSlot"), "job card never fills the chart slot");
});
