# SEE — Personal Testing Guide (laptop, Windows PowerShell)

Branch: `see-final-demo` (remote). Do NOT use `main` — it is at `90dcfa8` (28 Nov) and does not contain this work.

## 1. Clone and install

```powershell
cd C:\Users\<you>\Documents
git clone -b see-final-demo https://github.com/akashgoudsidduluri/PrivAgent.git
cd PrivAgent

python -m venv backend\venv
backend\venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt

npm install
cd extension; npm install; npm run build; cd ..
```

Python 3.12, Node 20+ required. Extension build output: `extension\dist\`.

## 2. Configure (PowerShell, same terminal as the backend)

```powershell
$env:NAVIGATOR_PROVIDER = "antseed"
$env:ANTSEED_BASE_URL = "https://akash-antseed.duckdns.org/v1"
$env:ANTSEED_MODEL = "google-gemma-4-31b-it"
$env:PRIVAGENT_OAUTH_REDIRECT_ORIGIN = "http://localhost:8001"
```

The Antseed API key lives only in the encrypted secret store / environment — never print, paste, or show it. Do NOT use `backend\run_server.py` — it hardcodes port 8000.

## 3. Start backend (port 8001) + frontend (5173)

```powershell
cd backend; ..\backend\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

New terminal:

```powershell
cd C:\Users\<you>\Documents\PrivAgent
npm run dev
```

Health check (must read `"provider":"antseed"`, never `"mock"`):

```powershell
Invoke-RestMethod http://127.0.0.1:8001/api/health
```

Point the UI at 8001 once (browser devtools console on the workspace page, then reload):

```js
localStorage.setItem("privagentApiBase", "http://127.0.0.1:8001")
```

## 4. Extension + pairing

1. `chrome://extensions` → Developer mode → **Load unpacked** → select `extension\dist\`.
2. Operator token: `backend\venv\Scripts\python.exe scripts\print_local_token.py` (run from `backend\`).
3. In the extension's service-worker console:

```js
chrome.storage.local.set({ privagentBackendBase: "http://127.0.0.1:8001" })
chrome.storage.local.set({ privagentLocalToken: "<token from print_local_token.py>" })
```

Verify: extension icon shows connected. Until paired, the backend refuses the socket (1008) — by design, no silent degraded mode.

## 5. Gmail

Connectors page → Google status. If it shows the wrong account or a dead token it must read **disconnected**, not connected. Disconnect Google, then **Connect → choose akashgoudsidduluri@gmail.com** (your click, your consent, in the browser). Re-check with "Check my mails". If reconnect does not complete, cut Workflow 4 — do not show the preloaded fake mailbox as Gmail.

## 6. Acceptance checklist (20–30 min)

| # | Action / exact prompt | Expected visible result | How to confirm real execution | Failure = |
|---|---|---|---|---|
| 1 | Fresh startup (§1–3) | `/api/health` → `status: ok, provider: antseed` | Health JSON, not a cached page | `provider: mock`, or backend unreachable |
| 2 | Chat: `In one short sentence, what is 2+2?` | One-sentence live answer (`2 + 2 equals 4.`) | Answer varies, no echo/canned greeting | Echo, canned greeting, provider error |
| 3 | Extension pairing (§4) | Icon connected; `/api/health` → `extensionConnected: true` | Tab opens in YOUR Chrome on next task | Socket refused / icon disconnected |
| 4 | Chat: `Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries.` | New tab opens to en.wikipedia.org/wiki/2026_FIFA_World_Cup; answer: United States, Canada, Mexico | Watch the tab open live in Chrome | No tab, wrong page, invented answer |
| 5 | Chat: `Alert me if the Logitech MX Master 3S on Flipkart drops below ₹9000.` | Watch created; live price read ₹8,999 (already below threshold) → genuine alert, labelled initially-satisfied, NOT a price drop | Alert in Alerts page + originating chat, with live price | No price, watch created with no read, or a PPTX |
| 6 | Chat: `Watch the Python 3.13 what's new page for text changes, and tell me when it changes.` | Watch with verified baseline + real first observation from docs.python.org/3/whatsnew/3.13.html | Baseline status `verified`, observation text present | Baseline stuck `pending`, no observation |
| 7 | Scheduled Tasks page: create `Check https://docs.python.org/3/whatsnew/3.13.html and report the page title.` every 30 min; then Run now | Task listed (name, status, interval, next/last run); run-now returns the real page title | `last_outcome: completed`, result in originating chat | Task missing, run-now silent, or simulated result |
| 8 | Pause then resume the task; change interval; cancel a test task | Status changes persist after page refresh and backend restart | Refresh page, restart backend, state unchanged | State lost or duplicated tasks |
| 9 | Alerts page | Real alerts from #5/#6, mark-as-read works, no duplicates | Alerts match backend data (not hardcoded cards) | Empty page, hardcoded cards, duplicates |
| 10 | Chat: `Check my mails` then `Find internship emails from the last week and summarize them.` | Real inbox mails returned and summarized; drafts need your explicit approval before sending | Mail content matches your real Gmail | Fake sandbox mails shown as Gmail, or auto-send |
| 11 | Refresh the page | All watches, tasks and alerts still present | Same state after refresh | State lost |

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Chat: "No planner provider is configured" | Provider not set (§2). Do NOT switch to `NAVIGATOR_PROVIDER=mock` for the demo. |
| UI: "Backend unreachable" | UI points at :8000 (Eclipse). Set `privagentApiBase` to :8001 (§3) + reload. |
| Extension icon disconnected | Token/base not stored (§4). Re-run pairing steps. |
| Gmail "Not connected" | Reconnect per §5. If it cannot complete, cut Workflow 4. |
| Watch baseline pending | Wait — do not demo a pending watch as live data. |
