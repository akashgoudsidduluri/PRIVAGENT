# Stream 4 (B4/B5/M2/M1/M7) — `agentLoop.py` patch spec

**Status:** spec only. `backend/app/agentLoop.py` was NOT edited (owned by
another stream). Apply these four patches at integration, in order, then
run `tests/test_b4_b5_semantic_research.py` + `tests/test_stream_d_unseen_tasks.py`
+ `tests/test_agent_memory.py` + `tests/test_fixC_navigator_routing.py`.

**Why each patch exists (evidence):**
- The primary T2 path already works without any `agentLoop.py` change:
  `build_objective` → research/semantic → `resolve_dispatch` →
  `RESEARCH_TASK` → the `6955` intercept runs `_run_http_research_path`.
  Verified in-process (unit): `classify_intent(T2)` = `RESEARCH_TASK`,
  `resolve_dispatch` effective intent `RESEARCH_TASK`.
- Patch 1 is a **backstop** for the case where dispatch fell back (objective
  missing at dispatch) but the branch re-resolution says research.
- Patch 2 is the **conversational-sink honesty** rule (B5/M2): the sink has
  no retrieval and no sources, so it must say "I don't know / unverified"
  for current-fact questions instead of inventing an answer.
- Patch 3 is **M1**: the "Re-checking live…" line must only be emitted by
  the branch that actually starts a live price check. The memory note itself
  is already fixed in `agent_memory.py` (it no longer promises a re-check).
- Patch 4 wires the **B4 clarification question** (`Objective.clarification_question`,
  set by the feature layer in `objective.py`) into the existing ask-user gate.

All line numbers are from `backend/app/agentLoop.py` at local main
(6 commits ahead of origin `90dcfa8`, 2026-12-03).

---

## Patch 1 — Research intercept in the NON_BROWSER chain (B5/M2)

**Location:** the `if/elif/else` chain that starts with the browser-action
branch, just before the conversational sink's `else:` (sink comment:
"No browser action, capability question, or memory note settled this turn").

**Old code:**
```python
            if _branch_objective is not None and _branch_objective.primary_intent == "browser_action":
                _browser_task_brief = _describe_task_from_objective(_branch_objective)
            elif is_capability_query(record.instruction):
                answer = format_capability_overview()
            else:
                # No browser action, capability question, or memory
                # note settled this turn: answer from the model.
```

**New code** (insert the `elif` between the capability branch and the `else:`):
```python
            if _branch_objective is not None and _branch_objective.primary_intent == "browser_action":
                _browser_task_brief = _describe_task_from_objective(_branch_objective)
            elif is_capability_query(record.instruction):
                answer = format_capability_overview()
            elif (
                _branch_objective is not None
                and _branch_objective.primary_intent == "research"
            ):
                # Stream 4 (B5/M2): a research objective that reached
                # the NON_BROWSER chain (dispatch fell back while the
                # branch re-resolution says research, or the objective
                # was missing at dispatch) must still run the HTTP
                # research pipeline with real retrieved sources —
                # never the model sink below, which answers from
                # knowledge with no sources. The helper settles the
                # record itself when it succeeds (completed with the
                # sourced answer) or when the pipeline fails honestly.
                if await _run_http_research_path(
                    task_id, record, classification, initial_memory, chat_id
                ):
                    return
                # Pipeline short of evidence AND the extension is
                # connected: the helper returns False so the browser
                # loop gets its chance — but this chain cannot reach
                # the browser loop, so say so honestly instead of
                # letting the sink below invent an answer.
                answer = (
                    "I couldn't gather enough sources to answer that "
                    "from retrieved pages, so I don't have a verified "
                    "answer — nothing was invented. Please try again, "
                    "or rephrase the question."
                )
            else:
                # No browser action, capability question, or memory
                # note settled this turn: answer from the model.
```

**Control-flow safety (verified by reading the code):** the post-chain
completion code (~6805+) runs `verify_task_completion(...)` on `answer` and
completes/persists it; there is no forced sink fallback after the chain.
An `elif` that sets `answer` (or returns when the helper settles) is safe.
`classification` here is the `IntentClassification` from `classify_intent`
(it carries `.research_topic`, `.requested_format`, `.deliverable_type`);
`_run_http_research_path` tolerates a missing topic (falls back to
`initial_memory["research_topic"]`).

---

## Patch 2 — Source honesty in the conversational sink (B5/M2)

**Location:** the sink's system-prompt assembly, immediately after the
live-capability line is appended (the line reading
`sys_prompt = (sys_prompt + "\n\n" + _live) if sys_prompt else (_SYS_CAP + "\n\n" + _live)`).

**Old code:**
```python
                _live = _live_line(bool(getattr(real_hub, "extension_sockets", None)))
                sys_prompt = (sys_prompt + "\n\n" + _live) if sys_prompt else (_SYS_CAP + "\n\n" + _live)
```

