# SEE — 5-minute demo (4 Dec 2026)

**Four features only. Four to five minutes total. Everything live, nothing
mocked, nothing fixture, nothing pre-recorded.** If a feature cannot run
live, cut it on the spot using the verified alternative in §4 — never
substitute a fixture, a sandbox mailbox, or a mock-planner answer.

Rule for the whole demo: a result is shown only if it was produced live,
in front of the audience, by the real system — a real page, a real
schedule, a real inbox, a real browser tab. A price is stated only if it
was read live at demo time; a page title only if it was fetched live.
Section D verification for every claim below:
`docs/section-d-verification-2026-12-03.md`.

Repo state: local main, 6 commits ahead of origin `90dcfa8`, plus
uncommitted work. **Do not push before or during the demo.**

## 0. Setup — before the clock starts (about 10 minutes, not counted)

Do all of this before the audience arrives. The 4–5 minutes cover §1–§4
only. If any check in §0 fails, fix it now — do not start the clock
hoping it heals mid-demo.

### 0.1 Backend (port 8001) + frontend (port 5173)

```bash
cd ~/workspace/PrivAgent/backend
# No backend/.env file is needed for these steps if the key lives in the
# encrypted secret store; otherwise set the vars below in backend/.env.
# NEVER print, paste, or show the key value — on screen or in chat.
NAVIGATOR_PROVIDER=antseed \
ANTSEED_BASE_URL=https://akash-antseed.duckdns.org/v1 \
ANTSEED_MODEL=google-gemma-4-31b-it \
PRIVAGENT_OAUTH_REDIRECT_ORIGIN=http://localhost:8001 \
/home/hatch/.venvs/privagent/bin/python -m uvicorn app.main:app \
  --host 127.0.0.1 --port 8001
```

Notes — read these, they are all verified traps:

- **Do NOT use `backend/run_server.py`** — it hardcodes port 8000. Pass
  `--port 8001` to uvicorn explicitly.
- **`PRIVAGENT_PORT` does nothing** — no backend code reads it. Set it if
  you like for forward-compat, but the CLI flag is what binds 8001.
- `PRIVAGENT_OAUTH_REDIRECT_ORIGIN=http://localhost:8001` is required —
  without it the OAuth callback goes to `:8000` and Gmail reconnect fails
  (Phase 2 H3; verified in-process: the env value is honoured, non-loopback
  origins are rejected).
- The API key itself lives only in the encrypted secret store
  (`backend/data/secrets.enc.json`) or the environment — never in a file
  you show, never in chat.

```bash
cd ~/workspace/PrivAgent
npm install
npm run dev
# Frontend on http://localhost:5173 — read the actual port from the
# terminal output and use that.
```

### 0.2 Point the UI at port 8001 (do this once, then reload)

The UI defaults to `http://localhost:8000` (which is the Eclipse server
on this machine, not PrivAgent). In the browser devtools console on the
workspace page:

```js
localStorage.setItem("privagentApiBase", "http://127.0.0.1:8001")
```

Then reload the page. **Verify:** `GET http://127.0.0.1:8001/api/health`
returns `{"status":"ok","provider":"antseed",…}`.
**STOP if it says `"provider":"mock"`** — the planner is not configured
and every chat turn will fail with a visible "No planner provider is
configured" error (Section D X3 — the C2 fix working as designed; it
fails loudly instead of faking). Fix the provider config; do not demo
on mock. The mock banner must be gone.

### 0.3 Operator token (UI + extension pairing)

```bash
cd ~/workspace/PrivAgent/backend
./venv/bin/python scripts/print_local_token.py
```

- **UI:** on the first 401 the workspace prompts for the token — paste it
  once (stored as `privagentLocalToken` in localStorage).
- **Extension:** in the extension's service-worker console:

```js
chrome.storage.local.set({ privagentBackendBase: "http://127.0.0.1:8001" })
chrome.storage.local.set({ privagentLocalToken: "<token from print_local_token.py>" })
```

**Verify pairing:** the extension icon shows connected. Until paired, the
backend refuses the socket (Section D A7, verified live: no-token
handshake → rejected; valid token → accepted). There is no first-run
exception — an unpaired extension gets a closed socket, not a silent
degraded mode.

### 0.4 Extension build + load

```bash
cd ~/workspace/PrivAgent/extension
npm run build        # vite build x3; output in extension/dist/
```

In Chrome: `chrome://extensions` → Developer mode → **Load unpacked** →
select `extension/dist/`. Confirm the extension is enabled and its icon
is present. Close stray Chrome windows — one profile, one agent session.

### 0.5 Planner sanity check (30 seconds, in chat)

Type exactly:

