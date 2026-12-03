# Stream C — Correct Task Routing + Background Execution: design

Date: 2026-12-03. Repo: `~/workspace/PrivAgent`, local main 6 commits ahead of
origin `90dcfa8` plus uncommitted Phase 1 fixes. Status of the preserved
baseline (verified before writing this doc, not re-implemented):

- `backend/app/browser_read.py` exists: headless-Chromium render of a public
  page, `--dump-dom`, same structured extraction as the HTTP path
  (JSON-LD > microdata > meta > price-element, never a body-text currency
  scan), bounded (40 s/render, 2 attempts), no cookies/credentials.
- `backend/app/monitor_check.py::read_price_once` / `fetch_observation_with_browser_fallback`
  do static-HTTP first, rendered-browser second, and return an honest
  `ok=False` + reason when both fail (Phase 2 H2 fix).
- `backend/app/scheduler.py::_run_price_job_direct` routes a scheduled
  `price_check` job to a direct read (no `run_task`, no artifact).
  Verified by `backend/tests/test_browser_price.py`
  (`test_execute_job_price_check_is_direct_read_no_artifact`).
- Recorded baseline in MEMORY.md 2026-12-03 ~20:46 IST: backend 2196 /
  frontend 86 / extension 222; Flipkart ₹8,999 live (static JSON-LD and
  browser-rendered). Those numbers are the preserved baseline; this stream
  does not re-prove them, it must not regress them.
- Relevant-suite baseline measured in this VM before Stream C changes:
  `test_browser_price.py + test_scheduler.py + test_stream_e_regressions.py
  + test_objective_routing.py` = **80 passed, 1 xpassed** (pytest 9.2.0,
  `~/.venvs/privagent`).
