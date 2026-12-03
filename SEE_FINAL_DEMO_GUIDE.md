# PrivAgent SEE Final Demo Guide

Frozen release branch: `see-final-demo` (incorporates upstream `1257dc5b`, custom OpenAI-compatible provider fallback integration, and browser navigation / direct research evidence / step timeline fixes).

---

## 1. Architecture Summary

### Provider Fallback Chain
Planner and conversational LLM calls execute through `FallbackProviderChain` (`backend/app/providers/fallback_chain.py`):

1. **Primary:** `antseed` (`ANTSEED_BASE_URL` / configured Antseed gateway model, e.g. `google/gemma-4-31b-it`).
2. **Secondary Fallback:** `groq` (`openai/gpt-oss-120b`, when `GROQ_API_KEY` is configured).
3. **Custom OpenAI-Compatible Fallback:** `100milionseek` (`CUSTOM_FALLBACK_BASE_URL=https://100milionseek.top/v1`, `CUSTOM_FALLBACK_MODEL=deepseek-v4.1-flash-free`, alternative `CUSTOM_FALLBACK_ALT_MODEL=jev-1.13-free`, Bearer key in `CUSTOM_FALLBACK_API_KEY` inside the encrypted secret store, rate-limited at 5 RPM / 5 concurrent with `Retry-After` and temporary failure cooldowns).

Failover behavior:
- Automatically fails over on HTTP `402` (credits/quota), `413` (request too large), `429` (rate limit + `Retry-After`), timeouts, and `5xx`/connection errors without losing `working_memory` or repeating already completed browser actions.
- Redaction (`privacy.py` + `adversarial_guard.py`) runs **before** any planner payload leaves the host (`allowScreenshots=false` by default).
- Active provider and failover transitions are logged safely (`ACTIVE_PROVIDER`, `PROVIDER_FAILOVER`, `PLANNER_PROVIDER`) without exposing API keys.

### Browser Navigation & Verification Flow
- **Extension execution (`extension/src/background.ts`, `extension/src/actionExecutor.ts`)**:
  - `navigate` / `new_tab` enforce a minimum `20_000ms` execution timeout (`25_000ms` deadline, up to `60_000 + 5_000ms`) so large pages (e.g. Wikipedia) do not abort mid-load/observe.
  - `waitForStable` waits for URL commit (`tab.url !== initialUrl`) when navigating to a new destination before accepting `readyState`/`complete`, preventing premature settlement on the prior page during redirects (`/releases/latest` -> `/releases/tag/...`), and `doNavigate` records the final observed URL (`obs.url || url`) as `evidence`.
- **Direct Research Evidence & Step Status Parity (`backend/app/agentLoop.py`, `backend/app/hub.py`, `backend/app/step_narrator.py`, `src/agentApp.ts`)**:
  - Tasks classified as `"RESEARCH"` by `completion_verifier.classify_instruction_type` harvest directly visited non-search pages via `_record_results_page_as_research_source`, persisting `SourceReference`, `EvidenceItem`, and `ResearchClaim` records in `working_memory["research_knowledge_package"]` across provider failovers (while still rejecting search-results and inaccessible pages).
  - Step progress carries `stepStatus` and `stepResultOk` cleanly across WebSocket `PROGRESS` frames and `GET /api/task/{id}`, matching `timeline.ts` so failed steps render as failed rather than completed.
- **Monitoring & Recurring Scheduling (`backend/app/monitoring_scheduler.py`, `backend/app/connector_runner.py`, `backend/app/intent_router.py`, `backend/app/objective.py`)**:
  - Windows-safe IST time formatting (no Linux-only `%-I` / `%-d` `strftime` directives).
  - Day-part recurring detection (`every morning at 9`, `every morning at 9 AM IST`, `each evening at ...`) routes product price asks to `monitor_product` watches and recurring checks to `/api/scheduled` cron jobs in IST (`UTC+5:30`).

---

## 2. Startup & Restart Commands (PowerShell)

Never start or restart from a repo-root bash chain with `&&`; run from Windows PowerShell using `;`.

### A. Backend (port `8001`)
```powershell
Set-Location C:\Users\AKASH\Projects\PrivAgent-SEE\backend
.\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

### B. Frontend (port `5173`)
```powershell
Set-Location C:\Users\AKASH\Projects\PrivAgent-SEE
npm run dev
```
Access the console UI at `http://localhost:5173/agent.html` (or `http://localhost:5173/`).

### C. Chrome Extension (`extension/dist`)
If extension sources were rebuilt (`Set-Location C:\Users\AKASH\Projects\PrivAgent-SEE\extension; npm run build`):
1. Open `chrome://extensions` and reload the **Navigator** unpacked extension pointing at `C:\Users\AKASH\Projects\PrivAgent-SEE\extension\dist` (or trigger `POST http://127.0.0.1:8001/api/extension/reload` with your operator bearer token).
2. Confirm `chrome.storage.local` points to `http://127.0.0.1:8001` with your valid `privagentLocalToken` (without printing or logging the token):
   - Non-secret backend config lives in `backend/.env` (`PRIVAGENT_API_BASE` / port `8001`, `CUSTOM_FALLBACK_*` non-secret settings).
   - Secrets (`CUSTOM_FALLBACK_API_KEY`, `ANTSEED_API_KEY`, `GROQ_API_KEY`, `PRIVAGENT_LOCAL_TOKEN`) live in the encrypted secret store (`backend/data/`).

