"""Stream B: one-off price_check, watch immediate price, click
verification/dedup, allow-list on click-through — plus the Stream A
caller patch (chat_id threading into scheduled jobs).

Every live-network claim here is labelled: the HTTP reads below run
against a local FIXTURE server (127.0.0.1), never a real store page.
The LIVE Flipkart read is recorded separately in the stream report
(read_price_once against amazon.in, 2026-12-03); a LIVE LeetCode
navigation still needs the user's laptop Chrome + extension and is
NOT claimed by any test here.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from app import agentLoop, db

# ---------------------------------------------------------------------------
# Fixture HTTP server: a product page with a JSON-LD price, and a page
# with no price field at all.
# ---------------------------------------------------------------------------

_PRODUCT_HTML = """<html><head><title>Acme Phone X</title>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Product", "name": "Acme Phone X",
 "offers": {"@type": "Offer", "price": "129999", "priceCurrency": "INR"}}
</script></head>
<body><h1>Acme Phone X</h1><p>Flagship phone.</p></body></html>"""

_NOPRICE_HTML = """<html><head><title>Field Notes</title></head>
<body><h1>Field Notes</h1><p>Nothing for sale here, no amounts at all.</p></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = _NOPRICE_HTML if self.path.startswith("/noprice") else _PRODUCT_HTML
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # keep the test log clean
        pass


@pytest.fixture(scope="module")
def fixture_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = str(tmp_path / "streamB.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    return path


def _missions(database):
    with db.get_connection(database) as conn:
        return conn.execute("SELECT * FROM monitoring_missions").fetchall()


def _jobs(database):
    with db.get_connection(database) as conn:
        return conn.execute("SELECT * FROM scheduled_jobs").fetchall()


# ---------------------------------------------------------------------------
# 1. Objective routing: one-off price_check vs watch.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "check the price of iPhone 17",
    "what is the price of iPhone 17",
    "how much does the iPhone 17 cost",
    "tell me the price of Samsung Galaxy Fit3",
])
def test_price_check_objective_routes_one_off(text):
    from app.objective import build_objective

    obj = build_objective(text)
    assert obj.primary_intent == "price_check"
    assert obj.entities.get("product")


@pytest.mark.parametrize("text,expected", [
    ("watch the price of iPhone 17", "monitor_product"),
    ("watch the price of iPhone 17 every 10 minutes", "monitor_product"),
    ("check the price of iPhone 17 and alert me below 50000", "monitor_product"),
])
def test_price_check_objective_never_claims_watch_turns(text, expected):
    from app.objective import build_objective

    obj = build_objective(text)
    assert obj.primary_intent != "price_check"
    assert obj.primary_intent == expected


def test_cadence_price_ask_is_not_one_off_but_still_becomes_a_watch():
    """A cadence phrase ("check the price ... every 10 minutes") must
    never be a one-off price_check — it becomes a watch. (SEE fix
    2026-12-04: the recurring-cadence monitor rule now labels it
    monitor_product deterministically, instead of the old
    simple_search label that relied on the legacy monitoring
    directive to re-route it to the watch handler.)
    """
    from app.continuous_monitoring_companion import is_continuous_monitoring_directive
    from app.objective import build_objective

    assert build_objective(
        "check the price of iPhone 17 every 10 minutes"
    ).primary_intent == "monitor_product"
    assert is_continuous_monitoring_directive(
        "check the price of iPhone 17 every 10 minutes"
    ) is True


def test_price_check_objective_with_pasted_url():
    from app.objective import build_objective

    obj = build_objective(
        "check the price of iPhone 17 on Flipkart "
        "https://www.flipkart.com/apple-iphone-17/p/abc123"
    )
    assert obj.primary_intent == "price_check"
    assert obj.target_url == "https://www.flipkart.com/apple-iphone-17/p/abc123"


def test_semantic_classifier_accepts_price_check():
    from app.objective import classify_semantic

    def fake_model(prompt: str) -> str:
        return json.dumps({
            "primary_intent": "price_check",
            "secondary_intents": [],
            "entities": {"product": "iPhone 17"},
            "references": [],
            "interval_seconds": None,
            "condition": None,
            "target_url": None,
            "missing": [],
        })

    obj = classify_semantic("check the price of iPhone 17", fake_model)
    assert obj is not None
    assert obj.primary_intent == "price_check"