- After Stream C changes (same VM, same venv): the new Stream C file
  is **26 passed**; the 18-file neighbouring set (price, scheduler,
  monitoring, research, routing, artifact, email-routing) is **284
  passed, 1 xpassed**; the full backend suite is **2305 passed, 12
  skipped, 1 xfailed, 21 xpassed, 0 failed** (187 s). The full-suite
  total is higher than the preserved 2196 baseline because sibling
  streams added tests in the same tree during this session
  (`test_adaptive_retrieval.py`, `test_generalized_extraction.py`,
  `test_generalized_monitoring.py`); no pre-change full-suite run was
  done in this VM, so the honest before/after comparison is the
  relevant-subset one (80 → 80 + 26 new, 0 failures in both). The
  full suite also reports 21 xpassed — all in pre-existing
  `xfail(strict=False)`-marked tests in `test_generalization_s5.py`,
  `test_objective_routing.py` and `test_ssrf_stream_d.py` (Phase 2
  L4's known-failure markers), none in Stream C files and none in
  files this stream changed; the relevant-subset baseline already
  contained an xpass before the changes.

## 1. Routing root cause (file:line evidence)

A scheduled job stores only raw text. `monitoring_orchestration.py:554-650`
(`orchestrate_schedule`) stores `instruction = entities.get("instruction")
or raw` — but the schedule objective's entities carry `"task"`, not
`"instruction"`, so the stored instruction is the operator's whole sentence
including the cadence clause. `scheduler.py:345-361` (`create_job` →
`concretise_schedule_instruction`) appends a run-time rule to that text.
At run time `scheduler.py:1109-1190` (`execute_job`) re-derives the job's
type from that text:

1. `scheduler.py:1047-1107` (`_run_price_job_direct`) handles exactly one
   type: `build_objective(instruction).primary_intent == "price_check"`.
   A price job whose wording carries an interval / monitor verb / schedule
   cadence is **not** `price_check` — `objective.py:1240-1279`
   (`_price_check_fires`) returns False when `interval is not None or
   condition is not None` or a monitor verb / schedule cadence is present,
   and cascade §6 (`_monitor_intent`, `objective.py:1190-1238`) claims it
   as `monitor_product` instead. So the one carve-out misses exactly the
   scheduled form of the price ask.
2. Everything else falls to `scheduler.py:1193-1230` (`start_job` →
   `agentLoop.run_task`), which re-classifies the same text a second time
   through a *different* classifier (`intent_router.classify_intent` +
   `resolve_dispatch`, `agentLoop.py:5652-5695`) that disagrees with the
   objective cascade. A monitoring objective can therefore be a monitor
   at creation and a research mission at execution.
3. The research path has no artifact gate. `research/pipeline.py:194-224`
   (`detect_all_requested_formats`, `default="pdf"`) and
   `loop_research.py:462-470` (`detect_all_requested_formats(...,
   default="docx")`) **invent** a deliverable format when the user named
   none. `agentLoop.py:4379-4555` (`_run_http_research_path`) then treats
   "no artifact produced" as a task failure (`if not arts: ... state =
   "failed"`), i.e. research completion *requires* an artifact.
   `_finalize_research_summary` (`loop_research.py:577-633`) renders
   unconditionally. That is the exact point a monitoring objective
   becomes a PPTX: misrouted into RESEARCH_TASK, the pipeline defaults
   a format, the finalizer renders it, the scheduler finalizer
   (`scheduler.py:631-645`, `_run_summary_for`) reports the filename
   as the answer.
4. The same re-derivation happens everywhere: `monitoring_scheduler.py:485-573`
   (`execute_monitor`) re-decides per tick whether a watch is an HTTP check
   or a `run_task` browser mission based on `hub.extension_ws is None`
   (extension presence, not task type); email missions re-derive from
   `condition_type == "email_intelligence"`. There was no single routing
   table, no persisted task type, and no output contract per type.

## 2. Taxonomy (`backend/app/task_types.py` — stdlib only, no app imports)

| TaskType | Meaning | Execution strategy | Output contract |
|---|---|---|---|
| `OBSERVATION` | one-off check / monitoring tick (price, stock, website change, GitHub release, listing scan) | direct isolated observation: HTTP → headless Chromium; never the user's extension tab, never `run_task` | `MonitoringObservation`: structured observation + verification status + condition evaluation + notification decision. Never an artifact, never a watch/job created. |
| `WATCH_MANAGEMENT` | create / update / pause / resume / cancel a watch | `orchestrate_monitor` / `orchestrate_monitor_update` (persist row + baseline) | watch row verified by re-read + baseline or honest `baseline_pending`. No artifact. |
| `RESEARCH` | multi-source investigation | HTTP research pipeline (`run_http_research_pipeline`); browser loop only as fallback | research results: sources + claims + synthesis. Artifact **only** when explicitly requested (see §3). |
| `ARTIFACT` | render a deliverable from existing/new research | artifact pipeline, explicit format only | verified artifact file (read-back gate) + download reference. |
| `BROWSER_ACTION` | act in the user's browser (navigate, click, fill, observe a logged-in page) | extension browser loop, new tab; never a background tick | verified browser observation + requested outcome. |
| `CONVERSATIONAL` | question / greeting / explanation, no live data needed | conversational sink (model call, memory first) | text answer; prices/facts labelled unverified when not live-checked. |
| `EMAIL_SCAN` | scan / manage an inbox mission | email-intelligence tick / companion handlers | scan summary + classified items; never auto-trash on a fallback verdict (H6 — owned by the 25-finding work, this contract only reserves the slot). |
| `SCHEDULE_MANAGEMENT` | create / update / cancel a scheduled job | `orchestrate_schedule` | job row verified by re-read + receipt. The job's *payload* is classified separately at creation and persisted (see §4). |
| `CONNECTOR` | Gmail/Calendar/Drive/MCP/UCP via native API | connector runner | execution receipt (id, status). Never silently falls back to the browser. |

Routing is one table, `TASK_TYPE_BY_OBJECTIVE_INTENT` in `task_types.py`,
keyed on `objective.primary_intent` (the structured objective, never
re-matched keywords). `classify_task_type()` takes an objective dict (or
raw text + `build_objective` result) and returns a `RoutingDecision`
(task type, strategy, `artifact_allowed`, `browser_needed`,
`browser_isolated`, reason, source intent). Every executor consults it;
none re-invents it.

## 3. Artifact rule

An artifact is produced **only** when explicitly requested:

- the instruction names a format (`pdf|docx|pptx|xlsx|csv|markdown|html`)
  or a deliverable noun with a creation verb ("generate a presentation",
  "export as Excel"), or
- the objective's `deliverables` contain `artifact:<fmt>`, or
- a caller that already resolved an explicit request passes
  `requested_format` / `deliverable_type` (the intent router sets these
  only from explicit text — `intent_router.is_research_or_deliverable_request`
  defaults a format from a deliverable *type* the user named, e.g.
  "presentation" → pptx, which counts as explicit).

Defaults are **not** requests. Concretely: `research/pipeline.py`
`parse_research_objective` no longer defaults formats to `["pdf"]`
(it returns `[]` when nothing is explicit; `detect_all_requested_formats`
keeps its `default` parameter for direct callers that genuinely want one),
and `loop_research._finalize_research_artifacts` refuses to render when
no explicit signal is present (sets `working_memory["artifact_not_requested"]`,
returns None, records no error). `_finalize_research_summary` then returns
the research results as-is, and `_run_http_research_path` completes the
task on research results instead of failing it for a missing file.

Why not keep the default? The default is what turned a bare research ask
into a file, and a misrouted monitoring ask into a PPTX. A research task's
completion criteria (objective.py `COMPLETION_CRITERIA["research"]`) already
say "artifact file exists … (when an artifact was requested)" — the code
did not honour its own contract.

Alternatives considered: (a) keep the default but suppress it for
background/scheduled tasks only — rejected: the same misrouting hits
interactive turns (a simple question becoming a browser mission, an
email scan becoming a cleaning mission — see §5), and a background-only
carve-out is exactly the narrow-handler pattern this stream must not
repeat; (b) require a confirmation before any artifact — rejected: it
adds friction to the explicit case ("generate a PDF") which is already
unambiguous; (c) move the gate to the UI — rejected: the backend is the
enforcement point, the UI is a second surface.

## 4. Scheduled jobs: persist the type at creation

`scheduled_jobs` gains a `task_type` column (idempotent ALTER in
`scheduler._ensure_scheduler_schema`, same pattern as the existing
lifecycle columns). `create_job` / `update_job` derive it once, from the
objective built at creation time, via `task_types.classify_task_type`;
`execute_job` uses the stored value when present and derives it
deterministically (same function) for pre-fix rows. The generalisation
of `_run_price_job_direct` is `_run_observation_job_direct`: any job
whose stored/derived type is `OBSERVATION` with a target URL runs the
direct isolated observation (price via `read_price_once`, other
observations via `fetch_observation_with_browser_fallback`), evaluates
its condition against the previous run's observation, and finalises
through the existing `_finalize_scheduled_run` (short notification +
no-change silence unchanged). It never calls `run_task`, never mints
an artifact, never creates a watch. Non-observation jobs keep the
existing `run_task` path unchanged (control test in
`test_browser_price.py::test_execute_job_non_price_job_still_uses_run_task`
must keep passing).

## 5. Other branches audited for the same misrouting

- **Simple question → browser mission.** `intent_router` step 9c / the
  `extension_connected` context routes "latest release" questions to the
  browser only when the extension is connected; otherwise they fall to
  the conversational sink and are answered from model knowledge with no
  source (Phase 2 M2). Under the taxonomy a fact question about the
  world is `OBSERVATION` (single live lookup, HTTP first), not
  `CONVERSATIONAL` and not `RESEARCH`. The routing table records this;
  the full re-route of fact questions through the HTTP research pipeline
  is follow-up work (needs a source-citation contract in the sink),
  flagged, not silently done here.
- **Email scan → cleaning mission.** `agentLoop` NON_BROWSER chain
  (§2) already guards email turns (`_is_email_turn`) before the
  EXPORT/RESUME research dispatch, and the email interval branch is
  guarded by an active-mission check. The taxonomy adds `EMAIL_SCAN`
  as a distinct type so a future handler cannot re-route an inbox scan
  into a research/export flow; no handler logic is changed here.
- **Monitoring tick → browser mission.** See §6.
- **Job discovery / spreadsheet ask.** `agentLoop` intercepts it before
  the browser gate and runs the deterministic pipeline; its XLSX is
  explicit (the ask names a spreadsheet). Unchanged, recorded as the
  one legitimate "research-shaped task that produces a file" because
  the file was requested.
- **Compound tasks.** A compound instruction is split into parts, each
  part classified independently; the parent never inherits a part's
  artifact permission. Unchanged in code; the routing table applies
  per part.

## 6. Background execution (§7)

Policy (`task_types.BackgroundExecutionPolicy`, enforced in
`monitoring_scheduler.execute_monitor` and `scheduler.execute_job`):

1. **Monitoring ticks never use the user's extension tab.** The old
   branch (`monitoring_scheduler.py:545-573`) ran `run_task("Open
   {url} and observe…")` whenever the extension was connected — that
   navigates/focuses a tab in the user's Chrome (`ensureTabActive`
   in `extension/src/actionExecutor.ts:1226`). The new order is:
   HTTP → headless Chromium (`check_monitor_http`, fresh
   `--user-data-dir` profile, no cookies, no user tab) → honest
   failure. Headless Chromium is the isolation mechanism: it is a
   separate process/profile, not the user's browser.
