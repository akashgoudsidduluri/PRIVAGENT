# Adaptive Retrieval + Generalized Extraction — design (Stream B, §2/§3)

Date: 2026-12-03. Repo: `~/workspace/PrivAgent`, local main 6 commits ahead of
origin `90dcfa8` + uncommitted Phase 1 fixes. Nothing pushed.
Implementation: `backend/app/adaptive_retrieval.py`,
`backend/app/generalized_extraction.py`.
Tests: `backend/tests/test_adaptive_retrieval.py` (18),
`backend/tests/test_generalized_extraction.py` (24).

## 1. Retrieval strategy — why this shape

**Decision.** One ladder, six legs, cheapest reliable first:
connector / official API (cost 1) → HTTP (cost 2) → browser rendered DOM
(cost 3) → accessibility info from that render (cost 3, no second fetch) →
OCR / visual perception (cost 4, last resort).

**Alternatives considered.**
- *Browser-only retrieval.* Rejected: a render costs ~19–23 s live (2.07 s
  for a localhost fixture render, the rest is the page's own network) vs
  0.04–2.6 s for HTTP. Rendering every page would also burn the live-tab
  model for pages that never needed rendering.
- *HTTP-only retrieval.* Rejected: JS-rendered stores have no price in
  static HTML (Flipkart answered the monitor fetch with HTTP 503 live on
  2026-12-03 while serving JSON-LD to a browser).
- *Persistent shared Chromium over CDP.* Deferred, not rejected: it would
  reuse browser startup cost, but one shared profile/cookie jar across
  missions is a privacy regression. It needs per-mission isolated contexts
  first (see §4).

**Escalation ladder.** HTTP ok + validated field → stop. HTTP fails
(503 / timeout / transport) or HTTP ok but no validated field → browser.
Rendered DOM has no usable text → OCR (only with a screenshot, OCR
enabled, and a `tesseract` binary present). Any leg reporting
auth-required / human-verification / anti-bot → **stop, return `blocked`**;
the browser is never used to evade a block the HTTP leg hit. A 503 is
deliberately not "blocked": it is a refused fetch, not a challenge, and
the browser leg is the legitimate next client there (proven live by the
Flipkart 503 case). Nothing is ever guessed.

**Verified.** Fixture ladder: static page → HTTP leg only, ₹4,999 in
0.04 s; 503-to-monitor-UA page → browser leg, ₹1,299; captcha page →
`blocked/human_verification` with exactly one attempt (no browser render);
401 page → `blocked/auth_required`, one attempt. Live: Flipkart Onida
2023 1.5T 5-star, `read_price_once` ₹50,900 INR, JSON-LD, static HTTP,
2.6 s; `retrieve_observation` same price, HTTP leg, 1.8 s (2026-12-03
~21:00 IST). The ₹50,900 figure cross-checks against the public
Lootpost listing for the same model (₹50,900, out of stock). The earlier
₹8,999 figure was a different Onida model/URL; it was not re-run live
because that exact URL is not in the repo.

## 2. Headless Chromium vs the extension — complement, not replacement

PrivAgent's academic objective is on-device visual perception for
lightweight browser agents. Headless Chromium is an **additional execution
capability**; it does not replace the Chrome extension or local perception:

| Question | Answer |
|---|---|
| When is headless Chromium selected? | Background monitoring / one-off reads of **public, unauthenticated** pages, only after HTTP failed or returned no validated field. It is a fall-through, never the default. |
| When is extension-driven browsing selected? | Any **interactive or authenticated** task: the user's logged-in session, the live tab, clicks/typing, consent-gated actions. `select_methods(interactive=True)` / `(authenticated=True)` returns `[extension]` only — headless legs are excluded. |
| How does the planner select between them? | `select_methods()` encodes the rule (interactive/authenticated → extension; public read → HTTP → browser). Since Stream 1 (2026-12-03) the planner calls it: `_real_planner` selects at the start of the turn via `select_methods_for_task()` and `plan_from_observation` selects when the caller did not — the selected legs reach the prompt as a trusted `<retrieval-methods>` block. |
| Authenticated sessions in headless? | Never, without explicit user permission. Headless renders run in a fresh empty temp profile: no cookies, no credentials, no form submission (`browser_read.py`). There is currently **no permission flow** for a headless authenticated session; adding one is a product decision, not an implementation detail. |
| Integration with perception? | The browser leg reuses the same extraction (`monitor_check.extract_visible`) and the same structured-price validation as the HTTP leg. Accessibility info comes from the rendered DOM (aria-labels/roles/element names, cf. `grounding.py`'s DOM-derived tree) — an extraction leg on the same render, not a second fetch. OCR (`ocr.py`, tesseract) runs only on screenshots the operator opted into (`ALLOW_SCREENSHOTS` + `PRIVAGENT_OCR_ENABLED`); tesseract is **absent in this VM**, so the OCR leg is unit-tested (pure function) and reports unavailable live. |
| Background monitoring vs interactive browsing? | Monitoring is a scheduled, unattended read of a public page in an isolated throwaway profile; interactive browsing is a live tab in the user's session, driven by the extension, with the user present. They share extraction and privacy gates but never share a browser context, a profile, or credentials. |
| Is headless Chromium local or remote? | **Local.** `browser_read.render_page_dom` spawns a Chromium binary on this machine (`find_chromium`: `PRIVAGENT_CHROMIUM`, PATH, or the Playwright cache). In this VM it runs through a localhost forwarding proxy only because the VM egress proxy requires auth Chrome cannot supply — the forwarding proxy is loopback-only and injects the credential from the environment at runtime, never logging it. |
| Why the extension remains necessary? | Only the extension has the user's session, the live tab, the DOM-derived accessibility tree of the page the user is actually looking at, and the ability to act with consent. Headless Chromium can *read* a public page; it cannot *be* the user's browser. No extension-driven execution is claimed from headless results anywhere in this stream. |

## 3. Unified privacy & security audit (browser_read.py + new modules)

Every new path reuses the existing gates; no alternate path bypasses them.

- **Domain permissions / network destination validation.** Both legs gate
  the URL before fetching: `monitor_check._validate_monitor_url`
  (`monitor_check.py:138`) — scheme allow-list, no embedded credentials,
  internal-hostname block, canonical-IPv4 normalization (decimal/hex/octal
  forms), percent-encoded-host rejection, DNS-rebinding check for direct
  fetches. `adaptive_retrieval.retrieve_observation` pre-checks the same
  gate so a refusal appears in the attempt trail. Verified by test
  (`localhost` URL refused before any leg).
- **Redirect validation.** HTTP leg: `_ValidatingRedirectHandler`
  (`monitor_check.py:209`) re-validates every redirect hop.
  **Residual found:** the browser leg does **not** re-validate redirect
  hops — Chromium follows redirects itself (`browser_read.render_page_dom`,
  `browser_read.py:238`). Mitigation in place: the entry URL is gated, no
  cookies/credentials are sent, and extraction is structured-only (a
  redirected page can at worst yield a wrong price, which is validated as
  a structured field). Residual risk: a redirect to an attacker page could
  be rendered and its structured fields trusted. Recommended follow-up:
  render via CDP with redirect observation, or compare the final URL
  against the gate after the render. Not fixed in this stream (it would
  change `browser_read.py`'s subprocess contract other streams rely on).
- **Sensitive-information handling.** Observations pass through the
  existing redaction (`_redact_bare_otp_codes` in `fetch_observation`;
  `extract_visible` keeps only structured fields + visible text). OCR
  text is labelled untrusted and capped at 2000 chars (`ocr.py`).
  No new PII store is introduced.
- **Privacy-wall integration before planner egress.** Unchanged: retrieval
  produces observations; planner egress is upstream of this module.
  Page text is treated as data, never instructions — extraction only
  reads structured fields and text; nothing in a page can add a
  retrieval leg or a URL (URLs come only from the caller / the validated
  watch objective).
- **Credential isolation.** Headless renders carry no credentials:
  fresh temp profile per render, no cookie jar, no form submission
  (`browser_read.py:238-262`). The only credential in the path is the VM
  egress proxy auth, read from the environment at runtime, injected into
  a loopback-only forwarding proxy, never logged or written to disk
  (`browser_read.py:102-232`). Connector legs use the existing connector
  credential store; this module never touches a token.
- **Safe logging.** Browser errors are truncated to 200 chars
  (`browser_read.py:290`); proxy auth never appears in logs; attempt
  records carry method/reason/duration only, never page content.
- **Browser-context isolation.** One fresh `--user-data-dir` temp
  profile per render, deleted afterwards (`browser_read.py:238`). No
  shared profile, no cross-mission state.
- **Untrusted webpage instruction handling.** No instruction following
  from page content anywhere: `extract_visible` / `extract_generalized`
  parse structure; `detect_blocked` matches fixed marker regexes; the
  paraphrase parser matches fixed patterns on the *user's* text only.
- **Human approval requirements.** Unchanged: retrieval is read-only.
  Connector *mutating* operations still require confirmation in
  `connector_runner`; this module records a connector route but never
  executes a connector call.
- **No bypass found in the new code.** `detect_blocked` + ladder-stop
  is tested (captcha/401 → exactly one attempt, `blocked` status).
  The one known bypass-shaped gap is the browser-redirect residual
  above, reported not fixed.

## 4. Resource efficiency & scalability (measured, not claimed)

Measured in this VM (2026-12-03):
- Static HTTP read, fixture server: **0.04–0.59 s**.
- Headless render alone, fixture server: **2.07 s** (startup + render of
  a trivial page). Live Flipkart static read: **1.8–2.6 s** (HTTP leg).
  The 19–23 s live browser figure from the earlier fix is the *page's own
  network*, not Chromium startup — a localhost render proves startup is
  ~2 s.
- Full new + browser suites: 56 tests in 28.8 s (14 browser tests
  dominate at 22.6 s — each spawns Chromium).

What is implemented:
- **Cheapest reliable first** (selection above) — the browser leg runs
  only when HTTP cannot produce a validated field, so the common case
  never pays for a render.
- **Bounded concurrency:** a module-level semaphore caps concurrent
  headless renders at **2** (`BROWSER_MAX_CONCURRENT`,
  `adaptive_retrieval.py`). A third caller waits ≤10 s, then fails fast
  with `browser_busy` instead of spawning another Chromium. No
  unlimited process fan-out over concurrent monitoring ticks.
- **Bounded cost per render:** 40 s wall cap, 2 attempts max, 8 s
  virtual-time budget (+5 s per retry) — inherited from `browser_read.py`.
- **Cleanup:** fresh temp profile per render, deleted on exit; the
  loopback forwarding proxy is started on demand and shut down when the
  render finishes.
- **One render serves both price and text observation**
  (`read_rendered_observation`) — callers never render the same page twice.

What is NOT implemented (limitations, honest):
- No browser-process reuse: every render spawns a fresh Chromium
  (~2 s startup + hundreds of MB). Persistent-browser reuse with
  per-mission isolated contexts is the follow-up; it was not built
  because a shared profile would break context isolation (§3).
- No memory measurement was taken (no RSS instrumentation in this VM
  run); the "hundreds of MB" figure is Chromium's known footprint, not
  a measurement — do not cite it as measured.
- No cancellation token: a render in flight runs to its 40 s cap or
  completion. Scheduling fairness across missions (per-mission timeout /
  quarantine for slow missions) belongs to the scheduler, not this module.

## 5. Generalized extraction — why this pipeline

Precedence: JSON-LD/microdata/meta (reused `extract_visible`) →
generic semantic DOM (`data-price` attributes, price-named
`aria-label`s, price-classed elements) → accessibility info →
corroborated OCR text → generic `<table>` spec rows → (only if all
fail) an optional registered site adapter. No hostname appears in
extraction code. A price never comes from the first currency-looking
number in body text (tested: a page mentioning ₹999 shipping and
₹499 accessory with no structured field reports no price).

**Alternatives considered.** Per-site selector adapters as the primary
mechanism — rejected: every new site would need a code change, and the
model/page would be trusted over structure (the exact failure
`site_hints.py` documents for playbooks). AI-assisted interpretation of
raw page text — not built: no validated local model is available in
this environment for extraction, and an LLM verdict on a price would
need the same structured corroboration this pipeline already requires;
kept as a future leg behind the same validation rule.

**Verified.** Two invented sites (Northwind Outdoors tent, BluePeak
Cycles bike — appear nowhere else in the repo): JSON-LD price ₹7,499 +
spec table + `in_stock`; microdata price ₹54,999; data-attribute-only
variant ₹54,999 with no JSON-LD/microdata. 8 paraphrases
("tell me when X drops below Y", "watch X for a price drop",
"alert me if X goes under Y", …) map to the identical
`WatchObjective(price_below, "Trailhead Tent", 5000.0)`. OCR price
accepted only with product-name corroboration; rejected for a
different product's price and for two ambiguous amounts.

**Known limitation found while testing.** The base parser is
order-sensitive for microdata currency (a `priceCurrency` meta after
the price element leaves currency `None`). Fixed in the generalized
layer only: a missing currency is filled from a generic semantic
candidate carrying the *same* validated amount
(`generalized_extraction.py:extract_generalized`). The base parser
itself was not changed (shared file, other streams).

## 6. Scope discipline / integration notes

- Changed files are confined to the two new modules, the two new test
  files, and this design doc. **No existing file was modified** — the
  browser fix, `monitor_check.py`, `ocr.py`, `connector_router.py`,
  and `grounding.py` are reused, not rewritten.
- `retrieve_observation` is a new entry point; `read_price_once` /
  the scheduler are **now rewired to it** (Stream 1, §7 — the
  master-prompt integration this doc's §6 anticipated). The planner
  calls `select_methods()` via `select_methods_for_task()` (§7).
- Open follow-ups: browser-redirect hop validation (§3 residual);
  persistent-browser reuse with isolated contexts (§4); OCR leg live
  proof (needs tesseract on the demo machine — absent in this VM).

## 7. Stream 1 (B1/B8/H1/H2) — integration wiring, 2026-12-03

This section records the master-prompt Stream 1 integration. It does
not change the ladder in §1–§6; it wires the ladder into production
and pins which restrictions apply to which path.

### B1 — the planner and the price/monitor paths call the ladder

- `plan_from_observation` (`backend/app/planner.py`) selects legs
  for every plan via `select_methods_for_task()` when the caller did
  not already select them, and `build_prompt` renders them as a
  trusted `<retrieval-methods>` block. `_real_planner`
  (`backend/app/agentLoop.py`) selects at the start of the turn from
  the record (`is_browser_task` ⇒ interactive ⇒ extension only).
- `read_price_once` and `fetch_observation_with_browser_fallback`
  (`backend/app/monitor_check.py`) are now thin wrappers over
  `retrieve_observation()` — one ladder, one blocked-detection rule,
  one attempt trail for the one-off check, the watch tick, and the
  scheduled price job (which calls `read_price_once`). The old ad-hoc
  HTTP-then-browser code in both functions is gone.
- Availability is verified at selection time
  (`live_availability()`: `find_chromium()`, `hub.extension_sockets`,
  `ocr_available()` — all read live, never cached). `select_methods()`
  takes an `extension_connected` parameter: `False` selects nothing
  for an interactive/authenticated task, so no caller can mistake the
  returned list for a runnable plan. `None` keeps the legacy
  `[extension]` answer for callers that verify elsewhere; new code
  must use `select_methods_for_task()`, which always verifies.
- Call sites that genuinely cannot use `retrieve_observation()` are
  documented in its docstring with the reason: extension-driven
  execution (`hub.send_action` / the browser loop — needs the user's
  live tab and session), connector mutations (vendor-API writes
  behind an approval gate), and the multi-source research pipeline
  (a single observation is the wrong unit of work there).

### B8 — which restrictions apply to which path

| Path | Restriction |
|---|---|
| Public headless retrieval (isolated HTTP/headless path used by monitoring ticks, one-off price reads, scheduled observation jobs) | Must NOT depend on extension connectivity. A tick runs with the extension disconnected, with a user task active, or both: `background_browser_decision(OBSERVATION, …)` returns `isolated` unconditionally, and `check_monitor_http` never reads `hub.extension_sockets`. The only browser it needs is a local Chromium binary (or plain HTTP); when neither exists the tick fails honestly with the reason, it is not deferred. |
| Extension-driven tasks (interactive browser actions via the hub) | MUST require the extension connected AND appropriate user authorization, and must refuse cleanly otherwise: `hub.send_action` raises `EXTENSION_DISCONNECTED` when no socket is live (after a 3 s wait for a late connect), the agent loop's browser gate marks the task `blocked` (not `failed`) before planning, and `plan_from_observation` refuses any browser-action plan (`PLAN_INVALID`) when `extension_connected` is verified `False`. `retrieve_observation(interactive=True)` refuses outright — the isolated ladder must never be substituted for the user's session, even when the extension is connected. |

- **No deferral of headless ticks exists any more to remove.** The
  audit found exactly one deferral-shaped rule:
  `background_browser_decision` returns `defer` for `BROWSER_ACTION`
  / `RESEARCH` legs while a user task is active — that is the
  *extension* leg (a new tab in the user's browser), which must not
  yank the active tab, and it is kept deliberately. Observation ticks
  never consult `has_active_user_task()` for a go/no-go decision (the
  value is passed to the decision function only so the assertion
  `mode == "isolated"` is checked on the same call the scheduler
  makes). The one real exception to "ticks never touch the user's
  browser": a **non-`http(s)` target** has no isolated read, so
  `monitoring_scheduler.execute_monitor` falls back to a
  `hub.new_task` extension observation for it — that path does need
  the extension, and it is the only tick path that does.
- The scheduled price job annotates a failure with
  `browser_requirement_text()` only when *both* Chromium is absent
  *and* the extension is down (no browser of any kind was available);
  when Chromium exists the tick proceeds regardless of the extension.

### H1 — extension state in every planner prompt path (audit)

Audited every planner entry point (2026-12-03):

- `_real_planner` (`agentLoop.py`) — injects `extension_connected`
  (Stream D) and now also `retrieval_methods` (B1). Covered.
- Conversational sink (`agentLoop.py` ~6700) — appends the live line
  (Stream D). Covered.
- `build_prompt` (`planner.py`) — renders the `<live-capability>`
  block whenever `working_memory` carries the key, and the
  `<retrieval-methods>` block whenever legs were selected. It does
  NOT invent the boolean when the caller did not supply it (Stream D
  pins this: no state ⇒ no block, rather than a guessed one).
- `plan_from_observation` (`planner.py`) — the funnel every planner
  call passes through. New: refuses a browser-action plan
  (`PLAN_INVALID`) when `extension_connected` is explicitly `False`
  — both for deterministic plans (which bypass the prompt entirely,
  so the live line could never save them) and for LLM plans that
  disobeyed the block. Answer-only / wait plans are still returned.
- Providers' `plan_call` (gemini/groq/ollama/openai_compatible) —
  all funnel through `build_prompt` via `plan_from_observation`;
  no separate injection needed. Providers' `chat_call` paths that
  are NOT planner prompts (semantic classifier's own system prompt,
  the email classifier, the research pipeline's synthesis call) do
  not carry the line: they are not planning browser steps, so the
  line does not belong there.
- Pre-planning short-circuit lives upstream of the planner: the agent
  loop's browser gate (extension check before `_run_browser_loop`)
  and `intent_router` (`extension_connected: False` routes
  browser-shaped asks `NON_BROWSER`). The `plan_from_observation`
  refusal is the last line, not the first.

### H2 — price paths, end to end (what changed)

- The remaining dead end was not in the price branch's `if` chain —
  `read_price_once` already fell through to the browser — but in the
  fact that the one-off read, the watch tick, and the scheduled job
  each ran their own ad-hoc HTTP-then-browser code. All three now run
  the one ladder (`retrieve_observation`), so the fall-through is the
  same code with the same blocked rule everywhere.
- One deliberate behaviour change: a page that reports
  auth-required / human-verification / anti-bot is now a *failure*
  (`ok: False`, reason names the kind) in `read_price_once` and a
  raised error in `fetch_observation_with_browser_fallback`, where
  the old code returned the challenge text as an observation (and the
  old price read reported "no price field" for a page that had
  refused to show content). A challenge page must never become a
  monitoring baseline.
- `handle_price_check` still returns the formatted answer (price, or
  honest "Price unavailable — <HTTP reason>; <browser reason>") after
  both legs have run; it returns `None` only when there is no usable
  product URL at all, and the caller then falls through to the
  browser search. No schedule + link is ever minted in this branch,
  and no artifact/PPTX: the scheduled job path is a direct isolated
  read (`_run_observation_job_direct`), verified by
  `test_execute_job_price_check_is_direct_read_no_artifact` and the
  new both-legs-fail test in `test_b1_adaptive_integration.py`.