**New code** (append after the line above):
```python
                _live = _live_line(bool(getattr(real_hub, "extension_sockets", None)))
                sys_prompt = (sys_prompt + "\n\n" + _live) if sys_prompt else (_SYS_CAP + "\n\n" + _live)
                # Stream 4 (B5/M2): the sink has no retrieval and no
                # sources. A fact-shaped question that still lands
                # here must be answered "I don't know / unverified",
                # never from memory as if verified — and never with
                # an invented citation, URL, version number or date.
                sys_prompt += (
                    "\n\n<source-honesty>\nYou have no retrieved sources for this "
                    "answer. If the question asks about a current or externally "
                    "verifiable fact (a version, a date, a recent event, a "
                    "comparison, or anything you would need to look up), say "
                    "\"I don't know — I have no source for that\" instead of "
                    "answering from memory, and offer to research it. Never "
                    "invent a citation, a URL, a version number, or a date.\n"
                    "</source-honesty>"
                )
```

---

## Patch 3 — "Re-checking live…" only from the branch that starts a live check (M1)

Two parts. Part (a) records that a stale-price note was shown; part (b)
emits the line only when that flag is set.

### 3a — `_memory_fast_path`, price_stale branch

**Old code:**
```python
    if _mem_kind == "price_stale":
        # Shown, not completed: the user sees the last-seen price
        # and that it is stale, then the live check below answers
        # with a current price.
        if chat_id:
            try:
                _persist_agent_message(
                    chat_id, _mem_result.get("answer") or "",
                    evidence="agent_memory", task_id=task_id,
                )
            except Exception:
                pass
        return False
```

**New code** (one line before `return False`):
```python
    if _mem_kind == "price_stale":
        # Shown, not completed: the user sees the last-seen price
        # and that it is stale, then the live check below answers
        # with a current price.
        if chat_id:
            try:
                _persist_agent_message(
                    chat_id, _mem_result.get("answer") or "",
                    evidence="agent_memory", task_id=task_id,
                )
            except Exception:
                pass
        # Stream 4 (M1): record that a stale-price note was shown,
        # so the live-check branch below — and only that branch —
        # may say "Re-checking live…".
        initial_memory["stale_price_noted"] = True
        return False
```

### 3b — Price branch (placed FIRST in the NON_BROWSER chain)

**Old code:**
```python
            _price_answer: Optional[str] = None
            if (
                _branch_objective is not None
                and _branch_objective.primary_intent == "price_check"
            ):
                from .continuous_monitoring_companion import handle_price_check

                _price_answer = await handle_price_check(
                    record.instruction,
                    chat_id=chat_id,
                    history=initial_memory.get("conversation_history", []),
                    objective=_branch_objective.to_dict(),
                )
```

**New code** (guarded progress line before the `handle_price_check` call):
```python
            _price_answer: Optional[str] = None
            if (
                _branch_objective is not None
                and _branch_objective.primary_intent == "price_check"
            ):
                from .continuous_monitoring_companion import handle_price_check

                if initial_memory.get("stale_price_noted"):
                    # Stream 4 (M1): the "Re-checking live…" line is
                    # emitted ONLY here — the branch that actually
                    # starts a live price check — never by the memory
                    # note (the stale note in agent_memory.py no
                    # longer promises one).
                    record.message = "Re-checking live…"
                    await real_hub.broadcast_progress(record)
                _price_answer = await handle_price_check(
                    record.instruction,
                    chat_id=chat_id,
                    history=initial_memory.get("conversation_history", []),
                    objective=_branch_objective.to_dict(),
                )
```

`record.message = ...` + `broadcast_progress(record)` is the established
progress pattern in this function (cf. the "Starting agent loop..." line
and the research branch's "Researching over HTTP — discovering sources…").

---

## Patch 4 — Use the feature layer's clarification question in the ask gate (B4)

**Location:** the `if _dispatch.await_input:` block (~5636), where
`_clarify_q` is built from the raw instruction.

**Old code:**
```python
        _clarify_q = (
            f"I couldn't work out what you meant by {record.instruction!r} — "
            "the automatic check didn't return a clear answer. "
            "What should I do with it?"
        )
```

**New code:**
```python
        _clarify_q = (
            getattr(classification.objective, "clarification_question", None)
            or (
                f"I couldn't work out what you meant by {record.instruction!r} — "
                "the automatic check didn't return a clear answer. "
                "What should I do with it?"
            )
        )
```

`IntentClassification.objective` is `Optional[Any]` (see `intent_router.py`:
"the structured objective for this instruction (None when the objective
builder failed)"), so `getattr(..., None)` is safe when the objective is
missing. `clarification_question` is set on the fallback objective by
`objective.py` when the feature layer produced one for a 0-family ambiguous
input (e.g. pronoun-only "check it" → "Which one do you mean — could you
name the product, page or topic?"). When no clarification question exists,
the existing generic question is unchanged.
