import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { buildTimelineRows } from "../src/timeline.ts";

const root = new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const read = (p) => readFileSync(join(root, p), "utf8");

test("agentApp addStepItem propagates step status/resultOk so failed steps never render as Completed", () => {
  const src = read("src/agentApp.ts");
  assert.match(
    src,
    /function addStepItem\(message: string, stepNum\?: number, status\?: string, resultOk\?: boolean\)/,
    "addStepItem must accept status and resultOk",
  );
  assert.ok(
    src.includes("agent-step-item--failed") && src.includes('${isFailed ? "Failed" : "Completed"}'),
    "addStepItem must style failed steps with --failed and label them Failed",
  );
  assert.ok(
    src.includes("addStepItem(st.message, st.stepNum, st.status, st.result_ok)"),
    "task polling/history step hydration must pass st.status and st.result_ok",
  );
  assert.ok(
    src.includes("addStepItem(p.message, p.stepsDone, p.stepStatus ?? undefined, p.stepResultOk ?? undefined)"),
    "WS progress handler must pass p.stepStatus and p.stepResultOk",
  );

  // Parity with timeline.ts for failed step #1
  const rows = buildTimelineRows(
    [{ step: 1, action: "navigate", batched: false, cache: "miss", checker_skipped: false, total_ms: 15700, overhead_ms: 15700 }],
    [{ stepNum: 1, message: "Step 1: Navigation to Wikipedia failed", status: "failed", result_ok: false }],
  );
  assert.equal(rows[0].status, "failed");
});