> In one short sentence, what is 2+2?

Expected genuine result: a one-sentence answer (`2 + 2 equals 4.` or
equivalent) from the live model. If it echoes the question, returns a
canned greeting, or errors about the provider — **stop**. The planner is
not live.

### 0.6 Pre-arm the two background items (5+ minutes before the demo)

These need wall-clock time, so they are armed before the clock starts
and *fire/show* during the demo. Both use real external pages.

**a) Monitoring watch (for Workflow 2).** In a fresh chat, type exactly:

> Watch the Python 3.13 what's new page for text changes, and tell me when it changes.

Then confirm in the monitoring view that the watch exists with a
**verified baseline** and a real first observation (page text from
`https://docs.python.org/3/whatsnew/3.13.html`). Section D B6 proves
this path in the VM: two unattended ticks, baseline verified, 0 failures.
If the baseline is still pending at demo time, wait — do not demo a
pending watch as if it were live data.

**b) Scheduled job (for Workflow 3).** Create it via the API so the fire
minute is exact (the API rejects `"every 1 minute"` — minimum interval
is 30 minutes — so use a 5-field cron for a minute inside Workflow 3's
slot). Pick the minute first from the demo start time, then:

```bash
TOKEN=$(cd ~/workspace/PrivAgent/backend && ./venv/bin/python scripts/print_local_token.py)
curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"instruction":"Check https://docs.python.org/3/whatsnew/3.13.html and report the page title.","schedule":"<MM> <HH> * * *","conversationId":"<chat-id from step 0.5>"}' \
  http://127.0.0.1:8001/api/scheduled
```

Replace `<MM> <HH>` with the target minute/hour (UTC) and `<chat-id>`
with the chat the job must report into. Confirm the response shows
`"status":"active"` and the right `next_run_at`. Section D C1 proves the
fire: due on the minute, ran ~30 s later, `last_outcome: completed`,
completion posted into the originating chat with the real page title.

### 0.7 Gmail decision (make it now, not mid-demo)

Open **Connectors** in the UI and read Google's status:

- **If Google shows connected as `akashgoudsidduluri@gmail.com`:**
  Workflow 4 runs. Do a 10-second check in chat ("Check my mails") and
  confirm real mails come back before the audience arrives.
- **If Google shows the old/wrong account or a dead token:** it must show
  **disconnected**, not connected (Phase 2 H4). Disconnect Google, then
  **Connect → choose `akashgoudsidduluri@gmail.com`** (your click, your
  consent, in the browser — this cannot be done from anywhere else).
  Re-check with "Check my mails". If the reconnect does not complete
  before the demo, **cut Workflow 4** and run the §4 alternative instead.
  Do not show the preloaded fake mailbox as Gmail — it is not Gmail.

### 0.8 Go / no-go (5 minutes before)

| Check | Must read |
|---|---|
| `GET /api/health` | `"provider":"antseed"` (not `mock`) |
| Chat sanity (§0.5) | Live one-sentence answer, no echo |
| Extension icon | Connected (paired token + `:8001` base set) |
| Watch (§0.6a) | Baseline **verified**, real observation text present |
| Scheduled job (§0.6b) | `status: active`, `next_run_at` inside Workflow 3's slot |
| Gmail (§0.7) | Connected as `akashgoudsidduluri@gmail.com` **or** the decision to cut Workflow 4 is made and the §4 alternative is ready |

If any row fails and cannot be fixed in 5 minutes, cut the affected
workflow per §4. A cut feature is a rehearsal finding, not a failure of
the demo — a faked feature is.

---

## 1. Workflow 1 — Extension-driven browser agent (~70 seconds)

**Exact prompt** (fresh chat, type verbatim):

> Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries.

**Expected genuine result:** the extension opens a new tab to
`https://en.wikipedia.org/wiki/2026_FIFA_World_Cup` and the chat answers
**United States, Canada, Mexico**, with the page as the source.

**Required user interaction:** none during the task — watch the tab open
and the answer arrive. (Setup interaction only: extension already paired
in §0.3–§0.4.)

**Why this exact wording:** it is the proven routing — Section D A1:
this wording routes `browser_task` in the production router. Do **not**
rephrase it as "Open the GitHub repository page for …" — Section D A2:
that phrasing routes `conversational` and would be answered from model
knowledge instead of opening the page.

**If it fails:**

1. Answer says the extension is disconnected / no tab opens → the
   extension is unpaired or disabled. Re-check §0.3–§0.4 (token pasted?
   base `:8001` set? extension enabled?). The honest refusal *is* the
   system working — say so, fix pairing, and re-run once.
2. Tab opens but the answer has no countries → let the task finish; do
   not narrate over it. If it ends `blocked`, state the reason shown.
