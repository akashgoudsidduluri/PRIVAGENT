# Shared implementation plan — generalized monitoring (25-finding work)

Date: 2026-12-03. Repo: `~/workspace/PrivAgent`, local main 6 commits ahead
of origin `90dcfa8` plus uncommitted Phase 1 fixes. Nothing pushed.
Purpose: the one plan Streams A, B, C and D merge into without
conflicts. Each stream owns named modules; shared files have named
owners per region and a merge order. Anything not in this plan belongs
to the forthcoming 25-finding master prompt — it is listed in §6, not
done here.

## 1. Module ownership

| Module | Owner | Contents | Status |
|---|---|---|---|
| `backend/app/monitoring_spec.py` | A (§1, §5, §6) | Structured `MonitorSpec`, lifecycle states (`pending_baseline` / `verified` / `blocked`), failure taxonomy | Done (new file) |
| `backend/tests/test_generalized_monitoring.py` | A | Spec / lifecycle / failure tests | Done |
| `backend/app/adaptive_retrieval.py` | B (§2) | 6-leg retrieval ladder, `select_methods()`, `retrieve_observation()` | Done (new file) |
| `backend/app/generalized_extraction.py` | B (§3) | JSON-LD/microdata → semantic DOM → a11y → OCR → tables → adapter-last extraction; `parse_watch_request` | Done (new file) + 1 Stream D pattern (T1 stock phrasing, §4) |
| `backend/tests/test_adaptive_retrieval.py` (18) | B | Ladder / selection / blocked tests | Done |
| `backend/tests/test_generalized_extraction.py` (24) | B | Extraction / paraphrase tests | Done |
| `docs/adaptive-retrieval-design.md` | B | Design record, headless-vs-extension, privacy audit, resources | Done |
| `backend/app/task_types.py` | C (§4, §7) | `TaskType` taxonomy, `TASK_TYPE_BY_OBJECTIVE_INTENT`, routing table, background-execution policy | Done (new file) |
| `backend/tests/test_stream_c_task_routing.py` | C | Routing / artifact-gate / background-execution tests | Done |
| `docs/stream-c-task-routing-design.md` | C | Design record + per-decision evidence table | Done |
| `backend/app/verification_labels.py` | D (§9) | 7-category verification labelling (`label_result`, `summarize`, `unverified`) | Done (new file) |
| `backend/tests/test_verification_labels.py` | D | Labelling-rule tests | Done (new file) |
| `backend/tests/test_stream_d_unseen_tasks.py` | D | 5 unseen-task grading tests (28 tests, 1 strict xfail) | Done (new file) |
| `backend/scripts/stream_d_live_probe.py` | D | Live Antseed probe for the 5 unseen tasks (surrogate credential flow) | Done (new file) |
| `docs/stream-d-live-probe-2026-12-03.json` | D | Raw live-probe evidence (5/5 calls, gemma-4-31b-it) | Done (new file) |
| `docs/stream-d-report.md` | D | §8/§9/§10 report: unseen-task grades, labelling across A/B/C, root-cause per decision | Done (new file) |
| `docs/shared-implementation-plan.md` | D | This file | Done (new file) |

Preserved baseline (not re-implemented by any stream): `backend/app/browser_read.py`
(headless render, 14 tests), `backend/app/monitor_check.py::read_price_once` /
`fetch_observation_with_browser_fallback`, `backend/app/scheduler.py::_run_price_job_direct`.
Baseline at Stream D start: backend 2305 passed / 12 skipped / 1 xfailed / 21 xpassed
(full suite, 2026-12-03, before Stream D changes).

## 2. Shared files — who touched what, and the rules

No stream edits another stream's owned module. Shared files are edited
only in the named region, and only for the named reason:

| Shared file | Region / change | By | Rule for later editors |
|---|---|---|---|
| `backend/app/objective.py` | `_MONITOR_VERB_RE` += `ping` | D (§8, T1) | Monitor verbs are routing: adding one changes what becomes a watch. Any new verb needs a negative control in `test_stream_d_unseen_tasks.py` (bare statement stays conversational). |
| `backend/app/objective.py` | `_extract_product` Shape 2c (notification opener + when/if, condition-guarded) | D (§8, T1) | The shape fires only when `_parse_condition` is not None — the same guard as Shape 3. Do not drop the guard: without it "tell me when the meeting starts" would extract "meeting starts" as a product. |
| `backend/app/objective.py` | `_monitor_intent` + `_build_deterministic` §6: absolute_price + notify → `monitor_product` | D (§8, T1) | **The gate and the cascade are duplicated logic and MUST stay in sync.** `_deterministic_families` calls `_monitor_intent`; `_build_deterministic` inlines §6. A rule added to one and not the other trips `DETERMINISTIC_MISMATCH` (the tripwire caught exactly this during Stream D). Any future monitor rule goes in both places, in the same commit, with a test that asserts `build_objective` end-to-end, not just `_monitor_intent`. |
| `backend/app/agentLoop.py` | `_real_planner`: inject `extension_connected` into a copied `working_memory` | D (§8, Phase 2 H1) | Copy, never mutate the caller's dict. Value is `bool(hub.extension_sockets)` read at the start of the turn. |
| `backend/app/agentLoop.py` | Conversational sink: append the live-capability line to `sys_prompt` | D (§8, Phase 2 H1) | The static prompt is this path's intended system prompt anyway (`chat_call` defaults to it); the only change is the appended live line. |
| `backend/app/planner.py` | `build_prompt`: pop `extension_connected`, append `<live-capability>` block | D (§8, Phase 2 H1) | The block is appended outside the working-memory `if` so a `False` value (the case that matters) is never skipped by `any(values)`. Never put the boolean back into the untrusted JSON dump. |
| `backend/app/capabilities.py` | `live_capability_line()` / `live_capability_block()` | D (§8, Phase 2 H1) | One wording, used by both prompt paths. The value is a live boolean, never a setting, never cached. |
| `backend/app/generalized_extraction.py` | One `_WATCH_PATTERNS` entry (stock + threshold phrasing) | D (§8, T1) | B owns this file; the pattern follows its existing shape (product group `p`, threshold group `t`, maps to `price_below`). Stock-only watches belong in `monitoring_spec` (kind=stock), not here — this pattern covers only stock+threshold. |
| `backend/app/research/pipeline.py`, `backend/app/loop_research.py` | Artifact default removed (`[]` when nothing explicit) | C (§4) | `detect_all_requested_formats` keeps its `default` parameter for direct callers that genuinely want one. Do not re-add a default in `parse_research_objective`. |
| `backend/app/scheduler.py`, `backend/app/monitoring_scheduler.py` | Stored `task_type` on jobs; `_run_observation_job_direct`; ticks never use the extension tab | C (§4, §7) | Ticks run HTTP → headless Chromium → honest failure. Never re-add the `run_task` tick path; it navigates the user's live tab. |
| `backend/app/monitor_check.py`, `backend/app/hub.py` | C's helpers (`active_user_task_ids`, `has_active_user_task`); observation wrapper | C (§7) | The global `_action_lock` (Phase 2 H7) is untouched except for the read-only helpers. |

## 3. Integration order (merge sequence — do not reorder)

1. **A — spec / lifecycle / failure taxonomy.** Lands first: it adds
   `monitoring_spec.py` and one idempotent column; nothing else depends
   on its internals, and every later stream reads its states.
2. **B — retrieval / extraction.** Lands second: new modules only, no
   existing file modified (except the one D pattern later). Its entry
   points are new, so nothing calls them yet.
3. **C — routing / execution contracts.** Lands third: new `task_types.py`
   plus the routing edits. Depends on A (lifecycle states) and B (the
   observation entry points exist to route to).
4. **D — verification + the two small production fixes.** Lands fourth:
   `verification_labels.py`, the unseen-task tests, the live probe, the
   H1 prompt injection, and the T1 router fix. The T1 fix touches
   `objective.py`, which C's routing reads — that is why it lands after
   C, with C's suites re-run as the regression gate.
5. **Master prompt (25 findings) — integration + criticals.** Wires what
   the streams deliberately left unwired (see §6). It must not re-do
   steps 1–4; it consumes them.

## 4. Test order and gates

Run in this order; each gate must pass before the next starts:

1. `test_browser_price.py` (14) — the preserved baseline. Any failure
   here stops everything: the browser fix is the foundation.
2. `test_adaptive_retrieval.py` (18) + `test_generalized_extraction.py` (24)
   + `test_generalized_monitoring.py` + `test_stream_c_task_routing.py` —
   the four streams' own suites. Stream D start: 123 passed for this set.
3. `test_verification_labels.py` + `test_stream_d_unseen_tasks.py` (28 passed,
   1 strict xfail for Phase 2 M2) — Stream D's suites.
4. Affected-area batch (objective / routing / planner / capabilities /
   conversational / agentLoop / currency / completion): 387 passed,
   1 xpass (pre-existing, see §5).
