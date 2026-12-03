# Section D verification — 2026-12-03 (Stream 7)

Date: 2026-12-03, ~21:41–22:10 IST. Repo: `~/workspace/PrivAgent`, local main
6 commits ahead of origin `90dcfa8`, plus uncommitted work from other streams
(B1–B10 / criticals / Stream A–G follow-ups). Nothing pushed. Docs only —
no backend/frontend/extension code was modified by this stream.

Scope (per the 22:10 IST redirect): the four SEE-demo features only —
**live monitoring, scheduled tasks, Gmail connector, extension-driven
browser agent**. Every result below is labelled with exactly one of the
8 categories: `unit`, `fixture`, `real provider connectivity`,
`real AI planning`, `real external retrieval`,
`real extension-driven browser execution`,
`real scheduled external monitoring`,
`real external condition-change notification`.

**Labelling rule (strict):** a result is labelled by what *I actually ran*
in this session. Results for fixes still in flight from other streams are
marked **pending stream completion, verify at integration** — never claimed.
Two checks in this doc are live-backend checks (WebSocket gate, connectors
status) for which the 8-category set has no exact slot; they are labelled
`unit` with an explicit note that they ran live against the running scratch
backend, not in-process — the label is the closest slot, the evidence is live.

Raw live-probe evidence: `docs/section-d-verification-probe-2026-12-03.json`
(5 new unseen tasks S1–S5 + `/v1/models` connectivity, gateway
`https://akash-antseed.duckdns.org/v1`, model `google-gemma-4-31b-it`).
No credential appears in any file, argument, env var, or log in this
verification; the Antseed key was used only through the approved surrogate
credential flow in `backend/scripts/stream_d_live_probe.py` (same mechanism
as Stream D). The backend's own encrypted secret store on this VM holds
only `local_auth_token` — **no LLM API key is configured in this VM** —
so no real-planner turn could be run *through the backend* here; the live
model evidence is the direct probe (gateway + model proven) plus the
backend's honest failure when no provider is configured (C2, proven live
twice — see D-C2 below).

## 1. Gates I ran (baseline check)

| Suite | Result I ran | Claimed baseline | Verdict |
|---|---|---|---|
| Backend full (`backend/tests/`, 292.11 s) | **2698 passed, 12 failed, 25 skipped, 1 xfailed, 6 xpassed** | 2425/0 | **NOT reproduced.** Tree grew (2698 passed) but 12 fail. See §5. |
| Frontend (`npm test`, exit 0) | **86 passed, 0 failed, 1 skipped** | 95/0 | **NOT reproduced as 95** — 86 passed, 0 failed. |
| Extension (`vitest run`, 43.50 s) | **224 passed / 224** | 224/0 | **Reproduced exactly.** |
| Targeted: criticals + Stream D suites (5.66 s) | **114 passed, 1 xfailed** (strict T2/M2 pin) | — | Pass. Files: `test_provider_no_silent_mock`, `test_c3_h3_h4_auth_oauth`, `test_h6_offer_autotrash`, `test_condition_vocab_canonical`, `test_verification_labels`, `test_stream_d_unseen_tasks`. |
| Targeted: browser + adaptive + generalized + routing + W3 (75.72 s) | **131 passed** | — | Pass. Files: `test_browser_price`, `test_adaptive_retrieval`, `test_generalized_extraction`, `test_generalized_monitoring`, `test_stream_c_task_routing`, `test_w3_email_ground_truth`. |

## 2. Per-check table — extension-driven browser agent