# ---------------------------------------------------------------------------
# 2. One-off HTTP price read (FIXTURE server).
# ---------------------------------------------------------------------------

def test_read_price_once_fixture_price(fixture_server):
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/product")
    assert res["ok"] is True
    assert res["price"] == 129999.0
    assert res["currency"] == "INR"
    assert res["product_name"] == "Acme Phone X"
    assert res["source"] == "json-ld"


def test_read_price_once_no_price_field_is_honest_unavailable(fixture_server):
    from app.monitor_check import read_price_once

    res = read_price_once(fixture_server + "/noprice")
    assert res["ok"] is True
    assert res["price"] is None
    assert "no price field" in (res["reason"] or "")


# ---------------------------------------------------------------------------
# 3. handle_price_check: price (or honest unavailable), no side effects.
# ---------------------------------------------------------------------------

def test_handle_price_check_returns_price_no_watch_created(database, fixture_server):
    from app.continuous_monitoring_companion import handle_price_check

    answer = asyncio.run(handle_price_check(
        f"check the price of Acme Phone X on {fixture_server}/product",
        chat_id="chat-price-1", db_path=database,
    ))
    assert answer is not None
    assert "129999" in answer or "₹129,999" in answer
    assert "Acme Phone X" in answer
    assert "no watch was created" in answer
    assert _missions(database) == []
    assert _jobs(database) == []


def test_handle_price_check_no_price_field_answers_unavailable(database, fixture_server):
    from app.continuous_monitoring_companion import handle_price_check

    answer = asyncio.run(handle_price_check(
        f"what is the price of Field Notes on {fixture_server}/noprice",
        chat_id="chat-price-2", db_path=database,
    ))
    assert answer is not None
    assert "Price unavailable on 127.0.0.1" in answer
    assert "no price was guessed" in answer.lower()
    assert _missions(database) == []


def test_handle_price_check_no_url_returns_none(database):
    # No usable product page: the caller falls through to the browser
    # task, which searches now. A search-page URL is not a product page.
    from app.continuous_monitoring_companion import handle_price_check

    assert asyncio.run(handle_price_check(
        "check the price of iPhone 17", chat_id="chat-price-3", db_path=database,
    )) is None
    assert asyncio.run(handle_price_check(
        "check the price of iPhone 17 on "
        "https://www.flipkart.com/search?q=iphone+17",
        chat_id="chat-price-3", db_path=database,
    )) is None
    assert _missions(database) == []


# ---------------------------------------------------------------------------
# 4. Watch creation runs one immediate check and reports it.
# ---------------------------------------------------------------------------

def test_watch_creation_reply_includes_current_price(database, fixture_server):
    from app.continuous_monitoring_companion import (
        handle_continuous_monitoring_instruction,
    )

    reply = asyncio.run(handle_continuous_monitoring_instruction(
        f"Alert me when the Samsung Galaxy Fit3 on {fixture_server}/product "
        "falls below ₹150000",
        chat_id="chat-watch-1", db_path=database,
    ))
    assert "Current price:" in reply
    assert "watching from here" in reply
    assert "129999" in reply or "₹129,999" in reply
    rows = _missions(database)
    assert len(rows) == 1
    assert rows[0]["conversation_id"] == "chat-watch-1"


# ---------------------------------------------------------------------------
# 5. Stream A caller patch: jobs created from chat carry the chat id.
# ---------------------------------------------------------------------------

def test_handle_schedule_intent_stores_conversation_id(database):
    from app.agentLoop import _handle_schedule_intent

    answer = _handle_schedule_intent(
        {"instruction": "summarise the news",
         "schedule": {"kind": "every", "interval_minutes": 30}},
        allowed_domains=None, chat_id="chat-sched-1",
    )
    assert answer.startswith("Scheduled (")
    rows = _jobs(database)
    assert len(rows) == 1
    assert rows[0]["conversation_id"] == "chat-sched-1"