2. **Global action lock stays, but background work does not queue
   behind it.** `hub.py:223-227` (`_action_lock`, up to 45 s per
   action, Phase 2 H7) serialises extension actions across chats.
   Monitoring ticks no longer take the lock at all (they do not call
   `send_action`). Interactive browser tasks still do; the lock is
   out of scope for this stream except for the helpers added to
   `hub.py` (`active_user_task_ids`, `has_active_user_task`) so a
   background executor can *decide* without taking it. A per-action
   budget / "tab busy, queued" signal is follow-up for the
   25-finding work (it touches the same lock H7 owns).
3. **Concurrency cap stays 5, per-mission isolation is by timeout,
   not by slot.** `monitoring_scheduler.claim_due(limit=5)` and
   `scheduler.claim_due_jobs(limit=5)` are unchanged; a slow check
   still occupies a slot, but a tick's HTTP/headless read is bounded
   (`FETCH_TIMEOUT_S`, 40 s render cap) and a failure is recorded
   per mission (`_record_monitor_failure`, 5-strike rule), so one
   slow mission cannot poison the others' state. True per-mission
   worker-pool isolation is follow-up (M10).
4. **Chrome requirement is communicated, not logged-only.**
   `task_types.browser_requirement_text()`:
   > "Browser-based monitoring needs Chrome running with the
   > PrivAgent extension connected. Chrome is not running or the
   > extension is not connected — this tick is recorded as
   > browser_disconnected and no observation was fabricated."
   It is returned as the `MonitoringObservation.reason` / failure
   reason whenever a browser leg is required and unavailable, and
   surfaced in the monitoring failure record. Frontend wiring of
   the status string (workspace status strip) is follow-up for the
   25-finding batch — this stream does not touch `src/` (see §8).