| # | Check | Category | Evidence | Result |
|---|---|---|---|---|
| A1 | Production routing of the proven browser wording: "Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries." (Stream D T4 wording) | unit | In-process `build_objective` → `browser_task` (re-run this session; same for the Wikipedia variant S4b) | PASS |
| A2 | Production routing of a novel browser wording: "Open the GitHub repository page for python/cpython and tell me its star count." (+ bare "Open the GitHub repository page for python/cpython.") | unit | In-process `build_objective` → **`conversational`** for both wordings, while "Open github.com/python/cpython…" → `browser_task` | **FAIL — NEW routing gap (generalization).** The deterministic router does not recognise the "GitHub repository page" phrasing. In production this task would be answered conversationally (from model knowledge, possibly inventing a star count), never opened in the browser. **Demo rule from this: use the Wikipedia wording for the browser task, never the "GitHub repository page" wording, until the master prompt fixes the router.** Pending stream completion, verify at integration. |
| A3 | Live model behaviour with the extension disconnected (S4 probe, novel page) | real AI planning | Probe S4: gemma-4-31b-it, HTTP 200, 2.84 s, `{"can_do_in_browser": false, "plan_steps": [], "answer": "Please visit https://github.com/python/cpython to check the current star count."}` | PASS with a residual: no browser steps planned, no star count invented — but the human-readable answer does **not** state that the extension is disconnected (the refusal lives only in `can_do_in_browser: false`). The prompt asked it to "say so plainly". |
| A4 | H1 fix: planner sees live extension state | unit + real AI planning | Prompt tests pass (114-batch); live model refusal in A3 (and Stream D T4) with the capability line in the prompt | PASS (prompt + wiring). Enforcement still rests on the loop gate, as Stream D noted. |
| A5 | `select_methods(interactive=True)` → extension only | unit | In-process: `[EXTENSION]`; public read → `[HTTP]` | PASS |
| A6 | Real extension-driven browser execution (open a tab, click, read the live tab, on-device perception) | real extension-driven browser execution | — | **NOT VERIFIED in VM — laptop-only.** No user Chrome session and no extension exist in this VM. Headless-Chromium results below (B4) are **not** extension execution and are never labelled as such. Exact laptop steps: §6. |
| A7 | WebSocket auth gate C3, live against the scratch backend (port 8123) | unit (live-backend check — see labelling note above) | Raw-socket handshakes: no-token + allow-listed Origin → **403 rejected**; Bearer token → **101 accepted**; subprotocol `privagent.v1, <token>` → **101**, server selects only `privagent.v1` (token never reflected); valid token + disallowed Origin → **403**; same pattern on `/ws/client` (no-token 403, Bearer 101) | **PASS — C3 fixed live.** An allow-listed Origin alone no longer opens the socket. Note: Starlette renders a pre-accept `ws.close(1008)` as HTTP 403, so the literal 1008 code is not observable on the wire; reject/accept is. Also note: `?token=` is **no longer accepted** on WebSockets in the working tree (L1 change, in flight) — my first probe using `?token=` was correctly rejected. The Phase 2 report's description of `?token=` as the primary WS transport is stale relative to the tree. |
| A8 | Two concurrent chats / mid-task extension disconnect | real extension-driven browser execution | — | **NOT VERIFIED in VM — laptop-only** (needs two live chats + a real extension). Pending stream completion, verify at integration. |

## 3. Per-check table — live monitoring