def test_create_reminder_job_stores_conversation_id(database):
    from app.agentLoop import _create_reminder_job

    record = SimpleNamespace(chat_id="chat-rem-1", allowed_domains=None, route=None)
    answer, ok = _create_reminder_job(record, {
        "what": "call mom",
        "time": {"kind": "daily", "utc_hhmm": "03:30", "label": "daily at 9:00 AM"},
    })
    assert ok is True
    assert "Reminder set" in answer
    rows = _jobs(database)
    assert len(rows) == 1
    assert rows[0]["conversation_id"] == "chat-rem-1"


def test_handle_schedule_instruction_stores_conversation_id(database):
    from app.continuous_monitoring_companion import _handle_schedule_instruction

    answer = asyncio.run(_handle_schedule_instruction(
        "summarise the news every 30 minutes",
        "chat-sched-2", history=[], db_path=database,
    ))
    assert "Scheduled job created" in answer
    rows = _jobs(database)
    assert len(rows) == 1
    assert rows[0]["conversation_id"] == "chat-sched-2"


# ---------------------------------------------------------------------------
# 6. Click helpers (pure functions).
# ---------------------------------------------------------------------------

def test_click_navigation_failed_unit():
    from app.agentLoop import _click_navigation_failed

    google = "https://www.google.com/search?q=leetcode"
    # Verify text says navigate, URL never changed -> failure naming the URL.
    assert _click_navigation_failed(
        {"type": "click", "verify": "navigated to LeetCode",
         "target": {"name": "LeetCode"}},
        {"ok": True, "observation": {"url": google}, "evidence": "clicked LeetCode"},
        google,
    ) is not None
    # Same click, but the browser did arrive on leetcode.com -> None.
    assert _click_navigation_failed(
        {"type": "click", "verify": "navigated to LeetCode",
         "target": {"name": "LeetCode"}},
        {"ok": True, "observation": {"url": "https://leetcode.com/problemset/"},
         "evidence": "navigated"},
        google,
    ) is None
    # A menu click with no navigation expectation -> None.
    assert _click_navigation_failed(
        {"type": "click", "verify": "opened the menu",
         "target": {"name": "Menu"}},
        {"ok": True, "observation": {"url": google}, "evidence": "clicked Menu"},
        google,
    ) is None
    # Target href to another host, no verify text at all -> failure.
    assert _click_navigation_failed(
        {"type": "click", "target": {"name": "LeetCode",
                                     "href": "https://leetcode.com/problemset/"}},
        {"ok": True, "observation": {"url": google}, "evidence": "clicked LeetCode"},
        google,
    ) is not None


def test_click_target_href_unit():
    from app.agentLoop import _click_target_href, _unwrap_redirect

    interactive = [
        {"targetId": "r1", "role": "link", "name": "LeetCode",
         "href": "https://leetcode.com/problemset/"},
        {"targetId": "b1", "role": "button", "name": "Search"},
    ]
    google = "https://www.google.com/search?q=leetcode"
    assert _click_target_href(
        {"type": "click", "target": {"targetId": "r1", "name": "LeetCode"}},
        interactive, google,
    ) == "https://leetcode.com/problemset/"
    # A button has no href: not a click-through.
    assert _click_target_href(
        {"type": "click", "target": {"targetId": "b1", "name": "Search"}},
        interactive, google,
    ) is None
    # A search-redirect href resolves to the real destination host.
    assert _unwrap_redirect(
        "https://www.google.com/url?q=https://leetcode.com/problemset/&sa=U",
        google,
    ) == "https://leetcode.com/problemset/"
    assert _click_target_href(
        {"type": "click", "target": {"targetId": "r2", "name": "LeetCode"}},
        [{"targetId": "r2", "role": "link", "name": "LeetCode",
          "href": "https://www.google.com/url?q=https://leetcode.com/problemset/&sa=U"}],
        google,
    ) == "https://leetcode.com/problemset/"


# ---------------------------------------------------------------------------
# 7. Loop behaviour via run_with_injection (FakeHub harness, FIXTURE obs).
# ---------------------------------------------------------------------------

class _FakeHub:
    def __init__(self, script):
        self.script = script
        self.executed: list[str] = []
        self.ext_online = True

    async def send_action(self, task_id, action, timeout_s=45.0):
        await asyncio.sleep(0.01)
        t = action["type"]
        self.executed.append(t)
        if t not in self.script:
            return {"ok": True}
        q = self.script[t]
        if not q:
            return {"ok": True}
        if len(q) > 1:
            return q.pop(0)
        return q[0]