5. **Honest unavailability.** When no browser is available
   (no Chromium binary *and* no extension), a monitoring tick
   returns status `browser_disconnected` (`MonitoringObservation.status`),
   `ok=False`, no price/text invented. `read_price_once` already
   returns `ok=False` in that case; the observation wrapper labels
   it explicitly instead of burying it in a generic reason string.

## 7. Evidence / academic defensibility (per decision)

| Decision | Why selected | Alternatives considered | Trade-offs | Performance | Privacy | Verified (label) | Remaining limitations |
|---|---|---|---|---|---|---|---|
| Single routing table keyed on structured objective | One place where type is decided; stops classifier drift between creation and execution | Per-handler if/elif (status quo); LLM-only routing (nondeterministic, untestable) | Objective builder must stay correct; semantic overrides still possible via `resolve_dispatch` | No extra model call; pure function, microseconds | No new data flows; objective already exists | FIXTURE (new tests, §8) | Semantic classifier can still override; table must be updated when a new intent is added |
| Persist `task_type` on the job row | Execution must not re-derive what creation already decided | Derive at execution (status quo — the bug); store full objective JSON (heavier, schema churn) | One idempotent ALTER; old rows derive deterministically | One `build_objective` call at creation, none at execution | No new PII; type label only | FIXTURE | Pre-fix rows still derive; a job edited to a different payload re-derives in `update_job` |
| Artifact only when explicitly requested | The PPTX bug is a default, not a request; contract in `objective.py` already says "(when requested)" | Background-only suppression; confirm-before-artifact | Bare research now returns text results, not a file — a behaviour change callers must know | Fewer renders = faster research completion, less disk | Fewer files written = less exfiltration surface | FIXTURE + existing suite (no regressions) | EXPORT/RESUME branches still default a format from a prior explicit request (intended); session-memory `requested_format` can resurrect a stale explicit request |
| Direct isolated observation for scheduled observation jobs | Reuses the verified browser fix; no user tab, no planner, no artifact | Keep `run_task` for all non-price jobs (status quo — the bug); always use extension (yanks tab) | Loses planner judgement on the tick (by design: a tick is a read, not a judgement) | HTTP ~1 s, headless render ≤40 s ×2, vs a full planner loop (minutes) | Headless profile is fresh per render; no cookies/credentials; URL gate unchanged | FIXTURE (local 127.0.0.1 server) + LIVE (Flipkart ₹8,999, prior stream) | Headless Chromium can be blocked by anti-bot pages; then the tick fails honestly instead of using the logged-in extension |
| Monitoring ticks never use the extension | The extension drives the user's live tab; a tick is background work | Use extension when connected (status quo); use extension only for JS-heavy pages | Logged-in / paywalled pages cannot be monitored by ticks (they need the extension) — documented as a limitation, not worked around | No lock contention with interactive tasks | No browsing of the user's session from background code | FIXTURE | A watch on a page that only renders in the logged-in browser will now fail honestly every tick until a logged-in observation path is designed |
| Honest `browser_disconnected` status | A fabricated observation is worse than a missed tick; demo must not present fake data | Silent skip; retry-forever; fall back to stale baseline (M7 risk) | Missed ticks are visible as failures, which is correct but noisier | No wasted retries | No stale data served as current | FIXTURE | Status string needs a UI surface (follow-up) |