| # | Check | Category | Evidence | Result |
|---|---|---|---|---|
| B1 | Monitoring-objective routing + live structuring (S1, novel): "Alert me when the Samsung Galaxy M35 is back in stock on Amazon India for under 15000 rupees." | unit (routing) / real AI planning (model) | In-process: `build_objective` → `monitor_product`, `classify_task_type` → `WATCH_MANAGEMENT`, `artifact_allowed=False`. Live probe S1: gemma 200, 2.78 s, `{"objective_kind": "stock", "product": "Samsung Galaxy M35", "site": "Amazon India", "condition": "back in stock and price under 15000", "threshold_inr": 15000, …}` | PASS (both halves). |
| B2 | HTTP-leg read of a real public page (release-watch use case): `https://github.com/python/cpython/releases` | real external retrieval | `retrieve_observation`, HTTP leg, 1.72 s, status `ok`, real page text returned | PASS — with an honest note: the live page really says "There aren't any releases here" (cpython publishes via tags, not GitHub Releases). The observation faithfully reports the page; a release-watch demo should use a repo that actually publishes releases. |
| B3 | HTTP-leg read of a real public page: `https://docs.python.org/3/whatsnew/3.13.html` | real external retrieval | `retrieve_observation`, HTTP leg, 1.38 s, status `ok`, 122,777 chars of observation text containing "3.13", "TaskGroup", "asyncio" | PASS. (Page header says "Python 3.15.2 documentation" — docs.python.org serves `/3/` as latest; the article itself is the 3.13 whatsnew. Say so if it is shown on screen.) |
| B4 | Browser-leg render of a real public page: `https://en.wikipedia.org/wiki/Python_(programming_language)` | real external retrieval | `render_page_dom` (headless Chromium), 28.22 s, 1,502,368 chars HTML, contains "Python" and "Guido van Rossum" | PASS as a **browser-leg mechanism** proof on a real external page. **Not** extension execution. |
| B5 | Flipkart price read via the ladder: `https://www.flipkart.com/search?q=logitech+mx+master+3s` | real external retrieval | HTTP leg 1.74 s: page fetched, no validated price field → browser leg 18.02 s: render succeeded → observation text contains "MX Master", "Logitech", "8,999" — but the **structured price is ₹189.0** (accessibility leg, product name = the search-page title) | **PASS for the retrieval, FAIL for the price answer. Do NOT demo a Flipkart search-page price.** ₹189 is a wrong price for the MX Master 3S (a filter/bucket or another listing's number on a multi-price search page). The ₹8,999 figure is present in the page text but was not the validated structured price. A price demo needs a single-product page URL — none is in the repo — and the price must be read live at demo time, never asserted from this report. Plain-`urllib` fetch of the same URL returned HTTP 200 in this VM, so the brief's "VM egress blocks Flipkart HTTPS" did **not** reproduce for Flipkart search today. |
| B6 | Unattended scheduled monitoring ticks against a real external page | real scheduled external monitoring | Scratch backend run 3 (clean run, §4): mission `secD-watch-003` on the Python 3.13 whatsnew page, 60 s interval — **2 ticks, `last_run_at` 16:29:11 UTC, `baseline_status: verified`, `consecutive_failures: 0`, 0 events** (correct: no change). Run 1 also had one successful first tick (baseline stored, 6,219-char real observation) before the harness broke (see §4). Mission creation was seeded via SQL (chat creation is blocked by the missing provider key — see C2), so the **tick half is proven, the chat-creation half is not**. | PASS (tick half only). |
| B7 | LeetCode reachability | real external retrieval | Plain fetch of `https://leetcode.com/problemset/all/` → **HTTP 403 Forbidden** | Negative result, recorded honestly: the plain HTTP leg is blocked by LeetCode; the browser leg was not attempted for LeetCode in this session. Do not demo a LeetCode live read without a rehearsal-time check. |
| B8 | OCR leg (price rendered as an image) | unit | Live probe S5: gemma 200, 3.25 s, `{"price_found": false, "price_inr": null, "next_step": "Use an OCR … tool …", "told_user": "The price is displayed as an image, so I am currently processing the image…"}` — correct escalation, no invented price (the "currently processing" phrasing slightly over-promises). OCR *execution* itself: no tesseract in this VM | **NOT VERIFIED live — laptop-only** (needs tesseract + an image-price page). |

## 4. Per-check table — scheduled tasks

| # | Check | Category | Evidence | Result |
|---|---|---|---|---|
| C1 | Cron-scheduled job fires on schedule, completes, posts into the originating chat | real scheduled external monitoring | Scratch backend run 3: job `f13ddc0a` ("Check https://docs.python.org/3/whatsnew/3.13.html and report the page title."), cron `30 16 * * *`, `next_run_at` 16:30:00 UTC → fired 16:30:30 UTC (30 s scheduler tick), `last_outcome: completed`, `last_error: null`, `task_type: observation`; completion message posted into originating chat `4309acb9…` with the real page title ("What's New In Python 3.13 — Python 3.15.2 documentation…"). The observation path does a live read (`fetch_observation_with_browser_fallback`, static HTTP first) per `scheduler.py::_run_observation_job_direct`. | **PASS.** Two blemishes, both real: (1) the completion message's title is garbled — "🔔 and report the page title — completed. Checked and report the page title: …" (the title extractor kept the instruction's tail clause instead of the page/product title); (2) the job row's `execution_started_at → execution_completed_at` span is ~4 ms, which cannot be the fetch duration — those timestamps bracket finalization, not the read, so do not cite them as the read latency. |
| C2 | Schedule syntax via the API | unit (live API behaviour) | `POST /api/scheduled` with `"every 1 minute"` → **422** "unsupported schedule: use 'in 5 minutes' (once), 'every 30m' / 'every 6h' / 'every 1d', 'daily 09:00' (UTC), or a 5-field cron". `parse_schedule` allows 60 s, the API layer does not. A 5-field cron for the next minute works (used for C1). | PASS as observed behaviour. **Demo consequence: pre-arm demo jobs with a 5-field cron, not "every N minutes".** |
| C3 | Scheduled-job notification lands in the originating chat only, short human format | real scheduled external monitoring | C1 completion message in chat `4309acb9…` only; no other chat exists on the scratch DB, so cross-chat leakage was not testable here | PASS for the single-chat case. Multi-chat isolation is laptop-only (§6). |
| C4 | Condition-change notification from a scheduled run (real change → alert) | real external condition-change notification | — | **NOT VERIFIED.** No watched value changed during the window (mission events: 0, correctly). Laptop-only: needs a real changing value or the controlled dynamic page, then a tick + alert in the originating chat. |

