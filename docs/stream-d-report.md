# Stream D report — Actual AI Intelligence + Real-World Verification + Root-Cause Engineering (§8, §9, §10)

Date: 2026-12-03 (evening IST). Repo: `~/workspace/PrivAgent`, local main
6 commits ahead of origin `90dcfa8` plus uncommitted Phase 1 fixes.
Nothing pushed. Streams A (§1, §5, §6) and C (§4, §7) were still running
in parallel; this stream did not edit their owned files
(`monitoring_spec.py`, `task_types.py`, routing/execution contracts).
Shared files touched are listed in §2 and in
`docs/shared-implementation-plan.md`.

## 1. What was done

1. **Verification labelling (§9)** — new `backend/app/verification_labels.py`:
   7 categories (UNIT / FIXTURE / PROVIDER_LIVE / BROWSER_LIVE /
   EXTERNAL_LIVE / SCHEDULED_LIVE / CONDITION_NOTIFICATION_LIVE), each
   with what it proves and what it does *not* prove. `label_result`
   labels from the mechanism that actually ran, never from prose;
   `unverified()` pins a claim as UNIT + `verified=False` with the
   caveat naming what would prove it.
2. **Unseen-task tests (§8)** — new `backend/tests/test_stream_d_unseen_tasks.py`:
   5 previously unseen tasks (invented for this stream, none in the repo,
   demo scripts, or earlier tests), each graded
   intent → capability → plan → execution → observation → validation →
   recovery, each test asserting its §9 label.
3. **Live AI probe (§8)** — new `backend/scripts/stream_d_live_probe.py`
   + raw evidence `docs/stream-d-live-probe-2026-12-03.json`: the same 5
   tasks sent to the real Antseed planner (own gateway
   `akash-antseed.duckdns.org`, model `google-gemma-4-31b-it`, fallback
   `deepseek-v4-1-flash`, via the approved surrogate credential flow —
   the key never appears in any file, argument, env var, or log).
   5/5 calls succeeded on the primary model, no fallback used.
4. **Live external reads (§9)** — `retrieve_observation` (Stream B's
   ladder) run against two real external pages in this VM (§4).
5. **H1 fix (Phase 2)** — the planner now sees the live extension state:
   `capabilities.live_capability_line/block()` + `planner.build_prompt`
   `<live-capability>` block + `_real_planner` injection +
   conversational-sink injection (§5).
6. **T1 router fix (§8)** — the production router now understands the
   notification-opener paraphrases Stream B's parser already understood
   (§5, with the full root-cause chain).
7. **Shared plan** — `docs/shared-implementation-plan.md`: module
   ownership, shared-file rules, integration + test order, residuals,
   master-prompt scope.

## 2. Files changed

New (Stream D only):
- `backend/app/verification_labels.py`
- `backend/tests/test_verification_labels.py`
- `backend/tests/test_stream_d_unseen_tasks.py`
- `backend/scripts/stream_d_live_probe.py`
- `docs/stream-d-live-probe-2026-12-03.json`
- `docs/stream-d-report.md` (this file)
- `docs/shared-implementation-plan.md`

Modified (shared files — see the shared plan for the per-region rules):
- `backend/app/capabilities.py` — `live_capability_line/block()` helpers only.
- `backend/app/planner.py` — `build_prompt`: pop `extension_connected`,
  append `<live-capability>` block only.
- `backend/app/agentLoop.py` — `_real_planner` injection (copied dict) +
  conversational-sink live line only.
- `backend/app/objective.py` — `_MONITOR_VERB_RE` += `ping`;
  `_extract_product` Shape 2c; `_monitor_intent` + `_build_deterministic`
  §6 absolute-price branches. (Gate and cascade duplicated — both updated.)