3. **Verified alternative (same feature, same proof):** disconnect the
   extension in `chrome://extensions` and repeat the prompt — expect the
   honest "extension is not connected" message and **no** tab opened.
   That refusal is itself a genuine demonstration of the capability
   gate (Section D A3/A4: the live model refuses browser steps when
   disconnected and invents nothing). Then re-enable and re-run the
   main prompt if time allows.

---

## 2. Workflow 2 — Live monitoring (~70 seconds)

**What you show:** the watch armed in §0.6a, plus one live read.

**a) Show the watch (30 s).** Open the monitoring view for the
"Python 3.13 what's new" watch. Point at: status **active**, baseline
**verified**, last observation text from the real page
(`https://docs.python.org/3/whatsnew/3.13.html`), last tick time.
This is data from unattended ticks that already ran — say the tick time
out loud.

**b) One live read in chat (40 s).** In the same chat, type exactly:

> Check https://docs.python.org/3/whatsnew/3.13.html and report the page title.

**Expected genuine result:** the chat reports the live page title —
**"What's New In Python 3.13 — Python 3.15.2 documentation"** (verify
live at demo time; the "3.15.2" is because docs.python.org serves `/3/`
as latest — say that if it appears on screen). Section D B3 proves the
read: HTTP leg, ~1.4 s, 122,777 chars of real page text.

**Required user interaction:** none.

**If it fails:**

1. The read returns "unavailable" or no title → state it plainly; the
   watch in (a) still stands as the monitoring proof. Do not retry more
   than once.
2. **Verified alternative (same feature, different page):** run the same
   one-off read against `https://github.com/python/cpython/releases`
   — Section D B2 proves it reads live (~1.7 s). Note on screen that
   the live page really lists no releases (cpython publishes via tags),
   so the observation is the page's real text, not a release list.
3. **Do NOT fall back to a Flipkart price read.** Section D B5: a
   Flipkart *search* page returns a wrong structured price (₹189 for an
   MX Master 3S search). A price demo needs a single-product page URL
   and a live read — if you do not have one verified at rehearsal,
   skip price entirely. Never state ₹8,999 (or any price) from memory.

---

## 3. Workflow 3 — Scheduled tasks (~60 seconds)

**What you show:** the job armed in §0.6b firing live and reporting
into the chat that created it.

**Choreography (this matters):** the scheduler claims due jobs about
every 30 s, so a job due on the minute fires up to ~30 s into the
minute. Start this workflow ~15 s before the armed minute so the
completion lands mid-slot. Keep the originating chat open on screen.

**Expected genuine result:** a short message arrives in the originating
chat, e.g. "🔔 … — completed. Checked …: What's New In Python 3.13 —
Python 3.15.2 documentation …" with the real page title. Section D C1
proves it: due 16:30:00 UTC, fired 16:30:30 UTC, `last_outcome:
completed`, `last_error: null`, posted into the originating chat only.

**Required user interaction:** none. (Do not click "run now" — that is a
manual run, not a scheduled one, and proves nothing about the
scheduler.)

**If it fails:**

1. Nothing arrives by 60 s past the minute → open the scheduled-jobs
   view on screen and show the job row: `last_run_at`, `last_outcome`,
   `last_error`. If it says `failed` with a reason, read the reason out
   loud. That is an honest result, not a demo failure.
2. **Verified alternative (same feature, past proof shown live):** show
   the job's `last_run_summary` from its previous run in the same view
   — a real completed run with its real timestamp — and state clearly
   that it is the previous run, not this minute's. Then re-arm the job
   for the next minute and let it fire after the demo if the audience
   wants to see it.