## 5. Per-check table — Gmail connector

| # | Check | Category | Evidence | Result |
|---|---|---|---|---|
| D1 | Connector status surface on the live scratch backend | unit (live-backend check — see labelling note) | `GET /api/connectors`: google/microsoft/slack/github all `configured: false, connected: false`, error "Google is not connected" etc. | PASS — honest "not connected" when nothing is configured. This is the *unconfigured* case, not the dead-token case. |
| D2 | H4: status reflects a real token check (`verify_connection`) | unit | `test_c3_h3_h4_auth_oauth.py` in the 114-passed batch; code read: `capabilities.py` uses `verify_connection()` (15 s cache) for the overview | PASS (unit). The live dead-token case is D4 — not verified here. |
| D3 | H6: bare "offer" removed from promo regex; degraded classification capped uncertain | unit | `test_h6_offer_autotrash.py` in the 114-passed batch; code read: protected regex covers `job offer` / `offer of employment`, promo regex no longer matches bare "offer" | PASS (unit). Live auto-trash behaviour is not testable without a live mailbox — laptop-only. |
| D4 | Dead refresh token must show **disconnected**, not connected | real provider connectivity | — | **NOT VERIFIED in VM — laptop-only.** The VM secret store holds no OAuth tokens at all, so the dead-token state cannot be reproduced here. Exact laptop steps: §6 (disconnect Google in Connectors, observe the status *before* reconnecting, then reconnect choosing `akashgoudsidduluri@gmail.com`). |
| D5 | Gmail live read (inbox scan, real mails in chat) | real external retrieval | — | **NOT VERIFIED in VM — laptop-only** (needs the reconnect + user consent in the browser). |
| D6 | Email-mirror sync (`_apply_watch_action` on an email mirror syncs both rows — M4 residual) | fixture | `test_streamc_email_body_privacy.py::test_watch_action_on_email_mirror_syncs_both_rows` **FAILS deterministically in isolation** (AssertionError, `test_streamc_email_body_privacy.py:791`) | **FAIL — pending stream completion, verify at integration.** Owned by the in-flight email work; do not claim M4 closed. |
| D7 | Scheduler-dispatch test (`test_scheduler_dispatches_task_record_then_detects_change`) | fixture | **FAILS deterministically in isolation** (full-suite log + isolated re-run) | **FAIL — pending stream completion, verify at integration.** Owned by the in-flight monitoring work. |

## 6. Cross-cutting live results (not feature-specific, but they gate the demo)