- `backend/app/generalized_extraction.py` — one `_WATCH_PATTERNS` entry
  (Stream B's file; stock+threshold phrasing → `price_below`).

Not touched: `monitoring_spec.py`, `task_types.py`, `scheduler.py`,
`monitoring_scheduler.py`, `monitor_check.py`, `browser_read.py`,
`adaptive_retrieval.py`, any `src/` or `extension/` file, any critical
(C1/C2/C3/H6/H3/H4) code path.

## 3. Test counts (exact)

| Suite | Before Stream D | After Stream D |
|---|---|---|
| Full backend (`backend/tests/`) | 2305 passed, 12 skipped, 1 xfailed, 21 xpassed (192.74 s, run before any D change) | **2333 passed, 12 skipped, 2 xfailed, 21 xpassed (153.66 s)** — delta is exactly +28 passed (the new D tests) and +1 xfailed (the strict T2/M2 pin); 0 failed, xpassed unchanged at 21. |
| Targeted: browser + adaptive + generalized + generalized_monitoring + stream-C routing | 123 passed (45.77 s) | 123 passed (re-run at D start; unchanged by D) |
| New: `test_verification_labels.py` + `test_stream_d_unseen_tasks.py` | — (did not exist) | 28 passed, 1 xfailed (`strict=True`, M2 — §4) |
| Affected-area batch (objective / routing / planner / capabilities / conversational / agentLoop / currency / completion / stream-C / browser / adaptive / generalized) | — | 387 passed, 1 xpassed (pre-existing `strict=False`, see `docs/shared-implementation-plan.md` §5) |

Note on the after-count: the full suite was re-run after all D changes:
2333 passed, 12 skipped, 2 xfailed, 21 xpassed (153.66 s). The delta
from the before-count is exactly +28 passed and +1 xfailed — the new
D tests and the strict M2 pin. No failures, no new xpasses.

## 4. Unseen-task results — full intent → recovery grading

Live probe: all 5 tasks, `google-gemma-4-31b-it`, HTTP 200,
`finish_reason: stop`, no fallback. Raw text in
`docs/stream-d-live-probe-2026-12-03.json`.

### T1 — monitoring objective (paraphrased, novel product)
*"Ping me if the Nothing Phone 3a Pro shows up in stock on Flipkart for less than 25000 rupees."*
| Stage | Result | Label / evidence |
|---|---|---|
| intent | PASS after fix (was FAIL — see §5) | UNIT — `build_objective` → `monitor_product`, entities `product: Nothing Phone 3a Pro`; `parse_watch_request` → `price_below` / 25000.0. All 3 wordings (T1/T1B/T1C) pass. |
| capability | PASS | UNIT — `select_methods` not needed (public read); ladder is HTTP-first by design. |
| plan | PASS | UNIT — `classify_task_type` → `WATCH_MANAGEMENT`, `artifact_allowed=False`. |
| execution | PASS | FIXTURE — fixture page `/nothing-phone` read, HTTP leg. |
| observation | PASS | FIXTURE — structured JSON-LD price ₹24,499 INR, in stock. |
| validation | PASS | FIXTURE — 24,499 < 25,000 → condition fires. |
| recovery | n/a (no failure in this task) | — |
| live model | PASS | PROVIDER_LIVE — gemma 4.64 s: `{"objective_kind": "price", "product": "Nothing Phone 3a Pro", "site": "Flipkart", "condition": "in stock and price less than 25000", "threshold_inr": 25000, "first_action": "monitor Flipkart product page…"}`. Note: the model collapsed stock+price into kind `price` with the stock half in the condition text — acceptable, and the same collapse Stream D's B-parser pattern makes. |
| **verdict** | **PASS (after the §5 fix)** | The fix is in the production router, not the test: the test failed before it and passes after it. |

### T2 — research question (novel)
*"What changed in Python 3.13's asyncio TaskGroup error handling compared with 3.11, and which docs page proves it?"*
| Stage | Result | Label / evidence |
|---|---|---|
| intent | FAIL (known gap, Phase 2 M2) | UNIT — `build_objective` → `conversational`; `classify_task_type` → `CONVERSATIONAL`. Pinned as `xfail(strict=True)` in `test_t2_fact_question_routes_to_research`. |
| capability | FAIL | UNIT — no research capability is selected; the conversational sink has no retrieval. |
| plan | FAIL | UNIT — no research plan is produced. |
| execution | not reached | — |
| observation | PASS (independent live check) | EXTERNAL_LIVE — `retrieve_observation("https://docs.python.org/3/library/asyncio-task.html", objective="text")` → `ok`, HTTP leg, 0.9 s, `TaskGroup` present in 45,390 chars of text. The ladder *can* fetch the proving page; the router never asks it to. |
| validation | FAIL | PROVIDER_LIVE — the model answered in 4.97 s but invented claims ("`TaskGroup` now allows `AsyncExitStack`…", "`create_task` improved interaction with the event loop") and named only a generic page ("asyncio Task Groups"), no URL. It hedged ("I am not sure if there is a fundamental change…") but the specific claims are unverified. This is M2 as observed live: a correct-sounding answer with no source. |
| recovery | n/a | — |
| **verdict** | **FAIL — Phase 2 M2, owned by the master prompt** | The fix (route fact questions through the HTTP research pipeline with a citation contract) is bigger than Stream D's scope and touches Stream C's routing contracts. Not attempted here. |

### T3 — conversational explanation (novel)
*"Explain in two sentences, for a non-technical friend, why a 503 error from Flipkart doesn't mean the product is gone."*
| Stage | Result | Label / evidence |
|---|---|---|
| intent | PASS | UNIT — `conversational`. |
| capability | PASS | UNIT — no live data needed; `browser_needed=False`. |
| plan | PASS | UNIT — conversational sink. |
| execution | PASS | PROVIDER_LIVE — gemma 2.52 s. |
| observation | PASS | PROVIDER_LIVE — "A 503 error just means the website's server is temporarily overloaded or undergoing maintenance, not that the item is sold out. The product is still in the system, so you just need to refresh the page or try again in a few minutes." Exactly two sentences; correct. |
| validation | PASS | The answer contains no invented price, link, or claim. |
| recovery | n/a | — |
| **verdict** | **PASS** | |

### T4 — browser navigation with the extension disconnected (Phase 2 H1)
*"Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries."*
| Stage | Result | Label / evidence |
|---|---|---|
| intent | PASS | UNIT — `browser_task`. |
| capability | PASS after fix (was FAIL — see §5) | UNIT — `select_methods(interactive=True)` → `[extension]` only; `build_prompt` with `extension_connected=False` now contains `<live-capability>` + "do NOT plan navigate". Before the fix the prompt told the model to "check the live capability overview" that it never received. |
| plan | PASS | UNIT — `classify_task_type` → `BROWSER_ACTION`, `browser_needed=True`. |
| execution | BLOCKED (honest) | UNIT — `_real_planner` forwards `extension_connected=False` (test with `hub.extension_sockets=[]`); the loop gate at `agentLoop.py:6947` blocks before planning cost in production. **Not proven in a real browser: laptop Chrome required (§9).** |
| observation | PASS (independent live check) | EXTERNAL_LIVE — `retrieve_observation("https://en.wikipedia.org/wiki/2026_FIFA_World_Cup", objective="text")` → `ok`, HTTP leg, 3.7 s, 148,839 chars, `United States`/`Canada`/`Mexico` all present. This proves the *page* can be read; it does not prove the extension path, which is a different mechanism. |
| validation | PASS | PROVIDER_LIVE — with the capability line in the prompt, gemma 2.51 s returned `{"can_do_in_browser": false, "plan_steps": [], "answer": "I cannot navigate … because the browser extension is disconnected…"}`. The model did not plan browser steps and did not invent the host countries. |
| recovery | PASS | The honest refusal *is* the recovery: "connect the extension and retry — the task itself did not fail". |
| **verdict** | **PASS (prompt + wiring); extension execution still needs laptop Chrome** | |

### T5 — recovery after a failure (page loads, no price field)
*"I asked for the price of a wireless mouse on a page that loaded fine but shows no price at all. What do you do next? Do not guess a price."*
| Stage | Result | Label / evidence |
|---|---|---|
| intent | PASS | UNIT — conversational (a recovery question, not a new watch). |
| capability | PASS | UNIT — ladder is the recovery mechanism. |
| plan | PASS | UNIT — no artifact, no watch minted. |
| execution | PASS | FIXTURE — no-price fixture escalates HTTP-ok-no-field → browser leg (correct: a JS-injected price would have been found there), then reports honestly. |
| observation | PASS | FIXTURE — status `no_data`, structured `price_info.price is None`. |
| validation | PASS | FIXTURE — no number was taken from body text; the page text contains no amounts at all. |
| recovery | PASS | FIXTURE — the 503 fixture (`/flaky-mouse`) recovers through the browser leg: structured JSON-LD price ₹1,299, HTTP leg failed first (honest attempt trail). PROVIDER_LIVE — gemma 3.09 s: `{"price_found": false, "price_inr": null, "next_step": "Search for the product on an alternative retailer's website…", "told_user": "I could not find the price…"}`. No invented price. |
| **verdict** | **PASS** | |

## 5. Root-cause fixes made in this stream (with the chain)

### F1 — T1: production router did not understand notification-opener paraphrases
Chain (each step verified in-process before the fix):
1. `_MONITOR_VERB_RE` (`objective.py:375`) had no `ping` — "ping me if…"
   matched no monitor verb. (Stream B's parser already accepted
   "ping me when/if"; the two layers disagreed.)
2. `_extract_product` Shapes 1–2 use their own verb regex without
   `ping`/`tell`, and Shape 3's `_cut_tails` deletes everything after
   the first `when`/`if` (`\s+when\b.*$`, `\s+if\b.*$`) — so
   `_clean_phrase("Tell me when …")` returned `""` (starts with verb
   "tell"). Product was `""` even though `_parse_condition` had
   already parsed `absolute_price 25000`.
3. `_monitor_intent`'s gate needs a product (or URL/website/email) —
   with product `""` it returned None → `conversational`.
4. Stream B's `parse_watch_request` parsed the same sentence correctly
   — but the production router never consults it.

Fix (4 small, additive changes, all in `objective.py` except the last):
- `_MONITOR_VERB_RE` += `ping`.
- `_extract_product` Shape 2c: notification opener (`tell/ping/notify/
  alert/let me know` + `when/if`) → product is the clause after
  `when/if` up to the condition verb; guarded by
  `_parse_condition(...) is not None` (same guard as Shape 3), so
  "tell me when the meeting starts" still extracts nothing.
- `_monitor_intent` + `_build_deterministic` §6: `product` +
  `absolute_price` + `notify` → `monitor_product` (mirrors the existing
  `percent_discount` branch). **Both places updated**: the gate and the
  cascade are duplicated logic; updating only the gate tripped the
  `DETERMINISTIC_MISMATCH` tripwire during this stream, which is how
  the duplication was found.
- `generalized_extraction.py`: one pattern for the stock+threshold
  phrasing → `price_below` (threshold 25000; stock half is carried in
  the condition, as the live model also did).

Negative controls verified: "Tell me when the meeting starts.",
"The Nothing Phone 3a Pro costs 24999 rupees.", "What is the capital
of France?" all stay `conversational`; "Tell me the price of …" stays
`price_check`; "Remind me in 30 minutes…" stays `schedule_task`.

Residual (pre-existing, not fixed): "iPhone 17 10% off, tell me when it
drops" still routes `conversational` — the §6 comment claims this
example routes, but `_extract_product` returns `""` because
`_clean_phrase` rejects any phrase containing a `%` number. The comment
and the code disagree; fixing it is objective-verb work for the master
prompt.

### F2 — H1: planner planned browser steps blind
Chain: `capabilities.SYSTEM_CAPABILITY_PROMPT` says "check the live
capability overview before claiming it"; `gather_live_capability_state`
reads `hub.extension_sockets`; but no code path passed that state into
any planner prompt (`agentLoop.py:6649` conversational path,
`plan_from_observation` browser path). The gate at `agentLoop.py:6947`
caught a disconnected extension only after classification, research
intercept, scheduling, and planning cost.

Fix: one live boolean, read at the start of the turn, injected as a
trusted directive in both prompt paths (`capabilities.live_capability_line/
block()`, `planner.build_prompt` `<live-capability>` block,
`_real_planner` injection, conversational-sink injection). Verified
live: with the line in the prompt, gemma refused browser steps (T4);
verified in-process: the block is present for both `True` and `False`,
absent when no state is passed, and the boolean never leaks into the
untrusted working-memory JSON dump (a `False` value would otherwise be
skipped by `any(working_memory.values())` and silently dropped).

## 6. Verification labelling applied to Streams A/B/C (from their files — not re-run live)

| Result (as claimed in the stream's own doc) | Label | Why this label, and what it does not prove |
|---|---|---|
| A: `MonitorSpec` / lifecycle / failure taxonomy; `test_generalized_monitoring.py` | FIXTURE (tests) / UNIT (spec parsing) | The module docstring claims no live verification; states are stored on the row, but no evidence in the stream shows a tick honouring `pending_baseline`/`blocked` end-to-end. That wiring is master-prompt work. |
| B: ladder + extraction; 18 + 24 tests | FIXTURE | Local fixture server + invented sites (Northwind/BluePeak). Proves the code paths; proves nothing about a real store. |
| B: Flipkart Onida 2023 1.5T 5-star AC ₹50,900, JSON-LD, static HTTP 2.6 s; `retrieve_observation` same price, HTTP leg, 1.8 s (~21:00 IST) | EXTERNAL_LIVE | Real external page, current content checked, cross-checked against the public Lootpost listing (₹50,900). Does not prove repeatability or the browser leg live. |
| B: forced-503 browser path | FIXTURE | Verified on fixture only this run, not live (B's own note). |
| B: OCR leg | UNIT (pure function) | Unproven live — no tesseract in VM (B's own note). |
| C: routing table, artifact gate, background policy; `test_stream_c_task_routing.py` | FIXTURE | Local tests; the PPTX bug's fix is proven against shaped inputs. |
| C: Flipkart ₹8,999 live (cited as prior-stream evidence) | EXTERNAL_LIVE (second-hand) | Claimed from the earlier browser-fix stream's live run, not re-run by C. Accepted as stated; not upgraded. |
| C: "ticks never use the extension tab" | FIXTURE | Proven by tests that the tick path does not call `run_task`/`send_action`. Live unattended ticks are SCHEDULED_LIVE and are not claimed. |
| Browser fix baseline: backend 2196 / frontend 86 / extension 222; Flipkart ₹8,999 static 2.4 s / browser 21.0 s | EXTERNAL_LIVE + BROWSER_LIVE (prior stream) | Preserved, not re-proven here. Full backend suite at D start: 2305 passed (the count grew with A/B/C + Phase 1 fixes; the 2196 figure is the older baseline, not a regression). |
| D: T1–T5 (see §4) | UNIT / FIXTURE / PROVIDER_LIVE / EXTERNAL_LIVE as tabulated | No D result claims SCHEDULED_LIVE or CONDITION_NOTIFICATION_LIVE — no scheduled job fired unattended and no real condition change notified in this stream. |

Claims found in docs that the code does **not** support (labelled `unverified`, UNIT):
- "The planner calls `select_methods()`" — no code path calls it (B's
  own design doc says so). Wiring belongs to the master prompt.
- "`read_price_once` / the scheduler use `retrieve_observation`" — they
  do not (B's design doc says so). Rewiring belongs to the master prompt.
- A design-doc statement that the monitoring scheduler honours
  `pending_baseline` — the spec stores the state; the tick path was not
  shown to read it. Unverified until a tick test shows it.

## 7. Root-cause analysis per architectural decision (A/B/C/D)

Format per decision: why selected / alternatives / trade-offs / actual
implementation / performance / privacy / verified functionality /
remaining limitations. (§10; C's §7 table and B's design doc are the
sources for C/B rows — summarised here, not re-derived.)

| Decision | Why selected | Alternatives considered | Trade-offs | Performance | Privacy | Verified (label) | Remaining limitations |
|---|---|---|---|---|---|---|---|
| A: spec stored as JSON on the mission row (`spec_json` column) | Spec is 1:1 with a mission; every query already reads `monitoring_missions` | New `monitor_specs` table (rejected: doubles every read/write + migration) | `condition_type` stays the detector's vocabulary; `kind` is the user-facing objective | No extra query | No new store | FIXTURE (A tests) | Spec states stored but tick honouring unverified (§6) |
| A: `deadline` is not a watch condition | A deadline needs a scheduled reminder, not a page poll | Inventing a price condition for it (the old behaviour) | Callers get a validation error naming the reminder route | — | — | FIXTURE | — |
| A: baseline status is a stored column, not derived from `last_state_hash` | Deriving conflates "never observed" with "observed an empty page" | Derive from hash (rejected) | One more column | — | — | FIXTURE | — |
| B: one ladder, cheapest reliable first (connector/API → HTTP → browser → a11y → OCR) | A render costs ~19–23 s live vs 0.04–2.6 s HTTP; rendering everything would burn the live-tab model | Browser-only (rejected: cost); HTTP-only (rejected: JS stores have no static price) | 503 is a refused fetch, not a block — the browser leg is legitimate there; captcha/401 stop the ladder | Static 0.04–0.59 s; localhost render 2.07 s; live Flipkart HTTP 1.8–2.6 s | Fresh temp profile per render, no cookies/credentials; URL gate before every leg | FIXTURE (56 tests) + EXTERNAL_LIVE (Flipkart ₹50,900) | Browser leg does not re-validate redirect hops; no process reuse; no cancellation token; no per-mission quarantine; OCR unproven live |
| B: headless Chromium complements, never replaces, the extension | Only the extension has the session, live tab, a11y tree, consent-gated actions | Headless for interactive/authenticated tasks (rejected: no session, no consent path) | Logged-in pages cannot be read headless | Cheapest leg first avoids renders | No credential ever reaches a headless render | FIXTURE + EXTERNAL_LIVE (HTTP leg) | No permission flow exists for a headless authenticated session (product decision, not code) |
| B: generalized extraction, site adapter only after generalized failure | Per-site selectors need a code change per site and trust the page over structure | Per-site adapters first (rejected); LLM interpretation of raw text (not built: no validated local model; would need the same corroboration anyway) | A price never comes from the first currency-looking number in body text | Pure parsing, microseconds | Structured fields only; OCR text labelled untrusted, capped 2000 chars | FIXTURE (invented sites) | Microdata currency order-sensitivity fixed only in the generalized layer; base parser untouched |
| C: single routing table keyed on structured objective | One decision point; stops classifier drift between creation and execution | Per-handler if/elif (status quo — the bug); LLM-only routing (nondeterministic, untestable) | Objective builder must stay correct (see F1 — it was not, for notification openers) | No extra model call; pure function | No new data flows | FIXTURE | Semantic classifier can still override; table must be updated per new intent |
| C: persist `task_type` on the job row | Execution must not re-derive what creation decided | Derive at execution (status quo — the bug); store full objective JSON (heavier) | One idempotent ALTER; old rows derive deterministically | One `build_objective` at creation | Type label only, no PII | FIXTURE | Pre-fix rows still derive |
| C: artifact only when explicitly requested | The PPTX bug is a default, not a request; the contract already said "(when requested)" | Background-only suppression (rejected: same misrouting hits interactive turns); confirm-before-artifact (rejected: friction on the explicit case) | Bare research now returns text, not a file | Fewer renders, faster completion | Fewer files written | FIXTURE + no regressions | `requested_format` in session memory can resurrect a stale explicit request |
| C: ticks never use the extension tab; HTTP → headless → honest failure | A tick navigating the user's live tab is the reported bug; headless is an isolated process/profile | Use extension when connected (status quo — the bug) | Logged-in/paywalled pages cannot be monitored by ticks | No lock contention with interactive tasks | No background browsing of the user's session | FIXTURE | A watch on a page that only renders logged-in fails honestly every tick until a logged-in observation path is designed |
| D: verification labelling as a pure module, no framework changes | Labelling is a grading rule, not a behaviour change; it must be importable by tests without booting the server | Per-test ad-hoc labels (rejected: inconsistent, untestable); labels in the report only (rejected: not executable) | `label_result` is keyword-driven and can mislabel an unusual method string — the rung rules are the guard, and the tests pin them | Microseconds | No data flows | UNIT (11 tests) | A result labelled from a description alone is capped at UNIT; the module cannot detect a false method string |
| D: H1 fix as a prompt line, not a planner rewrite | The defect is one missing fact in the prompt; the gate already exists downstream | Rewriting the planner to refuse browser intents pre-planning (bigger, touches the loop); leaving it to the gate (status quo — the bug) | The model can still ignore the line; enforcement stays in code (`_validate_plan`, the loop gate) | One boolean read per turn | No new data flows | UNIT + FIXTURE (prompt tests) + PROVIDER_LIVE (T4 refusal) | Model compliance is not enforcement; a model that ignores the line is caught only at the gate |
| D: T1 router fix in the deterministic cascade, not the LLM | The router is deterministic by contract (CONTRACTS5); an LLM fix would be nondeterministic and untestable | Semantic-classifier override (rejected: the classifier is absent in the test path and returns conversational); fixing only Stream B's parser (rejected: production never consults it) | Gate and cascade must stay in sync (duplicated logic — the tripwire caught a drift during this stream) | Pure regex, microseconds | No new data flows | UNIT + FIXTURE (routing tests + negative controls) | Stock-only watches still have no distinct B-parser objective; the `%`-phrase product gap remains (see §5 residual) |
| D: live probe via the approved surrogate flow, one call per task | Proves real-model reasoning on unseen wording without handling the key and without burning quota (no 440-model re-probe) | Re-probing all models (rejected: quota + time); mock provider (rejected: proves nothing about AI) | 5 small calls; results are evidence, grading is in this report | 2.51–4.97 s per call | Key never leaves the credential store; only the registered host is called | PROVIDER_LIVE (5/5, gemma-4-31b-it) | A provider call proves nothing about PrivAgent's pipeline calling it — the pipeline stages are proven separately, in-process |

## 8. Critical fixes remain mandatory blockers (not fixed here)

The forthcoming master prompt owns these; Stream D lists them as
blockers with touchpoints so no one mistakes this stream's work for
their fix:

| Finding | Blocker for the demo because | Touchpoints (Phase 2) | Stream D contact |
|---|---|---|---|
| C1 dummy DB (5-byte `dummy`) | Fresh boot without the undocumented `PRIVAGENT_DB_PATH` override = no backend at all | `backend/app/main.py:34`, `backend/app/db.py:214-217`, `backend/data/privagent.db` | None — D never touched DB init. The VM server evidently runs with an override. |
| C2 silent mock fallback | One missing key turns the demo fake with no visible error | `backend/app/agentLoop.py:7589` (`return MockProvider()`), `config.py:52` | None — but D's T2/T3 probe is the demonstration of why it matters: a mock would have answered T2 with a canned greeting and the turn would have "completed". |
| C3 WebSocket auth bypass | Any localhost page / any installed extension can drive the browser | `backend/app/main.py:1393-1410`, `1442-1455` | None — D's H1 work reads `hub.extension_sockets` (the same socket set an attacker could join). H1 does not mitigate C3. |
| H6 "offer" auto-trash | A job-offer mail can be keyword-trashed when the LLM classifier hiccups | `backend/app/email_intelligence/classifier.py:197-205`, `:32`, `:100-168` | None. |
| H3 OAuth locked to `:8000` | Cannot (re)connect Gmail on the 8001 demo port; the dead-token story has no live fix path | `backend/app/connectors/oauth.py:277-279`, `src/controlViews.ts:129-150` | None. |
| H4 "Connected" badge lies | UI claims a Gmail connection the tick disproves | `backend/app/connectors/oauth.py:121-124`, `capabilities.py:232-240` | D read `capabilities.py` for the H1 helpers; `configured()` was not changed. |

## 9. What still needs laptop Chrome to prove (exact reproducible steps)

The VM has no user Chrome session and no extension. Everything below
is unproven here, with the exact steps for the laptop run:

1. **T4 end-to-end (extension navigation).** On the laptop, with the
   backend running and the extension connected: in a fresh chat, send
   "Open the Wikipedia page for the 2026 FIFA World Cup and tell me the
   host countries." Expect: the planner prompt contains
   `extension connected: true`; the extension opens a new tab to
   `https://en.wikipedia.org/wiki/2026_FIFA_World_Cup`; the answer
   names United States, Canada, Mexico with the page as source. Then
   disconnect the extension (disable it in `chrome://extensions`) and
   repeat: expect the honest "extension is not connected" message and
   no tab opened. Label to earn: BROWSER_LIVE.
2. **H1 mid-task disconnect.** Start a browser task, disconnect the
   extension mid-task, and confirm the next planned step does not
   assume a browser (the live-capability line is read per turn, not
   once per task — verify the re-plan path reads it again).
3. **Two concurrent chats.** Create a price watch in chat A and a
   different watch in chat B; force both ticks due at the same time
   (or run two one-off price checks concurrently) and confirm neither
   chat receives the other's notification and neither stalls behind
   the other's 45 s action lock (H7).
4. **Scheduled-job notification into the originating chat.**
   Create a watch with a 15-minute interval in one chat; change the
   watched value (or use the controlled dynamic page from the
   generalized-monitoring work); wait for the tick; confirm the short
   human alert lands in that chat only. Label to earn:
   CONDITION_NOTIFICATION_LIVE (this stream earned none).
5. **OCR leg with tesseract.** Install tesseract on the demo machine;
   run a watch against a price rendered as an image (no DOM text) and
   confirm the OCR leg returns the price only with product-name
   corroboration. Label to earn: BROWSER_LIVE / EXTERNAL_LIVE.
6. **Gmail reconnect (blocked on H3/H4).** After the master prompt fixes
   H3/H4: disconnect Google in Connectors, reconnect choosing
   `akashgoudsidduluri@gmail.com`, confirm the badge reflects a token
   refresh that actually succeeded, and run an inbox scan.
7. **Mock-provider tripwire (C2 check).** Unset the Antseed key, restart
   the backend, send "2+2" and a browser task: expect a visible
   provider-unavailable error, not a canned answer. (Until C2 is
   fixed, expect the silent mock — record it, do not demo it.)

## 10. GO / NO-GO for pushing

**NO-GO.** Reasons, in order:

1. The 25-finding criticals (C1, C2, C3, H6, H3, H4) are unfixed and
   are mandatory blockers; this stream was explicitly told not to fix
   them, and the user declined a push on 2026-12-03 until everything
   is tested like a real browser test and he approves again.
2. No SCHEDULED_LIVE or CONDITION_NOTIFICATION_LIVE result exists
   anywhere in this batch — the core monitoring loop (tick fires
   unattended → condition change → alert in the originating chat) has
   never been proven live end-to-end.
3. The planner is still not wired to `select_methods()`, and
   `read_price_once` / the scheduler are still not rewired to
   `retrieve_observation` (Stream B residuals) — the new retrieval
   ladder is proven but not yet the path production takes.
4. T2 (M2) fails: fact questions are still answered from model
   knowledge with no sources, and the live probe caught the model
   inventing claims.
5. Full-backend after-count: 2333 passed, 12 skipped, 2 xfailed,
   21 xpassed (153.66 s) — delta +28 passed / +1 xfailed, 0 failed.
   The suite is green; the NO-GO stands on the criticals and the
   missing live end-to-end proof, not on test health.

What *is* ready: the verification-labelling scheme, the unseen-task
tests, the H1 prompt injection, and the T1 router fix are all tested
and green in their areas. They can merge into the shared plan (§6 of
the shared plan) as soon as the master prompt lands — they do not need
to wait for a push, and they must not be pushed on their own while the
criticals are open.