## 8. Shared implementation plan (with the forthcoming 25-finding work)

**Stream C owns:** `backend/app/task_types.py` (new),
`backend/app/research/pipeline.py` (formats default only),
`backend/app/loop_research.py` (artifact gate only),
`backend/app/agentLoop.py` (`_run_http_research_path` no-artifact
completion only), `backend/app/scheduler.py` (`task_type` column +
`_run_observation_job_direct` only), `backend/app/monitoring_scheduler.py`
(`execute_monitor` isolated-observation order only),
`backend/app/hub.py` (read-only helpers only — no lock change),
`backend/tests/test_stream_c_task_routing.py` (new),
`docs/stream-c-task-routing-design.md` (this file).

**Shared files touched and how (do not overwrite):**
- `scheduler.py` — Stream C adds one column + generalises the direct
  path; it does **not** touch claim/watchdog/finalizer logic.
  The 25-finding work must not remove `_run_observation_job_direct`
  or the `task_type` column.
- `monitoring_scheduler.py` — Stream C changes only the http(s)
  branch of `execute_monitor`; email path, claim, failure counting,
  outbox untouched.
- `loop_research.py` / `research/pipeline.py` — Stream C changes
  only the format-default / artifact-gate behaviour; renderers,
  verification gate, and package model untouched.
- `agentLoop.py` — Stream C changes only the no-artifact completion
  branch of `_run_http_research_path`; no other dispatch branch.
- `hub.py` — Stream C adds read-only helpers; the `_action_lock`
  (H7) is untouched and owned by the 25-finding work.

**25-finding work owns (Stream C does NOT fix):** C1 DB init
(`db.py`/`main.py`), C2 silent mock fallback (`agentLoop._provider_for_config`),
C3 WebSocket auth (`main.py` WS endpoints), H6 email auto-trash
(`email_intelligence/classifier.py`), H3 OAuth redirect
(`connectors/oauth.py`), H4 connector health (`connectors/oauth.configured`).
**Routing touchpoints with those fixes:** C2 — the routing table
assumes a real provider exists for RESEARCH/CONVERSATIONAL; if C2
makes "no provider" raise, `classify_task_type` is unaffected (it is
provider-free) but `_run_http_research_path` already fails honestly
on mock/no-provider and must keep doing so; C3 — background ticks
never open a WebSocket, so C3's token requirement does not affect
them; H4 — `browser_requirement_text` / capability reporting should
reuse H4's token-health result when it lands (a dead Gmail token
must not be reported as "connected" next to a browser status);
H6 — `EMAIL_SCAN` output contract reserves "never auto-trash on a
fallback verdict"; the classifier fix must honour it.

