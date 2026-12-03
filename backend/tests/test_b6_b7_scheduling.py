"""Stream 5 (B6 / B7 / H7 / M10) — scheduling, cancellation, concurrency.

Verification labels (every test states its own):
* UNIT — pure in-process logic (queue, tokens, locks, claim filters).
* FIXTURE — the local 127.0.0.1 fixture paths and monkeypatched
  fetches/renders below; a "price" here is the test's own fake, never
  an external retailer's price.
* LIVE — nothing in this file is LIVE: no external site is read, no
  real Chrome extension is driven, no real provider is called. The
  browser-reuse numbers (cold start 0.11 s vs 3.11-3.28 s render)
  were measured separately against a local fixture server (see
  ``adaptive_retrieval.py`` module docstring) and are NOT re-measured
  here. Live extension-driven execution still needs laptop Chrome.
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid

import pytest

from app import db
from app.cancellation import (
    CancellationToken,
    cancel_task,
    get_token,
    is_task_cancelled,
)
from app.hub import Hub


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def database(tmp_path, monkeypatch):
    path = str(tmp_path / "b6-b7-scheduling.sqlite3")
    monkeypatch.setenv("PRIVAGENT_DB_PATH", path)
    db.init_db(path)
    return path


def _insert_mission(database, *, mission_id=None, next_run_at=None):
    mission_id = mission_id or uuid.uuid4().hex
    now = time.time()
    with db.get_connection(database) as conn:
        conn.execute(
            "INSERT INTO monitoring_missions (id, title, target_url, trigger_type,"
            " interval_seconds, condition_type, status, next_run_at, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (mission_id, "Acme Phone X", "http://127.0.0.1:1/product",
             "interval", 300, "text_change", "active",
             next_run_at if next_run_at is not None else now - 1, now),
        )
    return mission_id


def _mission_row(database, mission_id):
    with db.get_connection(database) as conn:
        row = conn.execute(
            "SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)
        ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# B6 — bounded FIFO render queue (adaptive_retrieval)
# ---------------------------------------------------------------------------

class _FakeRender:
    """Fake headless render: sleeps, then returns a per-URL price.

    ``started`` records the order renders actually began in, which
    is what proves FIFO; ``calls`` counts renders per URL, which is
    what proves task isolation (no render ever sees another URL's
    observation).
    """

    def __init__(self, delay: float = 0.3):
        self.delay = delay
        self.started: list[str] = []
        self.calls: dict[str, int] = {}
        self._lock = threading.Lock()

    def __call__(self, url, *, attempts=1, timeout_s=40.0, chromium=None):
        with self._lock:
            self.started.append(url)
            self.calls[url] = self.calls.get(url, 0) + 1
        time.sleep(self.delay)
        price = 1299.0 if "a-product" in url else 899.0
        return ({"text": f"product page {url}", "url": url,
                 "price_info": {"price": price, "currency": "INR",
                                "name": "Acme", "source": "json-ld"},
                 "price": price}, None)


def _patch_retrieval(monkeypatch, fake_render):
    """Make retrieve_observation take the browser leg deterministically.

    The HTTP leg is forced to fail (so the ladder escalates), the
    browser leg is the fake render above. No network is touched.
    """
    import app.adaptive_retrieval as ar
    import app.browser_read as br
    import app.monitor_check as mc

    monkeypatch.setattr(mc, "fetch_observation",
                        lambda url, **kw: (_ for _ in ()).throw(
                            RuntimeError("HTTP 503")))
    monkeypatch.setattr(br, "read_rendered_observation", fake_render)
    return ar


def _run_in_threads(fn, n):
    results: list = [None] * n
    errors: list = [None] * n

    def _target(i):
        try:
            results[i] = fn(i)
        except Exception as exc:  # noqa: BLE001 — surfaced by the test
            errors[i] = exc

    threads = [threading.Thread(target=_target, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "a retrieval thread hung"
    assert not any(errors), f"retrieval threads raised: {errors}"
    return results


def test_b6_queue_fifo_and_max_two_concurrent(monkeypatch):
    """UNIT+FIXTURE: 3 queued renders run at most 2 at once, in FIFO order."""
    fake = _FakeRender(delay=0.4)
    ar = _patch_retrieval(monkeypatch, fake)
    assert ar.browser_queue_status()["max_concurrent"] == 2

    urls = [f"http://127.0.0.1:1/a-product-{i}" for i in range(3)]
    started_at: dict[str, float] = {}

    orig = fake

    def _timed(url, **kw):
        started_at[url] = time.monotonic()
        return orig(url, **kw)

    monkeypatch.setattr("app.browser_read.read_rendered_observation", _timed)
    # Stagger the starts so arrival order is deterministic (thread
    # start order == queue arrival order), which is what FIFO means.
    results: list = [None] * 3
    threads = [
        threading.Thread(
            target=lambda i=i: results.__setitem__(
                i, ar.retrieve_observation(urls[i], browser_timeout_s=10.0)))
        for i in range(3)]
    for t in threads:
        t.start()
        time.sleep(0.05)
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    assert [r.status for r in results] == ["ok", "ok", "ok"]
    assert [r.observation["price"] for r in results] == [1299.0, 1299.0, 1299.0]
    # FIFO: renders started in arrival order (thread start order is
    # the arrival order here — threads are started sequentially).
    assert fake.started == urls
    # At most 2 concurrent: the 3rd render started only after one of
    # the first two finished (delay 0.4 s each).
    assert started_at[urls[2]] - min(started_at[urls[0]], started_at[urls[1]]) >= 0.3
    assert ar.browser_queue_status() == {
        "running": 0, "queued": 0, "max_concurrent": 2, "max_queue": 4}


def test_b6_queue_full_fails_fast_without_spawning(monkeypatch):
    """UNIT: a full queue fails fast with queue_full; no render starts."""
    fake = _FakeRender(delay=1.0)
    ar = _patch_retrieval(monkeypatch, fake)
    ar._browser_queue.max_queue = 0
    try:
        results = _run_in_threads(
            lambda i: ar.retrieve_observation(
                f"http://127.0.0.1:1/a-product-{i}", browser_timeout_s=10.0), 3)
    finally:
        ar._browser_queue.max_queue = 4
    statuses = sorted(r.status for r in results)
    assert statuses == ["ok", "ok", "unavailable"]
    full = [r for r in results if r.status == "unavailable"][0]
    assert "queue full" in (full.reason or "")
    assert sum(fake.calls.values()) == 2  # only the 2 admitted renders ran
    assert ar.browser_queue_status()["running"] == 0


def test_b6_queue_wait_timeout_keeps_old_reason(monkeypatch):
    """UNIT: a ticket that waits past max_queue_wait_s gets browser_busy."""
    fake = _FakeRender(delay=1.0)
    ar = _patch_retrieval(monkeypatch, fake)
    ar._browser_queue.max_queue = 4
    # Fill both slots first, then queue the short-wait ticket last —
    # arrival order is deterministic here, so the timeout is the
    # ticket under test, not a scheduling accident.
    results: dict = {}

    def _fill(i):
        results[i] = ar.retrieve_observation(
            f"http://127.0.0.1:1/a-product-{i}", browser_timeout_s=10.0,
            max_queue_wait_s=60.0)

    fillers = [threading.Thread(target=_fill, args=(i,)) for i in range(2)]
    for t in fillers:
        t.start()
        time.sleep(0.05)
    time.sleep(0.2)  # both renders are running; the queue is the only way in
    assert ar.browser_queue_status()["running"] == 2
    results[2] = ar.retrieve_observation(
        "http://127.0.0.1:1/a-product-2", browser_timeout_s=10.0,
        max_queue_wait_s=0.2)
    for t in fillers:
        t.join(timeout=10)
    assert sorted(r.status for r in results.values()) == ["ok", "ok", "unavailable"]
    timed_out = [r for r in results.values() if r.status == "unavailable"][0]
    assert "browser leg busy" in (timed_out.reason or "")


def test_b6_queued_renders_are_isolated(monkeypatch):
    """UNIT+FIXTURE: one task's render never sees another task's page."""
    fake = _FakeRender(delay=0.2)
    ar = _patch_retrieval(monkeypatch, fake)
    results = _run_in_threads(
        lambda i: ar.retrieve_observation(
            f"http://127.0.0.1:1/{'a-product' if i == 0 else 'b-product'}",
            browser_timeout_s=10.0), 2)
    assert [r.observation["price"] for r in results] == [1299.0, 899.0]
    assert [r.observation["url"] for r in results] == [
        "http://127.0.0.1:1/a-product", "http://127.0.0.1:1/b-product"]
    assert fake.calls == {
        "http://127.0.0.1:1/a-product": 1,
        "http://127.0.0.1:1/b-product": 1}


# ---------------------------------------------------------------------------
# B7 — cancellation: queue, running render, token registry
# ---------------------------------------------------------------------------

def test_b7_cancel_queued_render_removes_it_from_queue(monkeypatch):
    """UNIT: cancelling a queued render returns cancelled fast; slot freed."""
    fake = _FakeRender(delay=1.0)
    ar = _patch_retrieval(monkeypatch, fake)
    token = CancellationToken("queued-task")
    results: dict = {}

    def _first(i):
        return ar.retrieve_observation(
            f"http://127.0.0.1:1/a-product-{i}", browser_timeout_s=10.0)

    def _queued(_i):
        return ar.retrieve_observation(
            "http://127.0.0.1:1/a-product-2", browser_timeout_s=10.0,
            cancel_token=token)

    threads = [threading.Thread(target=lambda i=i: results.__setitem__(i, _first(i)))
               for i in range(2)]
    queued = threading.Thread(target=lambda: results.__setitem__(2, _queued(2)))
    for t in threads:
        t.start()
    queued.start()
    time.sleep(0.3)  # let the third call reach the queue
    assert ar.browser_queue_status()["queued"] == 1
    started = time.monotonic()
    token.cancel()
    queued.join(timeout=10)
    assert not queued.is_alive()
    assert time.monotonic() - started < 1.0, "cancelled queue wait was not fast"
    assert results[2].status == "cancelled"
    assert results[2].observation is None
    for t in threads:
        t.join(timeout=10)
    assert [results[i].status for i in range(2)] == ["ok", "ok"]
    assert ar.browser_queue_status() == {
        "running": 0, "queued": 0, "max_concurrent": 2, "max_queue": 4}


def test_b7_cancel_running_render_discards_result(monkeypatch):
    """UNIT+FIXTURE: cancelling a running render returns cancelled, no price."""
    fake = _FakeRender(delay=1.0)
    ar = _patch_retrieval(monkeypatch, fake)
    token = CancellationToken("running-task")
    results: dict = {}

    def _run():
        results["r"] = ar.retrieve_observation(
            "http://127.0.0.1:1/a-product-0", browser_timeout_s=10.0,
            cancel_token=token)

    thread = threading.Thread(target=_run)
    thread.start()
    time.sleep(0.3)  # render is in flight
    started = time.monotonic()
    token.cancel()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert time.monotonic() - started < 1.0, "cancel did not return promptly"
    assert results["r"].status == "cancelled"
    assert results["r"].observation is None
    # The abandoned render finished in the background and released
    # its slot (bounded by the render's own 1 s sleep here).
    deadline = time.monotonic() + 5
    while ar.browser_queue_status()["running"] != 0 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ar.browser_queue_status()["running"] == 0


def test_b7_cancel_via_task_id_registry(monkeypatch):
    """UNIT: a cancel issued through the shared registry (as the API
    cancel endpoint does) is honoured without any token object."""
    fake = _FakeRender(delay=1.0)
    ar = _patch_retrieval(monkeypatch, fake)
    task_id = "registry-task-" + uuid.uuid4().hex
    results: dict = {}

    def _run():
        results["r"] = ar.retrieve_observation(
            "http://127.0.0.1:1/a-product-0", browser_timeout_s=10.0,
            task_id=task_id)

    thread = threading.Thread(target=_run)
    thread.start()
    time.sleep(0.3)
    cancel_task(task_id)
    assert is_task_cancelled(task_id)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert results["r"].status == "cancelled"
    assert results["r"].observation is None


def test_b7_cancel_token_is_sticky_and_never_reports_success():
    """UNIT: a cancelled token stays cancelled; late results are discarded."""
    token = get_token("sticky-" + uuid.uuid4().hex)
    assert not token.is_cancelled()
    token.cancel()
    assert token.is_cancelled()
    token2 = get_token(token.task_id)
    assert token2 is token and token2.is_cancelled()
    assert is_task_cancelled(token.task_id)
    # discard_late_result is the choke point: a late success for a
    # cancelled id must be dropped, never delivered.
    from app.cancellation import discard_late_result

    assert discard_late_result(token.task_id, {"ok": True}) is True
    assert discard_late_result("never-cancelled", {"ok": True}) is False


# ---------------------------------------------------------------------------
# H7 — per-chat action locks + bounded tab wait + TAB_BUSY
# ---------------------------------------------------------------------------

class _HungSocket:
    """Fake extension socket: accepts the action, never answers it."""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message):
        self.sent.append(message)


class _AnsweringSocket:
    """Fake extension socket: answers every action with ok at once."""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message):
        self.sent.append(message)


def test_h7_hung_step_in_one_chat_does_not_block_another():
    """UNIT: chat A's hung step returns TAB_BUSY (queued) for chat B
    within the bounded wait, instead of stalling B for 45 s."""
    hub = Hub()
    hub.extension_sockets = [_HungSocket()]
    task_a = hub.new_task("do A", chat_id="chat-a")
    task_b = hub.new_task("do B", chat_id="chat-b")

    async def _run():
        task_a_coro = asyncio.create_task(
            hub.send_action(task_a.task_id, {"type": "observe"}, timeout_s=5.0))
        await asyncio.sleep(0.2)  # A holds the tab lock, hung
        started = time.monotonic()
        result_b = await hub.send_action(
            task_b.task_id, {"type": "observe"}, timeout_s=5.0, lock_wait_s=0.3)
        elapsed = time.monotonic() - started
        assert elapsed < 2.0, f"chat B stalled {elapsed:.1f}s behind chat A"
        assert result_b.get("ok") is False
        assert result_b["error"]["code"] == "TAB_BUSY"
        assert result_b.get("queued") is True
        assert result_b["error"]["recoverable"] is True
        # A is still in flight (hung, not failed by B's attempt).
        assert not task_a_coro.done()
        # Resolve A's action: it completes normally afterwards.
        action_id = hub.extension_sockets[0].sent[0]["taskId"]
        hub.resolve_action(action_id, {"ok": True, "observation": {}})
        result_a = await asyncio.wait_for(task_a_coro, timeout=5)
        assert result_a.get("ok") is True
        assert hub._action_results == {}

    asyncio.run(_run())


def test_h7_timeout_is_a_value_never_ok_and_retries_see_tab_busy():
    """UNIT: a timed-out action returns ok:False/TIMEOUT; a TAB_BUSY
    result is a retryable failure, never treated as a success."""
    hub = Hub()
    hub.extension_sockets = [_HungSocket()]
    task = hub.new_task("do slow", chat_id="chat-timeout")

    async def _run():
        result = await hub.send_action(
            task.task_id, {"type": "observe"}, timeout_s=0.3, lock_wait_s=5.0)
        assert result.get("ok") is False
        assert result["error"]["code"] == "TIMEOUT"
        assert result["error"]["recoverable"] is True
        assert hub._action_results == {}

    asyncio.run(_run())

    # _execute_with_retries must not treat TAB_BUSY as a result.
    from app.loop_helpers import _execute_with_retries

    class _BusyHub:
        async def send_action(self, task_id, act, timeout_s=45.0):
            return {"ok": False, "error": {
                "code": "TAB_BUSY", "message": "tab busy", "recoverable": True},
                    "queued": True}

    async def _run_retry():
        res = await _execute_with_retries(
            _BusyHub(), {"type": "observe"}, "retry-task", max_retries=0)
        assert res.get("ok") is False
        assert res["error"]["code"] == "TAB_BUSY"

    asyncio.run(_run_retry())


def test_h7_cancel_browser_task_mid_step_releases_lock_and_slot():
    """UNIT: cancelling mid-step aborts the wait, frees the tab lock
    and the result slot, and a late RESULT is discarded."""
    hub = Hub()
    sock = _HungSocket()
    hub.extension_sockets = [sock]
    task = hub.new_task("do cancellable", chat_id="chat-cancel")
    record = {"action_id": None}

    async def _run():
        send = asyncio.create_task(
            hub.send_action(task.task_id, {"type": "observe"}, timeout_s=30.0))
        await asyncio.sleep(0.2)  # action dispatched, awaiting RESULT
        assert len(sock.sent) == 1
        record["action_id"] = sock.sent[0]["taskId"]
        cancel_task(task.task_id)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(send, timeout=5)
        # Resources released: no slot leaks, tab lock free.
        assert hub._action_results == {}
        assert not hub._action_lock.locked()
        # A late RESULT for the cancelled task is discarded, not
        # delivered: resolving it must be a no-op, not a success.
        hub.resolve_action(record["action_id"], {"ok": True, "observation": {}})
        assert hub._action_results == {}
        # The next action for another task proceeds at once.
        hub.extension_sockets = [_AnsweringSocket()]
        answer_sock = hub.extension_sockets[0]
        task2 = hub.new_task("do next", chat_id="chat-next")

        async def _answer():
            await asyncio.sleep(0.05)
            hub.resolve_action(answer_sock.sent[0]["taskId"], {"ok": True})

        asyncio.create_task(_answer())
        result = await asyncio.wait_for(
            hub.send_action(task2.task_id, {"type": "observe"}, timeout_s=5.0),
            timeout=5)
        assert result.get("ok") is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# M10 — per-mission timeout, quarantine, no re-claim of a stuck mission
# ---------------------------------------------------------------------------

def test_m10_timeout_quarantine_and_readmission(database):
    """UNIT: 3 consecutive timeouts quarantine a mission (it stops
    occupying claim slots and its quarantine is visible); a success
    re-admits it; an expired quarantine is claimable again."""
    from app.monitoring_scheduler import (
        MONITOR_QUARANTINE_AFTER_TIMEOUTS,
        _record_monitor_success,
        _record_monitor_timeout,
        claim_due,
        mission_quarantine,
    )

    assert MONITOR_QUARANTINE_AFTER_TIMEOUTS == 3
    mission_id = _insert_mission(database)
    assert mission_quarantine(mission_id, db_path=database)["quarantined"] is False
    assert _record_monitor_timeout(mission_id, db_path=database) == "active"
    assert _record_monitor_timeout(mission_id, db_path=database) == "active"
    assert _record_monitor_timeout(mission_id, db_path=database) == "quarantined"
    state = mission_quarantine(mission_id, db_path=database)
    assert state["quarantined"] is True
    assert state["consecutive_timeouts"] == 3
    assert state["quarantined_until"] is not None and state["quarantined_until"] > time.time()
    row = _mission_row(database, mission_id)
    assert row["last_failure_kind"] == "timeout"
    # Quarantined missions are not claimed, even when due.
    assert all(c["id"] != mission_id
               for c in claim_due(now=time.time(), db_path=database))
    # Success re-admits: counter + quarantine cleared.
    _record_monitor_success(mission_id)
    state = mission_quarantine(mission_id, db_path=database)
    assert state["quarantined"] is False
    assert state["consecutive_timeouts"] == 0
    assert any(c["id"] == mission_id
               for c in claim_due(now=time.time(), db_path=database))
    # And an expired quarantine (without a success) is claimable too.
    _record_monitor_timeout(mission_id, db_path=database)
    _record_monitor_timeout(mission_id, db_path=database)
    _record_monitor_timeout(mission_id, db_path=database)
    assert mission_quarantine(mission_id, db_path=database)["quarantined"] is True
    with db.get_connection(database) as conn:
        conn.execute("UPDATE monitoring_missions SET quarantined_until=?, next_run_at=? WHERE id=?",
                     (time.time() - 1, time.time() - 1, mission_id))
    assert any(c["id"] == mission_id
               for c in claim_due(now=time.time(), db_path=database))


def test_m10_tick_does_not_reclaim_in_flight_mission(database):
    """UNIT: a mission whose check is running is not claimed again
    by the next tick, even when its next_run_at is already due."""
    from app.monitoring_scheduler import _IN_FLIGHT_MISSIONS, claim_due

    mission_id = _insert_mission(database)
    assert any(c["id"] == mission_id
               for c in claim_due(now=time.time(), db_path=database))
    # The claim advanced next_run_at; force it due again to prove
    # the in-flight guard (not the next_run_at) blocks the re-claim.
    with db.get_connection(database) as conn:
        conn.execute("UPDATE monitoring_missions SET next_run_at=? WHERE id=?",
                     (time.time() - 1, mission_id))
    _IN_FLIGHT_MISSIONS.add(mission_id)
    try:
        assert all(c["id"] != mission_id
                   for c in claim_due(now=time.time(), db_path=database))
    finally:
        _IN_FLIGHT_MISSIONS.discard(mission_id)
    assert any(c["id"] == mission_id
               for c in claim_due(now=time.time(), db_path=database))


def test_m10_cancel_monitoring_mission_mid_tick(database, monkeypatch):
    """UNIT+FIXTURE: cancelling a mission mid-tick delivers no event,
    records no failure and no success — the tick simply ends cancelled."""
    import app.change_detector as cd
    import app.monitor_check as mc
    from app.monitoring_scheduler import execute_monitor

    mission_id = _insert_mission(database)
    broadcast_calls: list = []

    async def _fake_broadcast(event):
        broadcast_calls.append(event)

    def _slow_check(mission_id_arg, url, **kw):
        time.sleep(1.0)
        return {"id": "event-late", "mission_id": mission_id_arg,
                "title": "changed", "summary": "price dropped"}

    monkeypatch.setattr(mc, "check_monitor_http", _slow_check)
    monkeypatch.setattr(cd, "broadcast_event", _fake_broadcast)

    async def _run():
        task = asyncio.create_task(execute_monitor(
            {"id": mission_id, "target_url": "http://127.0.0.1:1/product",
             "condition_type": "text_change", "conversation_id": "chat-m10"},
            timeout_s=30.0))
        await asyncio.sleep(0.3)  # tick is mid-check
        started = time.monotonic()
        cancel_task(mission_id)
        await asyncio.wait_for(task, timeout=5)
        assert time.monotonic() - started < 2.0, "cancel did not end the tick promptly"
        assert broadcast_calls == [], "a cancelled tick broadcast its late event"
        row = _mission_row(database, mission_id)
        assert row["status"] == "active"
        assert int(row["consecutive_failures"] or 0) == 0
        assert int(row["consecutive_timeouts"] or 0) == 0

    asyncio.run(_run())


def test_m10_slow_check_times_out_and_frees_its_slot(database, monkeypatch):
    """UNIT+FIXTURE: a check slower than its per-mission timeout is
    abandoned, counts as a timeout (not a failure strike), and the
    scheduler slot is freed at once."""
    import app.change_detector as cd
    import app.monitor_check as mc
    from app.monitoring_scheduler import execute_monitor

    mission_id = _insert_mission(database)

    def _slow_check(mission_id_arg, url, **kw):
        time.sleep(2.0)
        return None

    monkeypatch.setattr(mc, "check_monitor_http", _slow_check)
    monkeypatch.setattr(cd, "broadcast_event",
                        lambda event: asyncio.sleep(0))

    async def _run():
        started = time.monotonic()
        await execute_monitor(
            {"id": mission_id, "target_url": "http://127.0.0.1:1/product",
             "condition_type": "text_change", "conversation_id": "chat-m10"},
            timeout_s=0.5)
        assert time.monotonic() - started < 1.5, "slow check held the slot past its timeout"

    asyncio.run(_run())
    row = _mission_row(database, mission_id)
    assert int(row["consecutive_timeouts"] or 0) == 1
    assert int(row["consecutive_failures"] or 0) == 0


# ---------------------------------------------------------------------------
# B7 — scheduled jobs: cancel before start, no re-claim while running
# ---------------------------------------------------------------------------

def test_b7_cancelled_scheduled_job_never_runs_as_completed(database):
    """UNIT: a scheduled job cancelled before its run starts is
    recorded as cancelled — never completed, never run."""
    from app import scheduler as sched

    job = sched.create_job("check the price of Acme Phone X every 30m",
                           "every 30m", db_path=database)
    cancel_task(job["id"])
    result = asyncio.run(sched.execute_job(job, db_path=database))
    assert result is None
    after = sched.get_job(job["id"], db_path=database)
    assert after["last_outcome"] == "cancelled"


def test_m10_scheduler_tick_does_not_reclaim_in_flight_job(database):
    """UNIT: a job whose run is in flight is not claimed again."""
    from app import scheduler as sched

    job = sched.create_job("check the price of Acme Phone X every 30m",
                           "every 30m", db_path=database)
    with db.get_connection(database) as conn:
        conn.execute("UPDATE scheduled_jobs SET next_run_at=? WHERE id=?",
                     (time.time() - 1, job["id"]))
    assert any(j["id"] == job["id"]
               for j in sched.claim_due_jobs(now=time.time(), db_path=database))
    with db.get_connection(database) as conn:
        conn.execute("UPDATE scheduled_jobs SET next_run_at=? WHERE id=?",
                     (time.time() - 1, job["id"]))
    sched._IN_FLIGHT_JOBS.add(job["id"])
    try:
        assert all(j["id"] != job["id"]
                   for j in sched.claim_due_jobs(now=time.time(), db_path=database))
    finally:
        sched._IN_FLIGHT_JOBS.discard(job["id"])
