"""Normalize stored chat history into provider-safe message roles.

The database stores assistant turns with the local role name ``agent``. That is
not a valid OpenAI chat role, so forwarding it verbatim made every follow-up
conversational turn fail with HTTP 400 once a prior answer existed. Keep the
mapping in one place so every OpenAI-compatible provider behaves the same.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_ROLE_MAP = {
    "user": "user",
    "assistant": "assistant",
    "agent": "assistant",
}


def normalize_history(history: list[dict[str, Any]] | None, limit: int = 6,
                      max_chars: int = 4000) -> list[dict[str, str]]:
    """Return the last ``limit`` usable turns with valid provider roles.

    Non-message entries, empty content, and unknown roles (for example a
    ``system`` or ``tool`` row that must not be replayed from untrusted chat
    storage) are dropped.

    2.14: the returned turns also fit ``max_chars`` total characters —
    oldest turns drop first, and a single overlong turn is
    middle-truncated with a marker instead of being dropped outright.
    Every drop/truncation is logged.
    """
    messages: list[dict[str, str]] = []
    for item in (history or [])[-max(0, limit):]:
        if not isinstance(item, dict):
            continue
        role = _ROLE_MAP.get(str(item.get("role") or "").strip().lower())
        content = item.get("content")
        if role is None or not isinstance(content, str) or not content.strip():
            continue
        messages.append({"role": role, "content": content})
    if max_chars <= 0:
        if messages:
            logger.warning("normalize_history: max_chars=%d drops %d turns", max_chars, len(messages))
        return []
    total = sum(len(m["content"]) for m in messages)
    if total <= max_chars:
        return messages
    while len(messages) > 1 and sum(len(m["content"]) for m in messages) > max_chars:
        dropped = messages.pop(0)
        logger.warning(
            "normalize_history: dropped oldest %s turn (%d chars) to fit %d-char budget",
            dropped["role"], len(dropped["content"]), max_chars,
        )
    if messages and len(messages[0]["content"]) > max_chars:
        content = messages[0]["content"]
        marker = "\n[...truncated...]\n"
        keep = max(0, max_chars - len(marker))
        head = keep // 2
        tail = keep - head
        truncated = content[:head] + marker + (content[-tail:] if tail else "")
        logger.warning(
            "normalize_history: middle-truncated a %s turn from %d to %d chars",
            messages[0]["role"], len(content), len(truncated),
        )
        messages[0] = {"role": messages[0]["role"], "content": truncated}
    return messages