**Integration + test order for merging both batches:**
1. Land Stream C first (routing/contracts are the interface the
   25-finding fixes plug into); run the relevant suites
   (§9) + the full backend suite.
2. Land the 25-finding criticals (C1/C2/C3/H6/H3/H4) on top; re-run
   the same suites — any failure in `test_stream_c_task_routing.py`
   means a critical fix broke a routing contract, not the reverse.
3. Integration tests: scheduled observation job end-to-end (fixture
   server), monitoring tick with extension connected (laptop Chrome),
   research with and without an explicit format (fixture).
4. Real-world verification on the laptop (Chrome + extension):
   two concurrent chats, a Flipkart price tick, a website-change
   tick, a bare research ask (no file expected).
5. Final review + explicit user approval, then push. No push before
   that (user instruction 2026-12-03 20:48 IST).

## 8a. Residual routing quirks found while testing (not fixed here)

These are objective-cascade behaviours discovered by the new tests.
Fixing them would re-route existing research/email turns, so they are
flagged for the 25-finding work, not changed in this stream:

1. `artifact_request` is near-unreachable from `build_objective`:
   cascade §9 (research/deliverable: a deliverable word + a creation
   verb) fires before §10 (export), so "export the previous analysis
   as a PDF" classifies as `research`. Export turns are actually
   routed by `intent_router.is_export_deliverable_directive` →
   `EXPORT_EXISTING_PACKAGE`, not by the objective. The routing table
   maps `artifact_request` correctly when it occurs, and the artifact
   gate in `loop_research` (explicit `requested_format`) is what
   protects export turns in practice.
2. "watch my inbox for interview invitations" classifies as
   `monitor_website`, not `monitor_inbox` ("monitor my inbox …" is
   the wording that yields `monitor_inbox`). The live email branches
   in `agentLoop` use their own regexes, so email handling is not
   broken by this — but any future handler that routes on the
   objective alone would misroute a "watch my inbox" turn into a
   website watch.
3. "watch Acme Phone X … below 5000" classifies as `monitor_website`
   (the product extractor does not pick up "Acme Phone X" as a
   product noun). Both intents route to OBSERVATION in the scheduled
   context, so no behaviour difference — but a watch-creation turn
   for it would create a website watch, not a product watch.

## 9. Tests

New file `backend/tests/test_stream_c_task_routing.py` (FIXTURE unless
marked otherwise):

- routing table: `price_check` / `monitor_product` / `monitor_website` /
  `monitor_new_listings` → OBSERVATION, never ARTIFACT; `research` →
  RESEARCH with `artifact_allowed=False` when no format is named and
  True when one is; `artifact_request` → ARTIFACT; `browser_task` →
  BROWSER_ACTION; `conversational` → CONVERSATIONAL; `monitor_inbox` →
  EMAIL_SCAN; `schedule_task` → SCHEDULE_MANAGEMENT.
- artifact explicitness: "research transformers" → no artifact;
  "research transformers and generate a PDF" → pdf; "give the
  comparison in an Excel" → xlsx; a monitoring objective never
  produces an artifact even when its text mentions "report".
- scheduler: a scheduled `monitor_website` job (fixture server,
  text change) and a scheduled stock/release check run the direct
  observation path, produce no artifact, and record a structured
  observation; a scheduled research job still runs `run_task`
  (control, mirrors the existing non-price control test).
- monitoring tick: with the extension connected (simulated by a
  fake socket in `hub.extension_sockets`), `execute_monitor` still
  uses the isolated HTTP/headless path and never calls `run_task`
  (monkeypatched to raise if called) — the active-tab test at
  fixture level.
- browser-disconnected: a monitoring tick / observation job with no
  Chromium (`find_chromium` → None, extension disconnected) returns
  `browser_disconnected` / honest failure, no fabricated price.
- research completion: `_run_http_research_path` shape is covered
  via `_finalize_research_summary` — bare research returns results
  with no artifact and no "Deliverable failed" line; explicit-format
  research still renders (existing `test_stream_e_regressions`
  A3/A4 cover the render path).

Verification labels: FIXTURE for all new tests (local 127.0.0.1
server + headless Chromium from the Playwright cache). LIVE
verification that still needs laptop Chrome: a real Flipkart tick
while the user is browsing another tab (tab must not switch), two
concurrent chats, and the extension-connected monitoring tick.