_GOOGLE_OBS = {
    "tabId": 1,
    "url": "https://www.google.com/search?q=leetcode",
    "title": "leetcode - Google Search",
    "interactive": [
        {"targetId": "r1", "role": "link", "name": "LeetCode",
         "href": "https://leetcode.com/problemset/", "tag": "a",
         "visible": True, "enabled": True},
    ],
    "scroll": {},
    "dpr": 1,
}

_CLICK_LEETCODE = {
    "why": "open the LeetCode result",
    "action": {
        "type": "click", "risk": "write",
        "verify": "navigated to LeetCode", "timeoutMs": 1000,
        "target": {"targetId": "r1", "name": "LeetCode"},
    },
}


def test_loop_does_not_reexecute_identical_dead_click():
    """LeetCode shape, FIXTURE obs: click (no navigation), pause,
    SAME click — the duplicate must never reach the extension, and
    the task must stop as a loop instead of burning the budget."""
    hub = _FakeHub({"click": [{
        "ok": True,
        "observation": dict(_GOOGLE_OBS),
        "evidence": ("clicked LeetCode (click accepted; no navigation "
                     "detected; url: https://www.google.com/search?q=leetcode)"),
    }]})
    calls = {"n": 0}

    class Planner:
        def __call__(self, i, p, h):
            calls["n"] += 1
            if calls["n"] == 2:
                return {"goal": "wait a moment", "steps": [{
                    "why": "let the page settle",
                    "action": {"type": "wait", "risk": "read", "verify": "waited",
                               "timeoutMs": 100, "target": {}},
                }]}
            return {"goal": "open LeetCode", "steps": [dict(_CLICK_LEETCODE)]}

    state = asyncio.run(agentLoop.run_with_injection(
        hub, planner=Planner(),
        obs_factory=lambda: dict(_GOOGLE_OBS),
        instruction="open LeetCode",
    ))
    assert state["final"] == "budget_exceeded"
    assert "Loop detected" in state["summary"]
    assert hub.executed.count("click") == 1


def test_loop_denies_click_through_to_blocked_host():
    """leetcode.com outside the allow-list: the click is denied before
    execution (same gate as navigate) and never reaches the hub."""
    hub = _FakeHub({"click": [{"ok": True}]})
    state = asyncio.run(agentLoop.run_with_injection(
        hub,
        planner=lambda i, p, h: {"goal": "open LeetCode",
                                 "steps": [dict(_CLICK_LEETCODE)]},
        obs_factory=lambda: dict(_GOOGLE_OBS),
        instruction="open LeetCode",
        allowed_domains=["google.com"],
    ))
    assert state["final"] == "failed"
    assert "allow-list" in (state["summary"] or "")
    assert hub.executed == []


def test_loop_allows_click_through_to_allowed_host():
    """leetcode.com on the allow-list: the click executes, and the
    post-click check sees the arrival on leetcode.com."""
    leet_obs = dict(_GOOGLE_OBS)
    leet_obs = {**_GOOGLE_OBS,
                "url": "https://leetcode.com/problemset/",
                "title": "Problems - LeetCode",
                "interactive": []}
    hub = _FakeHub({"click": [{
        "ok": True,
        "observation": dict(leet_obs),
        "evidence": "navigated https://www.google.com/search?q=leetcode -> https://leetcode.com/problemset/",
    }]})
    state = asyncio.run(agentLoop.run_with_injection(
        hub,
        planner=lambda i, p, h: {"goal": "open LeetCode",
                                 "steps": [dict(_CLICK_LEETCODE)]},
        obs_factory=lambda: dict(_GOOGLE_OBS),
        instruction="open LeetCode",
        allowed_domains=["google.com", "leetcode.com"],
        max_steps=1,
    ))
    assert hub.executed.count("click") == 1
    # One step then the budget ends: the click itself was not failed.
    assert state["steps"] == 1
    assert not any(
        (h.get("error") or "") and "did not reach its target" in str(h.get("error"))
        for h in state["history"]
    )