3. **Known blemish, say it if it shows:** the completion message's
   title can read "…and report the page title — completed." (the title
   extractor keeps the instruction's tail clause — Section D C1). It is
   cosmetic; the page title that follows it is the real result.

---

## 4. Workflow 4 — Gmail connector (~60 seconds)

**Only run this if §0.7 passed. Otherwise run the alternative below —
do not improvise a Gmail demo.**

**Exact prompt** (fresh chat, type verbatim):

> Check my mails.

**Expected genuine result:** a short summary of real mails from
`akashgoudsidduluri@gmail.com` — subjects/senders from the live inbox,
including any time-sensitive items (e.g. the Jolly Healthcare assignment
due 5 Dec, the HackerRank interview invite). Do **not** name specific
mails in advance — the inbox is live and its contents are whatever they
are at demo time. If an interview or deadline mail is shown, say its
date out loud from the mail itself.

**Required user interaction:** none during the task (consent was given
at reconnect in §0.7). If the connector asks to re-confirm access,
that click is yours, on screen, and part of the demo.

**If it fails:**

1. "Not connected" / "No active mail account" → the reconnect did not
   hold. Show the Connectors screen: Google must read **disconnected**
   (Section D D2 — a dead token showing disconnected is the H4 fix
   working). Then **cut the workflow**; do not show the fake mailbox.
2. **Verified alternative (same feature area, honest proof):** show the
   Connectors screen live — Google **disconnected** after the dead
   token, the disconnect/reconnect flow, and the status reflecting a
   real token check. That demonstrates the connector health honestly.
   Then move on; the demo is 3 features + 1 honest cut, which is
   better than 4 features with 1 fake.
3. Never open the preloaded fake mailbox in the demo. It is a sandbox
   with fake Microsoft/Google interview mails and proves nothing about
   Gmail.

---

## 5. Timing

| Slot | Workflow | Time |
|---|---|---|
| §1 | Extension browser agent | ~70 s |
| §2 | Live monitoring | ~70 s |
| §3 | Scheduled tasks | ~60 s |
| §4 | Gmail connector | ~60 s |
| — | Transitions (switch chats/views) | ~30 s |
| **Total** | | **~4 min 50 s** |

If a workflow is cut per §4, the demo runs short — that is correct.
Do not fill the gap with an unplanned feature.

## 6. Troubleshooting (global)

| Symptom | Cause (verified) | Do this |
|---|---|---|
| `provider: mock` in `/api/health`, or mock banner in UI | No LLM key configured in this install | Stop. Set the Antseed provider via Settings / secure store (§0.1). Never demo on mock — C2 now fails loudly instead of faking (Section D X3). |
| Chat turn returns "No planner provider is configured" | Same as above | Same as above. Do not switch to `NAVIGATOR_PROVIDER=mock` for the demo. |
| UI shows "Backend unreachable" | UI is talking to `:8000` (Eclipse), not `:8001` | `localStorage.setItem("privagentApiBase", "http://127.0.0.1:8001")` + reload (§0.2). |
| Extension socket closed / 1008 behaviour | Extension unpaired or wrong base | Re-paste the token and set `privagentBackendBase` to `:8001` (§0.3). No-token handshakes are rejected by design (Section D A7). |
| Backend won't start / port in use | Something already on 8001 (or 8000 is Eclipse) | `ss -ltn \| grep 8001`; kill only your own scratch server. Never start PrivAgent on 8000 — that is Eclipse's port on this machine. |
| `GET /api/scheduled` 422 "unsupported schedule" | Interval below the 30-minute API minimum | Use a 5-field cron for short windows (§0.6b, Section D C2). |
| Watch shows baseline "pending" | First tick has not landed yet | Wait for one tick (≤60 s + 10 s loop). Do not present a pending baseline as live data. |
| Any external page fails to load | Retailer/LeetCode blocking (LeetCode plain HTTP → 403, Section D B7) | Use the §4 verified alternative for that workflow. Do not route around a block, do not retry in a loop. |

## 7. What is deliberately NOT in this demo

- **Two concurrent chats** — not verified live in the VM (Section D A8);
  needs two live chats + extension. Do not attempt it in 5 minutes.
- **OCR / image-price reads** — no tesseract in the VM; live OCR is
  unproven (Section D B8). Do not demo it.
- **LeetCode live reads / clicks** — plain HTTP is 403-blocked; the
  click path has a known live failure (duplicate step, no post-click URL
  check). Cut.
- **Flipkart price** — search-page extraction returns a wrong price
  (Section D B5). No price claim without a verified single-product live
  read at rehearsal time.
- **Job applications, cold mail, checkout, payments** — out of scope for
  SEE and unproven live.
- **The mock provider, fixture sites, the controlled dynamic page, the
  fake mailbox** — never presented as live, in any workflow.

## Appendix — command reference

```bash
# Backend (port 8001) — from ~/workspace/PrivAgent/backend
NAVIGATOR_PROVIDER=antseed ANTSEED_BASE_URL=https://akash-antseed.duckdns.org/v1 \
ANTSEED_MODEL=google-gemma-4-31b-it \
PRIVAGENT_OAUTH_REDIRECT_ORIGIN=http://localhost:8001 \
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001

# Frontend — from ~/workspace/PrivAgent
npm run dev            # http://localhost:5173

# Extension — from ~/workspace/PrivAgent/extension
npm run build          # output: extension/dist/ (load unpacked in Chrome)

# Operator token — from ~/workspace/PrivAgent/backend
./venv/bin/python scripts/print_local_token.py

# Health (must read provider antseed)
curl -s http://127.0.0.1:8001/api/health
```
