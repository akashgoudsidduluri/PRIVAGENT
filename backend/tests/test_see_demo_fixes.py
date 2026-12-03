"""SEE demo fixes (2026-12-04, laptop execution): regression tests.

Issue 1 — monitoring crashed on Windows with "Invalid format string":
``strftime("%-I")`` / ``strftime("%-d")`` are Linux-only directives and
raise ValueError on Windows. The monitoring/alert display path formats
every timestamp through them, so a watch died with 0 steps executed.

Issue 2 — day-part recurring asks ("every morning at 9") were not
recognised as recurring anywhere, so a scheduled task became a
one-off browser/search turn and a daily price ask became a one-off
price check instead of a watch.
"""
from __future__ import annotations

import re
from pathlib import Path

from app.intent_router import detect_schedule_intent
from app.monitoring_scheduler import format_ist, format_ist_short
from app.objective import build_objective

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def test_format_ist_matches_linux_output():
    # 2026-11-27 09:00 UTC == 14:30 IST.
    assert format_ist(1795770000) == "Fri 27 Nov 2026, 2:30 PM IST"
    assert format_ist_short(1795770000) == "27 Nov 2026, 2:30 PM IST"
    assert format_ist(None) is None
    assert format_ist_short(None) is None
    # Midnight/noon edge: 12-hour hour must never be 0 or 00.
    assert format_ist(1795717800).endswith("12:00 AM IST")  # 2026-11-27 00:00 IST
    assert format_ist(1795762800).endswith("12:30 PM IST")  # 2026-11-27 12:30 IST
    assert " 0:" not in format_ist(1795770000)


def test_no_windows_invalid_strftime_directives():
    """No strftime format in the backend may use %- or %# directives."""
    bad = []
    for path in APP_DIR.rglob("*.py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "strftime" in line and re.search(r"%[#\-][A-Za-z]", line):
                bad.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not bad, "Windows-invalid strftime directives remain:\n" + "\n".join(bad)


def test_daypart_schedule_python_org_prompt():
    out = detect_schedule_intent(
        "Every morning at 9 AM IST, check the title of https://www.python.org and save the result."
    )
    assert out is not None, "day-part schedule was not detected"
    assert out["intent"] == "create_schedule"
    assert out["schedule"]["kind"] == "daily"
    assert out["schedule"]["time_ist"] == "09:00"
    assert out["schedule"]["time_utc"] == "03:30"
    assert "python.org" in out["instruction"]
    assert "morning" not in out["instruction"].lower()


def test_daypart_schedule_variations():
    cases = [
        ("summarise the news every morning at 7", "07:00", "01:30"),
        ("each morning at 8:30 check the headlines", "08:30", "03:00"),
        ("check the site every evening at 7", "19:00", "13:30"),
        ("every night at 10 pm, check the score", "22:00", "16:30"),
        ("send me the weather every afternoon", "15:00", "09:30"),
        ("every morning, check the inbox summary", "09:00", "03:30"),
    ]
    for text, ist, utc in cases:
        out = detect_schedule_intent(text)
        assert out is not None, f"no schedule detected: {text!r}"
        assert out["schedule"]["kind"] == "daily", text
        assert out["schedule"]["time_ist"] == ist, text
        assert out["schedule"]["time_utc"] == utc, text


def test_onida_daily_price_is_a_monitor_not_a_price_check():
    obj = build_objective("check the Onida AC price every morning at 9")
    assert obj.primary_intent == "monitor_product", obj.primary_intent


def test_daily_price_monitor_variations():
    for text in [
        "check the iPhone price every evening at 6",
        "check the price of the Logitech mouse every day at 9",
        "check the Onida AC price each morning at 9 AM",
    ]:
        obj = build_objective(text)
        assert obj.primary_intent == "monitor_product", (text, obj.primary_intent)


def test_python_org_prompt_is_not_a_browser_task():
    obj = build_objective(
        "Every morning at 9 AM IST, check the title of https://www.python.org and save the result."
    )
    assert obj.primary_intent != "browser_task", obj.primary_intent
    # The creation path is detect_schedule_intent (agentLoop pre-chain),
    # which must fire for this prompt.
    assert detect_schedule_intent(
        "Every morning at 9 AM IST, check the title of https://www.python.org and save the result."
    ) is not None