# ---------------------------------------------------------------------------
# Stream F integration: memory fast path inside _run_task_impl
# (agentLoop.py, right after the greeting fast path). The patch file
# /tmp/streamF.patch was lost when /tmp was wiped; this integration
# re-implements its specified behaviour: recall_fast_path consult,
# site/topic/fresh-price/episode complete with via: agent_memory and
# 0 planner calls, price_stale is shown but NOT completed, procedure
# results are stashed into initial_memory["agent_memory_procedure"],
# any memory exception falls back to the normal loop.
# ---------------------------------------------------------------------------
_EXAMPLE_OBS = {
    "tabId": 1, "url": "https://example.com/", "title": "Example",
    "interactive": [
        {"targetId": "b1", "role": "button", "name": "Go", "tag": "button",
         "visible": True, "enabled": True,
         "bounds": {"x": 10, "y": 10, "width": 80, "height": 30}},
    ],
    "scroll": {}, "dpr": 1,
}


def _run_task_sync(instruction, tmp_path, monkeypatch, planner_fn,
                   recall_override=None):
    """Run one real _run_task_impl turn (temp DB, fake hub/planner).

    Mirrors the screenshot test in test_agentLoop.py. Returns
    (record, planner_calls)."""
    from app import agentLoop, db
    from app.agentLoop import real_hub, run_task
    from app.hub import TaskRecord

    temp_db = str(tmp_path / "mem.db")
    db.init_db(db_path=temp_db)
    old_init_db = db.init_db
    original_get_conn = db.get_connection
    db.init_db = lambda *args, **kwargs: None
    db.get_connection = lambda p=None: original_get_conn(temp_db)
    task_id = f"task-mem-{id(instruction) % 100000}"
    calls = {"n": 0}
    try:
        chat = db.create_chat(title="mem", db_path=temp_db)
        record = TaskRecord(
            task_id=task_id, instruction=instruction,
            state="created", chat_id=chat["id"],
        )
        real_hub.tasks[task_id] = record
        real_hub.extension_sockets.append(object())

        async def fake_send_action(tid, action, timeout_s=45.0):
            t = action["type"]
            if t == "init_session":
                return {"ok": True, "primaryTabId": 1}
            if t == "observe":
                return {"ok": True, "observation": dict(_EXAMPLE_OBS)}
            return {"ok": True}

        monkeypatch.setattr(real_hub, "send_action", fake_send_action)

        def counting_planner(instr, payload, history, working_memory=None):
            calls["n"] += 1
            return planner_fn(
                instr, payload, history, working_memory, calls["n"])

        monkeypatch.setattr(agentLoop, "_real_planner",
                            lambda record: counting_planner)
        if recall_override is not None:
            monkeypatch.setattr(
                "app.agent_memory.recall_fast_path", recall_override)
        asyncio.run(run_task(task_id))
        asyncio.run(asyncio.sleep(0.05))
        return record, calls["n"], temp_db, chat["id"]
    finally:
        db.get_connection = original_get_conn
        db.init_db = old_init_db
        real_hub.tasks.pop(task_id, None)
        real_hub.extension_sockets.clear()


def _done_planner(instr, payload, history, working_memory, n):
    return {"goal": "done", "steps": [], "answer": "done via planner"}


def test_price_check_end_to_end_returns_price_in_chat(tmp_path, monkeypatch, fixture_server):
    """FIXTURE: the full chat path for 'check the price of X' with a
    pasted product link — the record completes with the price in its
    message, no watch/job/artifact created, and NO 'didn't check the
    stores' note (the price was just read live from the page)."""
    record, _n, temp_db, _chat = _run_task_sync(
        f"check the price of Acme Phone X on {fixture_server}/product",
        tmp_path, monkeypatch, _done_planner)
    assert record.state == "completed"
    assert "129,999" in (record.message or "") or "129999" in (record.message or "")
    assert "no watch was created" in (record.message or "")
    assert "didn't check the stores" not in (record.message or "")
    assert _missions(temp_db) == []
    assert _jobs(temp_db) == []


def test_memory_fast_path_site_completes_with_zero_planner_calls(tmp_path, monkeypatch):
    """FIXTURE (seeded memory store): 'LeetCode' completes from memory
    — route via agent_memory, 0 planner calls, answer names the site."""
    # S5-F09: seed a tmp store and point the memory module at it, so
    # this test never reads ambient backend/data/agent_memory.json
    # (absent in a clean checkout, which used to fail it).
    from app import agent_memory

    store_path = tmp_path / "agent_memory.json"
    agent_memory.seed_store(store_path)
    monkeypatch.setattr(agent_memory, "default_store_path", lambda: store_path)
    record, n, _db, _chat = _run_task_sync(
        "LeetCode", tmp_path, monkeypatch, _done_planner)
    assert record.state == "completed"
    assert "leetcode.com" in (record.message or "")
    assert (record.route or {}).get("via") == "agent_memory"
    assert (record.route or {}).get("planner_calls") == 0
    assert n == 0