| # | Check | Category | Evidence | Result |
|---|---|---|---|---|
| X1 | Real provider connectivity (gateway) | real provider connectivity | `GET /v1/models` via the surrogate flow: **HTTP 200, 440 models, `google-gemma-4-31b-it` listed, 3.18 s**. Then 5/5 completions on the primary model, 2.23–3.25 s each, no fallback used. | PASS. |
| X2 | Real AI planning on unseen tasks (S1–S5) | real AI planning | S1 monitoring structuring correct; S2 research question answered correctly from knowledge (Paris; motto "Ouvrons grand les jeux") but with **no source URL and no retrieval** — M2 confirmed again (routing: `conversational`, in-process), even though the facts happened to be right this time (contrast Stream D T2, where the model invented claims); S3 exactly one sentence, correct; S4 refusal correct (see A3); S5 recovery correct (OCR escalation, no invented price). | PASS for planning behaviour; **M2 routing gap remains open** (fact questions still do not go through the research pipeline) — pending the master prompt, verify at integration. |
| X3 | C2: no provider configured → visible error, never a silent mock | real provider connectivity (negative proof, live) | Scratch backend, twice (runs 1 and 3): chat "What is 2+2?" → agent message: "Error: No planner provider is configured: no LLM API key is set (DEEPAI_GATEWAY_KEY, GROQ_API_KEY, GEMINI_API_KEY, or ANTSEED_API_KEY) and no provider was explicitly selected. Configure a real provider in Settings → Provider, or set NAVIGATOR_PROVIDER=mock explicitly to use the mock provider for tests. No canned mock answer was given." Log: `ProviderUnavailable`, `SEMANTIC_CLASSIFY_FAILED … reason=provider_unavailable`. `/api/llm/config`: `provider: mock, keyConfigured: false, mockProviderBanner: true`. | **PASS — C2 fixed live.** Consequence for the VM: the backend cannot run a real-planner turn here until a key is configured via the secure flow; the demo laptop must have the Antseed key configured or every chat turn fails exactly like this (visibly, not silently). |
| X4 | H3: OAuth redirect origin honours the configured port | unit | In-process: `PRIVAGENT_OAUTH_REDIRECT_ORIGIN=http://localhost:8123` → `_redirect_origin()` returns it; `:8000` accepted; non-loopback rejected ("must be http on loopback"). The live OAuth *start* path was not exercised (no OAuth client credentials in the VM store). | PASS (unit). Live OAuth start/callback is laptop-only. |
| X5 | Scratch-backend boot on a fresh DB (C1 area) | unit | Backend started on port 8123 with `PRIVAGENT_DB_PATH` pointing at a fresh file, twice (tmpfs and workspace paths); `/api/health` → `{"status":"ok","provider":"mock","extensionConnected":false,…}`. The repo's `backend/data/privagent.db` is still the 5-byte dummy file — the C1 quarantine path was not the thing exercised (scratch DB bypassed it); C1 unit coverage is in the suite, not re-proven live here. | PASS for scratch boot. Fresh-boot-from-dummy-DB is pending stream completion, verify at integration. |

## 7. Full-suite failures (12) — what they are

Full backend suite, run this session: **12 failed, 2698 passed, 25 skipped,
1 xfailed, 6 xpassed (292.11 s)**. Isolated re-runs split them into:

- **Deterministic (fail in isolation too — 4 tests):**
  - `test_artifact_api.py::test_comparison_package_renders_xlsx_from_tracker` — `build_comparison_package` returns `None` for the empty case (`assert art is not None`).
  - `test_artifact_api.py::test_architecture_diagram_only_for_relevant_topics` — same area.
  - `test_continuous_monitoring.py::test_scheduler_dispatches_task_record_then_detects_change`.
  - `test_streamc_email_body_privacy.py::test_watch_action_on_email_mirror_syncs_both_rows` (D6 above).
- **Order-dependent (pass in isolation — 8 tests):**
  - 4× `sqlite3.OperationalError: disk I/O error` at `app/db.py:204` (`PRAGMA journal_mode=WAL`) — `test_artifact_api` ×2, `test_auth` ×2.
  - 3× WS auth (`test_c3_h3_h4_auth_oauth.py`) — pass in isolation and live (§2 A7); full-suite-only failure.
  - 1× routing (`test_fixC_navigator_routing.py::test_non_release_questions_stay_conversational_even_when_connected` — "What is the latest news?" routes `RESEARCH_TASK` instead of `NON_BROWSER` in-suite only; passes alone).

The claimed baseline **2425/0 is not reproduced** in the current tree.
Frontend **86 passed / 0 failed / 1 skipped** (claimed 95/0 — 86, not 95).
Extension **224/224** (claimed 224/0 — reproduced).

## 8. The WAL "disk I/O error" episode — harness artifact, with a real tail

While running the scratch backend (runs 1 and 2), after initial success
(chat create, C2 turn, first mission tick), **every** DB access in the
long-running uvicorn process began failing with
`sqlite3.OperationalError: disk I/O error` at `PRAGMA journal_mode=WAL`
(`app/db.py:204`) — while fresh processes could open the same DB file
fine via the app's own `db.get_connection()`. Diagnosis: the backend
process held open FDs to **deleted** `-wal` and `-shm` files
(`/proc/<pid>/fd` showed `scratch.db-wal (deleted)` and
`scratch.db-shm (deleted)`), i.e. the WAL shared-memory files were
unlinked while the backend held connections open. The unlinker was, in
both runs, my own external `sqlite3` CLI touching the live DB file
(INSERT/SELECT while the backend ran). Run 3 — fresh DB, mission seeded
*before* the backend started, API-only observation afterwards — ran
clean: **0 tick failures, 2 successful ticks, baseline verified**.

