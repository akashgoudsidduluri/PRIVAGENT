"""D1 (2026-12-03): below_price dedup must key on the PRICE, not the
whole page text.

Live Flipkart run (UI Run 2): a below-₹9500 watch on the MX Master 3S
(₹8,999) fired at 17:03:05 and fired AGAIN at 17:04:15 with the same
price — the page text wobbled between ticks, the full-state digest
changed, and the 60 s cooldown had lapsed. below_price is a state:
should_alert stays True while the price sits under the threshold, so
a full-state digest can never dedup it on a real retailer page.

The fix (change_detector.evaluate_observation): the below_price alert
hash is (condition, threshold, price). Same price + wobbled text stays
silent; a further drop alerts once more; leaving and re-entering the
state alerts again. The pre-existing
test_below_price_fires_on_first_run_and_dedups pins the further-drop
re-fire, so this file pins the wobble silence.
"""
import json
import time
import uuid

import pytest

from app import db
from app.change_detector import evaluate_observation


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = str(tmp_path / "d1-below-price-wobble.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db()
    return path


def _insert_mission(db_path, threshold):
    mission_id = str(uuid.uuid4())
    with db.get_connection(db_path) as conn:
        conn.execute(
            """INSERT INTO monitoring_missions
               (id, title, target_url, trigger_type, schedule_cron, interval_seconds,
                condition_type, condition_params, status, created_at, next_run_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (mission_id, "Price Watch: Logitech Mx Master 3S",
             "https://www.flipkart.com/p/itm271ade01ff274", "interval", None, 60,
             "below_price", json.dumps({"threshold": threshold}),
             "active", time.time(), time.time() - 1))
    return mission_id


def _tick(mission, text, at, db_path):
    return evaluate_observation(mission, {"text": text},
                                observed_at=at, db_path=db_path)


def test_same_price_wobbled_text_stays_silent_past_cooldown(database):
    """The Run 2 failure, reproduced at unit level: tick 1 alerts at
    ₹8,999; tick 2, 70 s later (past the 60 s cooldown) with the SAME
    price but different page copy, must NOT alert again."""
    mission = _insert_mission(database, 9500)
    first = _tick(mission, "Logitech MX Master 3S ₹8,999 · Free delivery", 100, database)
    assert first is not None
    assert first["diff_data"]["new_price"] == 8999
    # Same price, wobbled copy — the exact Run 2 second-tick shape.
    assert _tick(mission,
                 "Logitech MX Master 3S ₹8,999 · Only 2 left in stock, hurry!",
                 170, database) is None
    # And again, with yet more copy churn.
    assert _tick(mission,
                 "Logitech MX Master 3S ₹8,999 · Bank offer: 10% off on cards",
                 240, database) is None


def test_further_drop_still_alerts_once_and_reentry_alerts(database):
    """The pinned behaviour from
    test_below_price_fires_on_first_run_and_dedups, extended: a
    further drop re-fires once, then silence at the new price, then
    silence above the threshold, then a re-entry below alerts."""
    mission = _insert_mission(database, 9500)
    assert _tick(mission, "Logitech MX Master 3S ₹8,999", 100, database) is not None
    assert _tick(mission, "Logitech MX Master 3S ₹8,999", 170, database) is None
    lower = _tick(mission, "Logitech MX Master 3S ₹8,499", 240, database)
    assert lower is not None
    assert lower["diff_data"]["new_price"] == 8499
    assert _tick(mission, "Logitech MX Master 3S ₹8,499 · new copy", 310, database) is None
    assert _tick(mission, "Logitech MX Master 3S ₹9,600", 380, database) is None
    reentry = _tick(mission, "Logitech MX Master 3S ₹8,999", 450, database)
    assert reentry is not None
    assert reentry["diff_data"]["new_price"] == 8999
