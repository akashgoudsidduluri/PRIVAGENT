"""Regression tests for navigation failure reporting and direct-visit research evidence.

Covers Issue 1 and Issue 2:
1. Failed navigation steps produce honest failure narratives and carry
   status="failed" / result_ok=False through progress callbacks so the step stream
   and task timeline never contradict each other.
2. Directly visited substantive non-search pages (e.g. GitHub repo and redirected
   /releases/tag/... pages) on tasks classified as RESEARCH are harvested into
   working_memory["research_knowledge_package"] even when working_memory["is_research"]
   was unset by simple_search / browser_task dispatch, and survive mid-task
   provider failover. Search-results pages and unvisited answers still fail honestly.
"""
from __future__ import annotations

import asyncio
from typing import Any

from app import agentLoop
from app.completion_verifier import verify_task_completion
from app.hub import TaskRecord
from app.step_narrator import generate_step_narrative


FASTAPI_INSTRUCTION = (
    "Open the official FastAPI GitHub repository. Find its latest release, "
    "release date, license and star count. Summarize the information and "
    "provide the source links."
)


class _DummyHub:
    def __init__(self, results_by_action: dict[str, list[dict[str, Any]]]) -> None:
        self._results = {k: list(v) for k, v in results_by_action.items()}

    async def send_action(self, task_id: str, action: dict[str, Any], timeout_s: float = 45.0) -> dict[str, Any]:
        atype = action.get("type", "")
        queue = self._results.get(atype) or []
        if queue:
            return queue.pop(0)
        return {"ok": False, "error": {"code": "UNEXPECTED", "message": f"unexpected {atype}", "recoverable": False}}


def test_failed_navigate_narrative_and_progress_status():
    """Issue 1: failed navigation never emits an 'opening ...' narrative and passes failed status."""
    narr = generate_step_narrative(
        step_num=1,
        action={"type": "navigate", "params": {"url": "https://en.wikipedia.org/wiki/2026_FIFA_World_Cup"}},
        result={"ok": False, "error": {"code": "TIMED_OUT", "message": "action exceeded 15000ms"}},
        instruction="Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries.",
    )
    assert "failed" in narr.lower()
    assert "action exceeded 15000ms" in narr
    assert "opening wikipedia" not in narr.lower()

    hub = _DummyHub({
        "navigate": [
            {
                "ok": False,
                "error": {"code": "TIMED_OUT", "message": "action exceeded 15000ms", "recoverable": False},
                "evidence": "action exceeded 15000ms",
            }
        ]
    })
    seen_progress: list[dict[str, Any]] = []

    def on_progress(step: int, msg: str, screenshot=None, observation=None, status=None, result_ok=None) -> None:
        seen_progress.append({"step": step, "msg": msg, "status": status, "result_ok": result_ok})

    def obs_factory() -> dict[str, Any]:
        return {
            "tabId": 1, "url": "https://www.google.com/", "title": "Google",
            "pageText": "", "interactive": [],
            "scroll": {"y": 0, "viewport": {"w": 1280, "h": 800}}, "dpr": 1,
        }

    def planner(instr, payload, history, working_memory=None):
        return {
            "goal": "Open Wikipedia",
            "steps": [
                {
                    "action": {
                        "type": "navigate",
                        "risk": "write",
                        "params": {"url": "https://en.wikipedia.org/wiki/2026_FIFA_World_Cup"},
                        "verify": "navigated to wikipedia",
                        "timeoutMs": 30000,
                    }
                }
            ],
        }

    state = asyncio.run(
        agentLoop.run_with_injection(
            hub,
            planner=planner,
            obs_factory=obs_factory,
            instruction="Open the Wikipedia page for the 2026 FIFA World Cup and tell me the host countries.",
            on_progress=on_progress,
            max_steps=3,
        )
    )
    assert state["final"] == "failed"
    step_events = [p for p in seen_progress if p.get("msg")]
    assert len(step_events) == 1
    assert step_events[0]["status"] == "failed"
    assert step_events[0]["result_ok"] is False
    assert "failed" in step_events[0]["msg"].lower()