### D. Health & Pairing Verification
Check backend health (`Authorization: Bearer <operator-token>`):
- `GET http://127.0.0.1:8001/api/health` -> expects `{"status": "ok", "extensionConnected": true, ...}`
- Frontend -> `http://localhost:5173/` returns HTTP `200`.

---

## 3. Verified Demonstration Prompts & Expected Outcomes

Run in sequence from `http://localhost:5173/agent.html` with the extension paired to `:8001`:

1. **Ordinary Conversational / Math Check**:
   - Prompt: `In one short sentence, what is 9 + 6?`
   - Expected: `completed`, returns `9 + 6 = 15.` with zero browser actions.

2. **Direct Browser Navigation & Question Answering (Issue 1 Fix)**:
   - Prompt: `Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries.`
   - Expected: `completed`, navigates to `https://en.wikipedia.org/wiki/2026_FIFA_World_Cup`, reports **Canada, Mexico, and the United States** with verified step statuses matching the task timeline.

3. **Direct Research Evidence & Redirect Verification (Issue 2 Fix + Provider Failover)**:
   - Prompt: `Open the official FastAPI GitHub repository. Find its latest release, release date, license and star count. Summarize the information and provide the source links.`
   - Expected: `completed`, navigates to `https://github.com/fastapi/fastapi` and `https://github.com/fastapi/fastapi/releases/latest` (redirected to `/releases/tag/0.165.1`), harvests both substantive sources (`0.92` reliability), fails over seamlessly from `antseed` (`402`) / `groq` (`413`) to `100milionseek:deepseek-v4.1-flash-free` (`200`), and returns the full verified summary with source links.

4. **Recurring Price Monitoring (Windows + Day-Part Routing)**:
   - Prompt: `Check the Onida AC price every morning at 9.`
   - Expected: `completed`, routes to `monitor_product`, activates a daily `9:00 AM IST` continuous price watch bound to the active conversation, no `Invalid format string` error. Interactive card supports Pause / Resume / Cancel.

5. **Recurring Scheduled Job & Lifecycle**:
   - Prompt: `Every morning at 9 AM IST, check the title of https://www.python.org and save the result.`
   - Expected: `completed`, creates an active daily cron job (`30 3 * * *`, `next_run_ist: "... 9:00 AM IST"`, bound to `conversation_id`). Verified with Control Center / `/api/scheduled` `Run Now`, `Pause`, `Resume`, and `Cancel`.

---

## 4. Known Limitations & Test Caveats

- **Provider quotas / latency**: If Antseed credits (`HTTP 402`) are exhausted and Groq rejects large DOM prompts (`HTTP 413`), planner turns fail over to `100milionseek:deepseek-v4.1-flash-free` (~7–32s latency, rate-limited at 5 RPM / 5 concurrent).
- **Mail / Gmail connector OAuth**: Background mailbox sync may log `Gmail authentication failed: token refresh did not return a new token` if local Gmail OAuth credentials have expired or been revoked; this does not block browser/research/scheduled tasks.
- **UI watch-cancel wording quirk**: When cancelling a monitor watch from chat (`cancel watch ...`), the watch row is deleted (`GET /api/monitoring/missions/{id}` returns `404`), but an upstream verification message may still prepend `"Cancel did not persist: the watch row still exists."` alongside `"Cancelled the watch ..."`.
- **Pre-existing pytest & UI test caveats on this Windows workstation**:
  - When `backend/.env` exists locally (`NAVIGATOR_PROVIDER=antseed`) and pytest skips loading the encrypted secret store (`is_pytest()`), `config.py` (`load_dotenv(..., override=True)`) overrides `conftest.py`'s `NAVIGATOR_PROVIDER=mock`, causing `test_memory_fast_path_site_completes_with_zero_planner_calls`, `test_memory_fast_path_topic_renders_diagram_artifact` (`test_streamB_price_check.py`), and `test_controlled_internship_listings_watch_via_scheduler` (`test_generalized_monitoring.py`) to fail with `ProviderUnavailable`.
  - `test_scheduler_dispatches_task_record_then_detects_change` (`test_continuous_monitoring.py`) fails in this Windows Python SSL environment (`CERTIFICATE_VERIFY_FAILED` against `https://example.org/product`).
  - `tests/ui_flicker.test.mjs` has 2 pre-existing layout/tab-index failures from upstream `see-final-demo` UI changes (unrelated to navigation/timeline parity fixes).

---

## 5. Troubleshooting

- **Extension shows disconnected (`extensionConnected: false`)**:
  - Verify backend is listening on `127.0.0.1:8001` (`Get-NetTCPConnection -LocalPort 8001`).
  - In extension Service Worker DevTools, check `chrome.storage.local.get(["privagentBackendBase"])` equals `"http://127.0.0.1:8001"` and `privagentLocalToken` matches the backend's active operator token, then reload the extension.
- **401 Unauthorized on frontend requests**:
  - Ensure `localStorage` on `http://localhost:5173` has `privagentApiBase = "http://127.0.0.1:8001"` and the matching `privagentLocalToken`.
- **All planner calls fail**:
  - Inspect backend terminal logs for `PROVIDER_FAILOVER`, `ACTIVE_PROVIDER`, and `PLANNER_PROVIDER` lines (`status=402`/`413`/`429`), check internet access to `https://100milionseek.top/v1`, and verify `CUSTOM_FALLBACK_API_KEY` is stored in the encrypted secret store.