def test_memory_fast_path_topic_renders_diagram_artifact(tmp_path, monkeypatch):
    """Stream F gap (live 2026-12-03): 'explain recursion with a diagram'
    completed from memory with text only — the stored diagram spec was
    dropped on the floor. The fast path must render the diagram artifact
    and register it, like a research deliverable."""
    import shutil
    from pathlib import Path

    from app import agent_memory, db

    # S5-F09: seed a tmp store and point the memory module at it, so
    # this test never reads ambient backend/data/agent_memory.json
    # (absent in a clean checkout, which used to fail it).
    store_path = tmp_path / "agent_memory.json"
    agent_memory.seed_store(store_path)
    monkeypatch.setattr(agent_memory, "default_store_path", lambda: store_path)

    record, n, temp_db, chat_id = _run_task_sync(
        "explain recursion with a diagram", tmp_path, monkeypatch, _done_planner)
    assert record.state == "completed"
    assert (record.route or {}).get("via") == "agent_memory"
    assert n == 0
    assert "Diagram:" in (record.message or "")
    arts = db.list_conversation_artifacts(chat_id, db_path=temp_db)
    assert len(arts) == 1
    art = arts[0]
    assert art["file_format"] == "markdown"
    assert art["metadata"]["kind"] == "topic_diagram"
    assert art["metadata"]["served_from"] == "agent_memory"
    p = Path(art["filepath"])
    try:
        assert p.exists() and p.stat().st_size > 0
        text = p.read_text(errors="replace")
        assert "```mermaid" in text
        assert "factorial" in text
    finally:
        shutil.rmtree(p.parent, ignore_errors=True)


def test_memory_fast_path_price_turn_is_not_hijacked(tmp_path, monkeypatch):
    """A price question with no price episode must NOT complete from
    memory — it falls through to the (Stream B) price_check path.
    With the mock provider the conversational fallback then fails
    honestly; the point here is only that memory did not answer it."""
    record, _n, _db, _chat = _run_task_sync(
        "check the price of iPhone 17", tmp_path, monkeypatch,
        _done_planner)
    assert (record.route or {}).get("via") != "agent_memory"
    assert "leetcode.com" not in (record.message or "")


def _proc_recall(instruction, store=None, **kw):
    return {
        "kind": "procedure", "served_from": "agent_memory",
        "planner_calls": 0, "browser_calls": 0,
        "key": "open example and click Go", "site": "example.com",
        "steps": ["navigate to example.com", "click Go"],
        "params": [], "source": "verified_run", "confidence": 0.9,
        "answer": "head start",
    }


def test_memory_fast_path_procedure_stash_shape(monkeypatch):
    """Unit: a procedure result is stashed into initial_memory with
    the specified shape and does NOT complete the turn. (End to end
    the stash is written but has no consumer yet on the non-browser
    path — see the report gap; this test pins the write itself.)"""
    from app.agentLoop import _memory_fast_path

    monkeypatch.setattr("app.agent_memory.recall_fast_path", _proc_recall)
    mem: dict = {}
    record = SimpleNamespace(
        instruction="open example and click Go", route=None,
        steps_done=0, state="created", message="")
    done = asyncio.run(_memory_fast_path(record, mem, "chat-x", "task-x"))
    assert done is False
    assert mem.get("agent_memory_procedure") == {
        "key": "open example and click Go", "site": "example.com",
        "steps": ["navigate to example.com", "click Go"],
        "params": [], "source": "verified_run", "confidence": 0.9,
    }
    assert record.state == "created"


def test_memory_fast_path_procedure_does_not_complete_turn(tmp_path, monkeypatch):
    """Integration: a procedure recall on a non-browser turn never
    completes it from memory — the turn proceeds to the normal path
    (here the mock provider then fails honestly, as it does for any
    non-greeting chat turn)."""
    record, _n, _db, _chat = _run_task_sync(
        "LeetCode", tmp_path, monkeypatch, _done_planner,
        recall_override=_proc_recall)
    assert (record.route or {}).get("via") != "agent_memory"