def test_direct_visited_github_repo_and_redirect_harvests_research_evidence_across_failover():
    """Issue 2: directly visited repo + /releases/latest -> /releases/tag/0.165.1 survives failover and passes RESEARCH verification."""
    repo_obs = {
        "tabId": 1,
        "url": "https://github.com/fastapi/fastapi",
        "title": "GitHub - fastapi/fastapi: FastAPI framework, high performance, easy to learn",
        "pageText": (
            "fastapi/fastapi Public MIT license 105k stars 9.1k forks\n"
            "Releases 128 0.165.1 Latest Dec 3, 2026 + 127 releases\n"
            "FastAPI is a modern, fast web framework for building APIs with Python."
        ),
        "interactive": [],
        "scroll": {"y": 0, "viewport": {"w": 1280, "h": 800}},
        "dpr": 1,
    }
    release_obs = {
        "tabId": 1,
        "url": "https://github.com/fastapi/fastapi/releases/tag/0.165.1",
        "title": "Release 0.165.1 · fastapi/fastapi · GitHub",
        "pageText": (
            "0.165.1 Latest Dec 3, 2026 MIT License.\n"
            "FastAPI 0.165.1 was released on Dec 3, 2026 with dependency updates and docs fixes."
        ),
        "interactive": [],
        "scroll": {"y": 0, "viewport": {"w": 1280, "h": 800}},
        "dpr": 1,
    }
    hub = _DummyHub({
        "navigate": [
            {"ok": True, "observation": dict(repo_obs), "evidence": "https://github.com/fastapi/fastapi"},
            {"ok": True, "observation": dict(release_obs), "evidence": "https://github.com/fastapi/fastapi/releases/tag/0.165.1"},
        ]
    })

    # Simulate pre-navigation state on a neutral page before step 1
    current_obs = {
        "tabId": 1, "url": "https://example.com/", "title": "Start",
        "pageText": "", "interactive": [],
        "scroll": {"y": 0, "viewport": {"w": 1280, "h": 800}}, "dpr": 1,
    }
    calls = {"n": 0}

    def planner(instr, payload, history, working_memory=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "goal": "Open FastAPI repo",
                "steps": [{
                    "action": {
                        "type": "navigate", "risk": "write",
                        "params": {"url": "https://github.com/fastapi/fastapi"},
                        "verify": "repo opened", "timeoutMs": 30000,
                    }
                }],
            }
        if calls["n"] == 2:
            # Verify failover preservation doesn't disturb previously harvested repo source
            pkg = (working_memory or {}).get("research_knowledge_package") or {}
            assert pkg.get("sources"), "first visited official page must already be harvested before failover"
            return {
                "goal": "Open latest release",
                "steps": [{
                    "action": {
                        "type": "navigate", "risk": "write",
                        "params": {"url": "https://github.com/fastapi/fastapi/releases/latest"},
                        "verify": "latest release opened", "timeoutMs": 30000,
                    }
                }],
            }
        return {
            "goal": "Summarize FastAPI repository details",
            "steps": [],
            "answer": (
                "FastAPI latest release is 0.165.1 (Dec 3, 2026), MIT License, 105k stars. "
                "Sources: https://github.com/fastapi/fastapi and "
                "https://github.com/fastapi/fastapi/releases/tag/0.165.1"
            ),
        }

    # Note: initial_memory intentionally omits is_research=True (matches simple_search/NEW_BROWSER_TASK dispatch)
    state = asyncio.run(
        agentLoop.run_with_injection(
            hub,
            planner=planner,
            obs_factory=lambda: dict(current_obs),
            instruction=FASTAPI_INSTRUCTION,
            initial_memory={},
            max_steps=5,
        )
    )
    assert state["final"] == "completed"
    wm = state["working_memory"]
    pkg = wm.get("research_knowledge_package") or {}
    urls = {s.get("url") for s in (pkg.get("sources") or {}).values()}
    assert "https://github.com/fastapi/fastapi" in urls
    assert "https://github.com/fastapi/fastapi/releases/tag/0.165.1" in urls

    verified = verify_task_completion(
        instruction=FASTAPI_INSTRUCTION,
        candidate_state="completed",
        message=state["summary"],
        observation=state["last_obs"],
        working_memory=wm,
        history=state["history"],
    )
    assert verified.state == "completed"
    assert verified.is_verified is True


def test_direct_research_still_rejects_search_results_pages_and_anchors_short_line_pages():
    """Search result pages must still fail verification; short-line official DOMs anchor evidence cleanly."""
    wm: dict[str, Any] = {}
    ok_search = agentLoop._record_results_page_as_research_source(
        wm,
        "task-search",
        FASTAPI_INSTRUCTION,
        "https://www.google.com/search?q=fastapi+github",
        "fastapi github - Google Search",
        "Showing 1-10 of 500000 results for fastapi github",
    )
    assert ok_search is False
    v_search = verify_task_completion(
        instruction=FASTAPI_INSTRUCTION,
        candidate_state="completed",
        message="FastAPI release 0.165.1",
        working_memory=wm,
        history=[],
    )
    assert v_search.state == "failed"
    assert "No substantive research sources were examined" in v_search.message

    # Short badge lines (<30 chars per line) on an official page should still produce an EvidenceItem
    wm_short: dict[str, Any] = {}
    ok_short = agentLoop._record_results_page_as_research_source(
        wm_short,
        "task-short",
        FASTAPI_INSTRUCTION,
        "https://github.com/fastapi/fastapi/releases/tag/0.165.1",
        "Release 0.165.1 · fastapi/fastapi",
        "v0.165.1\nLatest\nDec 3, 2026\nMIT license\n105k stars\nfast web framework",
    )
    assert ok_short is True
    pkg = wm_short["research_knowledge_package"]
    assert pkg["sources"]
    assert pkg["evidence"]
    v_ok = verify_task_completion(
        instruction=FASTAPI_INSTRUCTION,
        candidate_state="completed",
        message="Latest release 0.165.1 (Dec 3, 2026), MIT license, 105k stars.",
        working_memory=wm_short,
        history=[],
    )
    assert v_ok.state == "completed"
    assert v_ok.is_verified is True
