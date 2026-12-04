"""Verifier honesty and execution-history regression tests.

Covers two Phase-1 correctness fixes:

1. Every early-return path of the agent loop carries the execution history,
   so downstream verification and checkpoint restore always have evidence.
2. The completion verifier never launders an execution failure into a
   successful completion.
"""
from __future__ import annotations

import ast
import os
import re

from app.completion_verifier import (
    is_execution_failure,
    verify_task_completion,
)


# ---------------------------------------------------------------------------
# Part 1: every return statement in agentLoop._run_loop carries "history"
# ---------------------------------------------------------------------------

def _run_loop_returns_with_history() -> list[tuple[int, str]]:
    """Parse agentLoop.py and report _run_loop returns lacking a history key."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "app",
        "agentLoop.py",
    )
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    tree = ast.parse(source)

    loop_fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_loop":
            loop_fn = node
            break
    assert loop_fn is not None, "_run_loop not found in agentLoop.py"

    bad: list[tuple[int, str]] = []
    # Only returns that lexically belong to _run_loop itself — nested helper
    # functions (progress, metrics) defined inside it legitimately return
    # non-dict values and are excluded.
    loop_start = loop_fn.lineno
    loop_end = loop_fn.end_lineno

    class _ReturnVisitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.func_depth = 0

        def _visit_children(self, node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    self.func_depth += 1
                    self.visit(child)
                    self.func_depth -= 1
                else:
                    self.visit(child)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._visit_children(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._visit_children(node)

        def visit_Lambda(self, node: ast.Lambda) -> None:
            self._visit_children(node)

        def visit_Return(self, node: ast.Return) -> None:
            if self.func_depth == 0:
                if not isinstance(node.value, ast.Dict):
                    bad.append((node.lineno, "non-dict return"))
                    return
                keys = []
                for k in node.value.keys:
                    if isinstance(k, ast.Constant):
                        keys.append(k.value)
                if "history" not in keys:
                    bad.append((node.lineno, source.splitlines()[node.lineno - 1].strip()))

    visitor = _ReturnVisitor()
    visitor.visit(loop_fn)
    assert loop_start > 0 and loop_end > loop_start  # sanity: function located
    return bad


def test_every_run_loop_return_path_includes_history():
    missing = _run_loop_returns_with_history()
    assert not missing, (
        "agentLoop._run_loop return paths without 'history' key: "
        + ", ".join(f"line {ln}: {txt}" for ln, txt in missing)
    )


# ---------------------------------------------------------------------------
# Part 2: verifier never upgrades failure to completed
# ---------------------------------------------------------------------------

def test_execution_failure_detector():
    assert is_execution_failure("Planner unavailable: quota exhausted")
    assert is_execution_failure("Planner timed out after 20s")
    assert is_execution_failure("Loop detected: action 'click' repeated")
    assert is_execution_failure("non-recoverable error: CDP connection lost")
    assert is_execution_failure("privacy violation — payload not sent")
    assert is_execution_failure("Error: something went wrong")
    assert is_execution_failure("SESSION_INIT_FAILED: no tab")
    assert is_execution_failure("TASK_TIMEOUT: step budget exhausted")
    assert not is_execution_failure("Found the product at ₹24,999 on Amazon")
    assert not is_execution_failure("")
    assert not is_execution_failure("Task completed with all three laptops compared.")


def test_loop_detect_is_failed_not_completed():
    res = verify_task_completion(
        instruction="find a laptop on amazon",
        candidate_state="failed",
        message="Loop detected: action 'click' repeated on identical page state with zero effect.",
    )
    assert res.state == "failed"
    assert res.is_verified is False


def test_non_recoverable_error_is_failed_not_completed():
    res = verify_task_completion(
        instruction="open google",
        candidate_state="failed",
        message="non-recoverable error: SESSION_INIT_FAILED",
    )
    assert res.state == "failed"


def test_planner_failure_keeps_original_message():
    original = "Planner timed out: model provider did not respond within 20s deadline (step 3 state preserved)."
    res = verify_task_completion(
        instruction="compare prices",
        candidate_state="failed",
        message=original,
    )
    assert res.state == "failed"
    # The underlying error must survive, not be masked by a research-incomplete rewrite
    assert "Planner timed out" in res.message


def test_conversational_failure_stays_failed():
    res = verify_task_completion(
        instruction="explain transformers",
        candidate_state="failed",
        message="Task failed: no response path available.",
    )
    assert res.state == "failed"
    assert res.is_verified is False


def test_conversation_candidate_state_preserved():
    res = verify_task_completion(
        instruction="hi there",
        candidate_state="failed",
        message="greeting queued",
    )
    # A failed candidate must never be rewritten to completed by the fallback.
    assert res.state == "failed"


def test_genuine_conversational_still_completes():
    res = verify_task_completion(
        instruction="explain what a transformer is",
        candidate_state="completed",
        message="A transformer is a neural architecture based on attention.",
    )
    assert res.state == "completed"
    assert res.is_verified is True


def test_budget_exceeded_marker_is_failed():
    res = verify_task_completion(
        instruction="find a laptop",
        candidate_state="completed",
        message="budget_exceeded before any result was found",
    )
    assert res.state == "failed"
    assert res.is_verified is False


# ---------------------------------------------------------------------------
# Fix 3 (live failure 2026-11-18 02:07 IST): a bare continuation after a
# failed mission with an outstanding deliverable is failed, never completed
# ---------------------------------------------------------------------------

_FAILED_HUNT_HISTORY = [
    {
        "role": "user",
        "content": "Compare the Logitech MX Master 3S price across Amazon.in, Flipkart and Croma and give the comparison in a xcel",
    },
    {
        "role": "assistant",
        "content": "Planner unavailable: Planner call failed: [Errno 11002] getaddrinfo failed (step 1 state preserved).",
    },
]

_FAILED_HUNT_MEMORY = {
    "conversation_history": _FAILED_HUNT_HISTORY,
    "requested_format": "xlsx",
    "deliverable_type": "spreadsheet",
}

_DIAGNOSIS_ANSWER = (
    "My browser automation can't resolve amazon.in, flipkart.com or "
    "croma.com, so I couldn't compare the prices."
)


def test_bare_continuation_after_failed_mission_cannot_complete():
    res = verify_task_completion(
        instruction="yeah",
        candidate_state="completed",
        message=_DIAGNOSIS_ANSWER,
        working_memory=_FAILED_HUNT_MEMORY,
    )
    assert res.state == "failed"
    assert res.is_verified is False
    assert "still outstanding" in res.message


def test_bare_continuation_after_success_still_completes():
    memory = {
        "conversation_history": [
            {"role": "user", "content": "compare the MX Master 3S price"},
            {"role": "assistant", "content": "Deliverable Ready: comparison spreadsheet with Amazon.in ₹8,999, Flipkart ₹8,999, Croma ₹9,499."},
        ],
        "requested_format": "xlsx",
    }
    res = verify_task_completion(
        instruction="yeah",
        candidate_state="completed",
        message="Happy to help — the spreadsheet is in the chat.",
        working_memory=memory,
    )
    assert res.state == "completed"


def test_real_question_after_failure_still_completes():
    # "Why did it fail?" asks for an explanation; the explanation is
    # that turn's deliverable, so it may complete even though the
    # hunt's Excel is still outstanding.
    res = verify_task_completion(
        instruction="why did it fail?",
        candidate_state="completed",
        message="The planner call failed on a transient DNS error before any browsing started.",
        working_memory=_FAILED_HUNT_MEMORY,
    )
    assert res.state == "completed"


def test_bare_continuation_without_outstanding_deliverable_completes():
    memory = {"conversation_history": _FAILED_HUNT_HISTORY}
    res = verify_task_completion(
        instruction="yeah",
        candidate_state="completed",
        message="Understood.",
        working_memory=memory,
    )
    assert res.state == "completed"


def test_bare_continuation_with_deliverable_announced_completes():
    res = verify_task_completion(
        instruction="yeah",
        candidate_state="completed",
        message="Deliverable Ready: the comparison spreadsheet is attached.",
        working_memory=_FAILED_HUNT_MEMORY,
    )
    assert res.state == "completed"


def test_verifier_does_not_flag_companion_instruction_as_research():
    """The combined email+calendar test got a "Research incomplete: No
    substantive research sources were examined" prefix on the email
    mission confirmation. classify_instruction_type labelled the
    instruction RESEARCH because it contains "find" ("find the
    Microsoft interview invitation"), and Rule 6 then demanded research
    sources from a mission setup that never asked for research.
    Companion-routed instructions are CONVERSATIONAL for verification:
    their handlers either do the thing or say honestly they cannot."""
    from app.completion_verifier import (
        classify_instruction_type,
        verify_task_completion,
    )

    instr = (
        "Monitor my email using demo sandbox, find the Microsoft interview "
        "invitation, and create a Google Calendar event for it tomorrow at "
        "10am with a reminder 3 days before."
    )
    assert classify_instruction_type(instr) == "CONVERSATIONAL"
    res = verify_task_completion(
        instruction=instr,
        candidate_state="completed",
        message="### 📬 Autonomous Email Intelligence Mission Configured\n\nMonitoring is active.",
        observation=None,
        working_memory={},
    )
    assert res.state == "completed"
    assert "Research incomplete" not in res.message
    # Stream D: a one-off price ask is now a price_check, not research
    # (completion_verifier carve-out mirrors the agent loop's
    # objective routing) — "Find the price of X" is answered by the
    # deterministic price read, so Rule 6 must not demand research
    # sources from it. The old assertion pinning it as RESEARCH
    # predates Stream B's price_check and is superseded.
    assert classify_instruction_type("Find the price of the MX Master 3S on Flipkart.") == "CONVERSATIONAL"
    res_price = verify_task_completion(
        instruction="Find the price of the MX Master 3S on Flipkart.",
        candidate_state="completed",
        message="MX Master 3S is ₹7,995 on Flipkart.",
        observation=None,
        working_memory={},
    )
    assert res_price.state == "completed"
    assert "Research incomplete" not in res_price.message
    # Real research is still RESEARCH: a multi-source ask with a
    # deliverable is not a one-off price read.
    assert classify_instruction_type(
        "Find the best wireless mouse under 8000 and write a detailed report with sources."
    ) == "RESEARCH"
    assert classify_instruction_type("Create a calendar event tomorrow at 10am for SIH review.") == "CONVERSATIONAL"


# ---------------------------------------------------------------------------
# Phase 2.4 (S3-F4): fact questions need a source or an unverified label
# ---------------------------------------------------------------------------

_FACT_Q = "What is new in TypeScript 5.6 compared with 5.5, and where is it documented?"


def test_fact_question_without_source_gets_unverified_label():
    """A fact-shaped answer with no retrieved source is NOT blessed as
    verified: the message carries the explicit unverified label and
    is_verified is False, while the state stays completed (an answer
    was produced)."""
    res = verify_task_completion(
        instruction=_FACT_Q,
        candidate_state="completed",
        message="TypeScript 5.6 adds new syntax features and performance improvements.",
    )
    assert res.state == "completed"
    assert res.is_verified is False
    assert "Answered from model knowledge, unverified" in res.message
    assert "no source was retrieved" in res.message


def test_fact_question_with_cited_url_still_blessed():
    """The same fact question with a source URL cited in the answer
    passes through the fallback exactly as before."""
    res = verify_task_completion(
        instruction=_FACT_Q,
        candidate_state="completed",
        message="TypeScript 5.6 adds new syntax features. See https://www.typescriptlang.org/docs/ for details.",
    )
    assert res.state == "completed"
    assert res.is_verified is True
    assert "unverified" not in res.message.lower()


def test_fact_question_with_sources_in_memory_still_blessed():
    """Sources recorded in working memory also count as retrieved."""
    res = verify_task_completion(
        instruction=_FACT_Q,
        candidate_state="completed",
        message="TypeScript 5.6 adds new syntax features.",
        working_memory={"sources": {"src_1": {"url": "https://www.typescriptlang.org/docs/"}}},
    )
    assert res.state == "completed"
    assert res.is_verified is True


def test_non_fact_conversational_turn_unaffected():
    """A non-fact conversational turn (explanation) is untouched by
    the 2.4 scope: still completed and verified, with no label."""
    res = verify_task_completion(
        instruction="Explain recursion.",
        candidate_state="completed",
        message="Recursion is when a function calls itself.",
    )
    assert res.state == "completed"
    assert res.is_verified is True
    assert "unverified" not in res.message.lower()


def test_fact_question_already_labelled_is_not_double_labelled():
    """An answer that already carries the unverified label keeps it
    exactly once and stays is_verified False."""
    res = verify_task_completion(
        instruction=_FACT_Q,
        candidate_state="completed",
        message="TypeScript 5.6 adds X. (Answered from model knowledge, unverified.)",
    )
    assert res.is_verified is False
    assert res.message.count("unverified") == 1
