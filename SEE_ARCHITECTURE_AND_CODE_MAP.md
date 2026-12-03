# SEE — Architecture and Code Map

## Stack

FastAPI backend (`backend/app/`), Vite + vanilla TS frontend (`src/`), Chrome MV3 extension (`extension/src/`). SQLite via `backend/app/db.py` (schema created at runtime by `db.init_db()`; no migration files). Provider: Antseed OpenAI-compatible gateway (`google/gemma-4-31b-it`).

## Where the demo features live

**Browser agent (Feature 4):** `backend/app/agentLoop.py` (planner loop, provider selection, C2 explicit-mock guard), `backend/app/planner.py`, `backend/app/capabilities.py` (live `extension_connected` injected into prompts — H1), `extension/src/background.ts` (WS pairing, token `privagentLocalToken`, per-task takeover), `extension/src/actionExecutor.ts` (click/navigate, allow-list + post-click URL verification), `extension/src/content*.ts` (DOM/a11y extraction, local perception).

**Monitoring + Alerts (Feature 1):** `backend/app/monitoring_spec.py` (canonical condition schema + lifecycle + failure taxonomy), `backend/app/task_types.py` (task routing, output contracts), `backend/app/monitoring_scheduler.py` + `backend/app/scheduler.py` (scheduled jobs, chat-scoped via `conversation_id`), `backend/app/change_detector.py` (condition evaluation, dedup), `backend/app/monitor_check.py` + `backend/app/browser_read.py` (static HTTP → rendered-browser fallback), `backend/app/adaptive_retrieval.py` (cheapest-reliable retrieval ladder), `backend/app/generalized_extraction.py` (JSON-LD/microdata/semantic DOM/a11y/OCR), `backend/app/url_safety.py` (SSRF/redirect validation — H5), `backend/app/cancellation.py` (cancellation tokens). Alerts UI: `src/agentApp.ts` + `src/visuals/demoPanels.ts`.

**Scheduled Tasks (Feature 2):** `backend/app/scheduler.py` (`create_job`, `start_job`, run-now, pause/resume/cancel), `backend/app/monitoring_orchestration.py`, chat ↔ Scheduled Tasks page sync via `src/agentApp.ts` / `src/taskconsole.ts`.

**Gmail (Feature 3):** `backend/app/connectors/oauth.py` (OAuth, redirect origin via `PRIVAGENT_OAUTH_REDIRECT_ORIGIN` — H3; `verify_connection()` live health — H4), `backend/app/email_intelligence/sync_engine.py` (on-device body parsing + local redaction), `backend/app/email_intelligence/classifier.py` (H6 offer fix, degraded → uncertain), `backend/app/email_intelligence/mission_setup.py` (chat-driven mission updates), `src/controlViews.ts` (Connectors page).

**Privacy/security:** `backend/app/privacy.py` (redaction), `backend/app/db.py` (Fernet-encrypted message content; C1 dummy-DB quarantine), `backend/app/main.py` (WS token auth — C3; CORS), `backend/app/config.py` (`PROVIDER_EXPLICIT_MOCK` — C2).

**Memory:** `backend/app/agent_memory.py` (semantic/episodic/procedural, fast path before planner), `backend/app/semantic_intent.py` (hybrid intent classification — B4).

**Tests:** `backend/tests/` (pytest), `tests/*.test.mjs` (frontend, node), `extension/tests/` (vitest).

## Key design decisions (defensible)

- Headless Chromium complements the extension; it never replaces it. Extension owns session/live tab/consent; headless reads public pages in a throwaway profile.
- Monitoring returns a structured observation; research returns research; an artifact is produced only when explicitly requested (bare research produces no file).
- Cheapest reliable retrieval first (connector/API → HTTP → rendered DOM → a11y → OCR); blocked (401/captcha/429) stops the ladder — never used to evade a challenge.
- A failed tick never overwrites a verified baseline; empty observation = extraction failure, never an observation.
- C2: a misconfigured machine fails loudly (`ProviderUnavailable`) instead of silently demoing mock answers.