def test_memory_fast_path_stale_price_unit(monkeypatch):
    """Unit: a stale price returns False (fall through) and the note
    is persisted to the chat, never served as the answer."""
    from app.agentLoop import _memory_fast_path

    persisted = []
    monkeypatch.setattr(
        "app.agentLoop._persist_agent_message",
        lambda chat_id, content, **kw: persisted.append((chat_id, content, kw.get("evidence"))))
    monkeypatch.setattr(
        "app.agent_memory.recall_fast_path",
        lambda instruction, store=None, **kw: {
            "kind": "price_stale", "served_from": "agent_memory",
            "planner_calls": 0, "browser_calls": 0,
            "item": "iPhone 17", "price": 79900.0, "currency": "INR",
            "url": "https://example.com/iphone17", "last_seen": "3h ago",
            "fresh": False, "fallback_to_live": True,
            "answer": "Last seen ₹79,900 for iPhone 17 at 3h ago — "
                      "that price is stale (>1h old) so it is NOT "
                      "current. Re-checking live…",
        })
    mem: dict = {}
    record = SimpleNamespace(
        instruction="check the price of iPhone 17", route=None,
        steps_done=0, state="created", message="")
    done = asyncio.run(_memory_fast_path(record, mem, "chat-x", "task-x"))
    assert done is False
    assert record.state == "created"
    assert record.message == ""
    assert len(persisted) == 1
    assert "stale" in persisted[0][1]
    assert persisted[0][2] == "agent_memory"


def test_memory_fast_path_helper_exception_falls_back(monkeypatch):
    """Unit: a memory failure returns False — the turn proceeds as if
    memory did not exist."""
    from app.agentLoop import _memory_fast_path

    monkeypatch.setattr(
        "app.agent_memory.recall_fast_path",
        lambda instruction, store=None, **kw: (_ for _ in ()).throw(
            RuntimeError("memory store unreadable")))
    mem: dict = {}
    record = SimpleNamespace(
        instruction="LeetCode", route=None,
        steps_done=0, state="created", message="")
    done = asyncio.run(_memory_fast_path(record, mem, "chat-x", "task-x"))
    assert done is False
    assert mem == {}
    assert record.state == "created"


def test_memory_fast_path_stale_price_is_shown_not_served(tmp_path, monkeypatch):
    """A stale price episode is persisted to the chat as a note and
    the turn falls through to the live check — never completed from
    the stale price."""
    from app import db as _dbmod

    def stale_recall(instruction, store=None, **kw):
        return {
            "kind": "price_stale", "served_from": "agent_memory",
            "planner_calls": 0, "browser_calls": 0,
            "item": "iPhone 17", "price": 79900.0, "currency": "INR",
            "url": "https://example.com/iphone17", "last_seen": "3h ago",
            "fresh": False, "fallback_to_live": True,
            "answer": "Last seen ₹79,900 for iPhone 17 at 3h ago — "
                      "that price is stale (>1h old) so it is NOT "
                      "current. Re-checking live…",
        }

    record, _n, temp_db, chat_id = _run_task_sync(
        "check the price of iPhone 17", tmp_path, monkeypatch,
        _done_planner, recall_override=stale_recall)
    assert (record.route or {}).get("via") != "agent_memory"
    assert record.state != "completed" or "79,900" not in (record.message or "")
    msgs = _dbmod.get_messages(chat_id, db_path=temp_db)
    assert any("stale" in (m.get("content") or "") for m in msgs), (
        f"stale note was not shown in chat: {msgs}")


def test_memory_fast_path_exception_falls_back_to_normal_loop(tmp_path, monkeypatch):
    """A memory failure must never kill the turn — the normal loop
    runs as if memory did not exist."""
    def boom(instruction, store=None, **kw):
        raise RuntimeError("memory store unreadable")

    record, n, _db, _chat = _run_task_sync(
        "open https://example.com/ and click the Go button",
        tmp_path, monkeypatch, _done_planner, recall_override=boom)
    assert n >= 1
    assert record.state == "completed"