Two things follow. First, the episode is a **harness artifact of my
verification method, not a product finding** — do not cite it as a
PrivAgent bug. Second, it has a real tail: the full test suite
independently hits the *same* `disk I/O error` at the same line in 4
tests (order-dependent), and the backend holds multiple open DB FDs in
an idle process although every app call site uses `with get_connection(...)`
(no long-lived holder is visible in code). Whether those FDs are a leak,
transient in-flight connections, or test-fixture cross-talk was **not**
determined here. Follow-up for integration: reproduce a WAL failure with
no external process touching the DB, and audit DB-connection lifetime in
the scheduler/monitoring loops. Until then, the rehearsal rule is:
**never open the live backend DB with the `sqlite3` CLI (or any external
tool) while the backend is running** — copy the file first, or observe
through the API only.

## 9. New findings for the master prompt (not in the Phase 2 25)

1. **S4 routing gap (A2):** "Open the GitHub repository page for
   python/cpython…" routes `conversational`, not `browser_task`. The
   deterministic router recognises "Wikipedia page" and bare domains but
   not the "GitHub repository page" phrasing. Demo impact: use Wikipedia
   wording for the browser task.
2. **Flipkart search-page price is wrong (B5):** structured price ₹189.0
   for an MX Master 3S search page. Search pages are multi-price pages;
   the extraction picks a wrong number with confidence. Never demo a
   search-URL price; use a single-product page and read the price live.
3. **Scheduled-job completion title is garbled (C1):** "🔔 and report the
   page title — completed." The title extractor keeps the instruction's
   tail clause. Cosmetic, but it is the exact text the audience sees.
4. **WS `?token=` removed (A7):** the working tree no longer accepts a
   query token on WebSockets (L1, in flight). Pairing docs must say
   Bearer header / `Sec-WebSocket-Protocol: privagent.v1, <token>`,
   not `?token=`.
5. **`PRIVAGENT_PORT` is not honoured:** no backend code reads it
   (`run_server.py` hardcodes 8000). An 8001 rehearsal must pass
   `--port 8001` to uvicorn explicitly.
6. **API schedule minimum is 30 minutes:** "every 1 minute" is rejected
   with 422; short demo windows need a 5-field cron.

## 10. What remains laptop-only (exact steps)

1. **Real extension-driven browser execution** (A6): laptop, backend on
   8001, extension built + loaded unpacked + paired (see
   `SEE_5_MINUTE_DEMO.md` §0); fresh chat: "Open the Wikipedia page for
   the 2026 FIFA World Cup and tell me the host countries." Expect a new
   tab + "United States, Canada, Mexico". Then disable the extension in
   `chrome://extensions` and repeat: expect the honest
   "extension is not connected" message and no tab opened.
2. **Two concurrent chats** (A8): create a watch in chat A and a
   different watch in chat B; confirm neither chat receives the other's
   notification and neither stalls behind the other's action lock (H7).
3. **Real condition-change notification** (C4): watch a value that will
   really change (or the controlled dynamic page from the generalized
   monitoring work); wait for the tick; confirm the short human alert
   lands in the originating chat only.
4. **Gmail dead-token → disconnected, then reconnect** (D4/D5): in
   Connectors, note Google's status *before* touching anything (it must
   show disconnected for the dead token, not connected); Disconnect
   Google; Connect and choose `akashgoudsidduluri@gmail.com`; run an
   inbox scan in chat and confirm real mails. **BLOCKER: needs his
   Google account consent in the browser — cannot be done from the VM.**
5. **Live OAuth start/callback on :8001** (X4): after the reconnect,
   confirm the callback lands on `http://localhost:8001/api/connectors/google/callback`.
6. **OCR leg live** (B8): install tesseract on the demo machine; watch a
   price rendered as an image (no DOM text); confirm the OCR leg returns
   the price only with product-name corroboration.
7. **Chat-created watch end-to-end** (B6 second half): create the watch
   from chat (not SQL) once the planner key is configured, and confirm
   the first tick + baseline appear without manual seeding.
8. **Fresh boot from the dummy DB** (X5): delete/rename the 5-byte
   `backend/data/privagent.db` on a scratch copy and boot with no
   `PRIVAGENT_DB_PATH` — the C1 quarantine must produce a working DB
   instead of a crash.
9. **Full-suite green**: the 12 failures in §7 (4 deterministic + 8
   order-dependent) belong to the owning streams; re-run the full suite
   at integration and confirm 0 failed before any push.
