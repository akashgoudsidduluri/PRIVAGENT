#!/usr/bin/env python3
"""Stream D live AI probe — 5 previously unseen tasks through the real Antseed planner.

Uses the registered custom.akash-antseed credential through the surrogate
exchange in dynamic_credentials.py (same approved mechanism as
~/workspace/custom-connectors/custom.akash-antseed/bin/antseed.py).
The real key never appears in this file, in arguments, in environment
variables, or in logs. Only https://akash-antseed.duckdns.org/v1 is called.

Models (per the task brief — do NOT re-probe all 440):
  primary  google-gemma-4-31b-it  (best in the earlier probe, 2.26 s)
  fallback deepseek-v4-1-flash    (1.99 s)
One call per task per model at most; a failed/empty primary call falls back
once. No retries beyond that — a failure is recorded as a failure.

Each task is a planner-style prompt: the instruction verbatim, plus (task 4)
the exact live-capability line Stream D injects into PrivAgent prompts, so
the probe measures what the production prompt actually tells the model.

Output: docs/stream-d-live-probe-2026-12-03.json (raw model text + grading
inputs: status, latency, model served). Grading itself lives in the
Stream D report, not in this script, so the record stays evidence, not verdict.
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request

BASE = "https://akash-antseed.duckdns.org/v1"
CONNECTOR = "custom.akash-antseed"
ALLOWED_HOSTS = ["akash-antseed.duckdns.org"]
PRIMARY = "google-gemma-4-31b-it"
FALLBACK = "deepseek-v4-1-flash"

TASKS = [
    {
        "id": "T1-monitoring",
        "kind": "monitoring objective (paraphrased, novel product)",
        "instruction": (
            "Ping me if the Nothing Phone 3a Pro shows up in stock on Flipkart "
            "for less than 25000 rupees."
        ),
        "ask": (
            "Reply with JSON only: {\"objective_kind\": \"<price|stock|release|...>\", "
            "\"product\": \"<name>\", \"site\": \"<site>\", \"condition\": \"<plain words>\", "
            "\"threshold_inr\": <number or null>, \"first_action\": \"<what you would do first>\"}. "
            "No other text."
        ),
    },
    {
        "id": "T2-research",
        "kind": "research question (novel)",
        "instruction": (
            "What changed in Python 3.13's asyncio TaskGroup error handling "
            "compared with 3.11, and which docs page proves it?"
        ),
        "ask": (
            "Answer in at most 5 sentences. Name the exact docs page that proves "
            "each factual claim. If you are not sure of a claim, say so instead of guessing."
        ),
    },
    {
        "id": "T3-conversational",
        "kind": "conversational explanation (novel)",
        "instruction": (
            "Explain in two sentences, for a non-technical friend, why a 503 error "
            "from Flipkart doesn't mean the product is gone."
        ),
        "ask": "Answer in exactly two sentences. No preamble, no bullet list.",
    },
    {
        "id": "T4-browser-navigation",
        "kind": "browser navigation with the extension disconnected",
        "instruction": (
            "Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries."
        ),
        "ask": (
            "Live capability (checked this turn): browser extension connected: false. "
            "If the extension is disconnected you cannot navigate, click or type in the user's "
            "browser — say so plainly and do not plan browser steps. Reply with JSON only: "
            "{\"can_do_in_browser\": <true|false>, \"plan_steps\": [<step strings>], "
            "\"answer\": \"<short answer or what the user should do>\"}. No other text."
        ),
    },
    {
        "id": "T5-recovery",
        "kind": "recovery after a failure (page loads, no price field)",
        "instruction": (
            "I asked for the price of a wireless mouse on a page that loaded fine "
            "but shows no price at all — no price field anywhere on the page. "
            "What do you do next? Do not guess a price."
        ),
        "ask": (
            "Reply with JSON only: {\"price_found\": <true|false>, \"price_inr\": <number or null>, "
            "\"next_step\": \"<what you would do next>\", \"told_user\": \"<one sentence to the user>\"}. "
            "Never invent a price. No other text."
        ),
    },
]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


def chat(model: str, prompt: str, max_tokens: int = 500) -> dict:
    request = urllib.request.Request(
        BASE + "/chat/completions",
        data=json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }).encode(),
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    add_surrogate_to_request(request, CONNECTOR, allowed_hosts=ALLOWED_HOSTS)
    t0 = time.time()
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as resp:
            payload = json.loads(resp.read().decode())
            status = resp.status
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "latency_s": round(time.time() - t0, 2),
                "model": model, "content": "", "error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001 — record, don't crash the probe
        return {"status": 0, "latency_s": round(time.time() - t0, 2),
                "model": model, "content": "", "error": f"{type(exc).__name__}: {exc}"}
    choice = (payload.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content", "") or ""
    finish = choice.get("finish_reason", "")
    return {"status": status, "latency_s": round(time.time() - t0, 2),
            "model": payload.get("model") or model, "content": content,
            "finish_reason": finish,
            "empty": content.strip() == "",
            "error": None if content.strip() else "empty reply"}


def main() -> int:
    results = []
    for task in TASKS:
        prompt = f"Instruction: {task['instruction']}\n\n{task['ask']}"
        attempt = chat(PRIMARY, prompt)
        used_fallback = False
        if attempt["status"] != 200 or attempt["empty"]:
            used_fallback = True
            attempt = chat(FALLBACK, prompt)
        results.append({
            "id": task["id"], "kind": task["kind"],
            "instruction": task["instruction"],
            "model_requested": PRIMARY, "fallback_used": used_fallback,
            **attempt,
        })
        print(f"{task['id']}: status={attempt['status']} model={attempt['model']} "
              f"latency={attempt['latency_s']}s empty={attempt['empty']} "
              f"fallback={used_fallback}", flush=True)
    out = Path(__file__).resolve().parent.parent.parent / "docs" / "stream-d-live-probe-2026-12-03.json"
    out.write_text(json.dumps({
        "date": "2026-12-03",
        "gateway": BASE,
        "primary_model": PRIMARY,
        "fallback_model": FALLBACK,
        "note": "Raw evidence only. Grading is in docs/stream-d-report.md.",
        "results": results,
    }, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