5. Full backend suite: 2305 passed / 12 skipped / 1 xfailed / 21 xpassed
   before Stream D; after Stream D: **see `docs/stream-d-report.md`** for
   the final count (run after the D changes; the 21 xpasses are the
   Phase 2 L4 `strict=False` markers, not D's).
6. Frontend (86) + extension (222) suites — run by the owner of any
   `src/` or `extension/` change. No stream in this batch touched them.

Rules: never weaken an existing assertion to make a gate pass. A known
gap is pinned as `xfail(strict=True)` with the finding ID in the reason
(D does this for M2); `strict=False` xfails are the L4 problem and no
new ones are added.

## 5. Known residuals carried forward (not hidden)

- **1 xpass in the affected batch** (`test_objective_routing.py::test_e_analog_handler_still_leaks_pronoun_into_query`,
  Stream 3, `strict=False`): the routing half was already fixed; the
  handler half is still open. **Confirmed pre-existing by Stream D:**
  with all uncommitted changes stashed (committed tree `b36355f`) the
  test still xpasses — no Stream D change caused it. The handler half
  was fixed by other committed work; the `strict=False` marker should
  be flipped to `strict=True` (or the test updated) by the master prompt.
- **21 xpassed in the full suite** (before Stream D): pre-existing
  `strict=False` markers (Phase 2 L4). They stay green whether the
  underlying failure is fixed or not; the gate overstates health by
  that count. The master prompt flips owned xfails to `strict=True`
  as it fixes them.
- **"iPhone 17 10% off, tell me when it drops" still routes
  conversational.** The §6 comment claims this example routes, but
  `_extract_product` returns `""` (`_clean_phrase` rejects any phrase
  containing a `%` number). Pre-existing; D's Shape 2c does not cover
  it (no notification opener at the start). Fix belongs to the
  objective-verb work in the master prompt, not to a Stream D patch.
- **Stream B residuals** (from `docs/adaptive-retrieval-design.md`):
  browser leg does not re-validate redirect hops (`browser_read.py:238`);
  no browser-process reuse; no cancellation token; no per-mission
  quarantine; OCR leg unproven live (no tesseract in VM); no RSS
  measurement; planner does not call `select_methods()`; `read_price_once` /
  scheduler not rewired to `retrieve_observation`.

## 6. What the master prompt owns (do not start here)

- **Criticals (mandatory blockers):** C1 dummy DB, C2 silent mock
  fallback, C3 WebSocket auth, H6 "offer" auto-trash, H3 OAuth `:8000`,
  H4 lying Connected badge. Touchpoints are listed in
  `docs/stream-d-report.md` §8. None is fixed in this batch.
- **Integration wiring:** planner → `select_methods()`; `read_price_once`
  / scheduler → `retrieve_observation`; `monitoring_spec` ↔ scheduler
  lifecycle states end-to-end (A's states are stored; the scheduler
  must honour `pending_baseline` / `blocked` on every tick).
- **M2 fact-question research routing** (T2 in the unseen tests): route
  wh-questions about the world through the HTTP research pipeline with
  a source-citation contract in the conversational sink.
- **H7 / M10 concurrency:** per-action budget + "tab busy, queued"
  signal; per-mission timeout/quarantine for slow monitoring missions.
- **H5 SSRF:** canonicalise hosts, validate every redirect hop
  (including the browser leg), fail closed on DNS failure, flip xfails
  to `strict=True`.
- **M1 / M7:** stale-price promise only from the branch that re-checks;
  price freshness requires `last_verified_at`, never write time.
- **M3 / M4 / M5 / M8 / M9 / M11 / L1–L3:** as specified in the Phase 2
  report; each is a small, named fix, none of which is started here.
- **Live proof still needing laptop Chrome** (exact steps in
  `docs/stream-d-report.md` §9): real extension-driven navigation
  (T4 end-to-end), two concurrent chats, scheduled-job notification
  into the originating chat, OCR leg with tesseract, Gmail reconnect
  on the demo port (blocked on H3/H4 until fixed).

## 7. Merge-conflict protocol

- If two streams touched the same shared file, the later stream re-runs
  the earlier stream's suite before merging (D did this for C's routing
  suites after the `objective.py` change).
- A `DETERMINISTIC_MISMATCH` warning in test output is a merge blocker,
  not noise: it means the gate and the cascade disagree.
- No push until the master prompt's integration tests + real-world
  verification + final review are complete and the user approves again.
