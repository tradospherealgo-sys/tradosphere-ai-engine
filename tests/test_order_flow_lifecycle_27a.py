"""TASK-27A: order-flow feed reconnect budget, state machine and health."""

from __future__ import annotations

import asyncio
import json

import pytest
from websockets.exceptions import ConnectionClosed

from app.exchange.delta_market_feed import DeltaMarketFeedClient

pytestmark = pytest.mark.asyncio


def _trade(i: int) -> str:
    return json.dumps(
        {"type": "all_trades", "symbol": "BTCUSD", "price": "100", "size": 1,
         "timestamp": 1_700_000_000_000_000 + i, "buyer_role": "taker", "seller_role": "maker"}
    )


_SEQ = [0]


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class ScriptedWs:
    """frames served one per recv(); each advances the fake clock by `step`.
    After frames: 'close' raises ConnectionClosed, 'hang' blocks until cancelled."""

    def __init__(self, clock: Clock, frames: int, step: float, end: str) -> None:
        self.clock, self.frames, self.step, self.end, self.i = clock, frames, step, end, 0
        self.sent: list[str] = []

    async def send(self, d: str) -> None:
        self.sent.append(d)

    async def close(self) -> None:
        return None

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.i < self.frames:
            self.i += 1
            _SEQ[0] += 1
            self.clock.t += self.step
            return _trade(_SEQ[0])
        if self.end == "close":
            raise ConnectionClosed(None, None)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def make(script, *, clock=None, max_attempts=3, **kw):
    clock = clock or Clock()
    connects: list[int] = []
    steps = list(script)

    async def connect(_url: str):
        connects.append(1)
        item = steps.pop(0) if steps else ("fail",)
        if item[0] == "fail":
            raise OSError("boom")
        if item[0] == "bug":
            raise ValueError("unexpected")
        _, frames, step, end = item
        return ScriptedWs(clock, frames, step, end)

    c = DeltaMarketFeedClient(
        symbols=["BTCUSD"], connect_fn=connect, clock_fn=clock,
        max_reconnect_attempts=max_attempts, reconnect_backoff_seconds=0.001,
        max_backoff_seconds=0.002, jitter_factor=0.0, stable_session_seconds=5.0,
        **{"max_recovery_cycles": 0, **kw},
    )
    return c, clock, connects


async def wait_for(pred, timeout=2.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if pred():
            return True
        await asyncio.sleep(0.005)
    return False


async def test_initial_connection_succeeds_and_is_healthy():
    c, _, _ = make([("ok", 2, 0.1, "hang")])
    assert c.state == "disconnected"
    c.start()
    try:
        assert await wait_for(lambda: c.health.trade_count == 2)
        assert c.state == "healthy"
        snap = c.status_snapshot()
        assert snap["connected"] and snap["runner_alive"] and snap["last_message_age_seconds"] is not None
    finally:
        await c.aclose()
    assert c.state == "disconnected"


async def test_initial_connection_fails_until_budget_exhausted():
    c, _, connects = make([("fail",)] * 10, max_attempts=3)
    c.start()
    assert await wait_for(lambda: c.state == "failed")
    assert len(connects) == 4  # 1 try + 3 retries
    assert c.health.budget_exhausted and c.status_snapshot()["last_error_type"] == "OSError"
    with pytest.raises(ConnectionError):
        await c.next_event(timeout=0.2)
    await c.aclose()


async def test_disconnect_then_successful_recovery_restores_budget():
    # session1 stable(6s) then drops; session2 fails once; session3 stable & stays up
    c, _, _ = make([("ok", 3, 2.0, "close"), ("fail",), ("ok", 3, 2.0, "hang")], max_attempts=3)
    c.start()
    try:
        assert await wait_for(lambda: c.health.trade_count == 6)
        assert await wait_for(lambda: c.health.consecutive_failures == 0)
        assert c.state == "healthy"
        assert c.health.sessions_recovered >= 1
        assert c.health.reconnects >= 2
    finally:
        await c.aclose()


async def test_many_lifetime_disconnects_do_not_exhaust_budget():
    """Regression for RT-C1: 10+ ordinary drops with max_attempts=3."""
    script = [("ok", 3, 2.0, "close")] * 12 + [("ok", 3, 2.0, "hang")]
    c, _, connects = make(script, max_attempts=3)
    c.start()
    try:
        assert await wait_for(lambda: len(connects) >= 13)
        assert c.state != "failed" and not c.health.budget_exhausted
    finally:
        await c.aclose()


async def test_flapping_feed_is_bounded_and_reported_failed():
    # one frame then drop, never stable -> must NOT loop forever
    c, _, connects = make([("ok", 1, 0.1, "close")] * 50, max_attempts=3)
    c.start()
    assert await wait_for(lambda: c.state == "failed")
    assert len(connects) == 4
    await c.aclose()


async def test_retry_budget_exhaustion_reported_in_snapshot():
    c, _, _ = make([("fail",)] * 5, max_attempts=2)
    c.start()
    assert await wait_for(lambda: c.state == "failed")
    s = c.status_snapshot()
    assert s["budget_exhausted"] and s["consecutive_failures"] == 3 and not s["connected"]
    await c.aclose()


async def test_state_reconnecting_and_stale_degraded():
    c, clock, _ = make([("ok", 1, 0.1, "hang")], max_attempts=3, stale_message_seconds=30.0)
    c.start()
    try:
        assert await wait_for(lambda: c.state == "healthy")
        clock.t += 31
        assert c.state == "degraded"
    finally:
        await c.aclose()
    c2, _, _ = make([("ok", 1, 0.1, "close"), ("fail",), ("fail",)], max_attempts=5)
    c2.start()
    assert await wait_for(lambda: c2.state == "reconnecting")
    await c2.aclose()


async def test_connecting_state_before_first_frame():
    c, _, _ = make([("ok", 0, 0.0, "hang")])
    c.start()
    try:
        assert await wait_for(lambda: c.health.connected)
        assert c.state == "connecting"
    finally:
        await c.aclose()


async def test_shutdown_cancels_without_reconnect_or_task_exception():
    loop = asyncio.get_running_loop()
    errors: list[dict] = []
    loop.set_exception_handler(lambda _l, ctx: errors.append(ctx))
    c, _, connects = make([("ok", 2, 0.1, "hang")] + [("ok", 1, 0.1, "hang")] * 5)
    task = c.start()
    assert await wait_for(lambda: c.health.trade_count == 2)
    await c.aclose()
    n = len(connects)
    await asyncio.sleep(0.05)
    assert len(connects) == n == 1, "shutdown must not trigger reconnection"
    assert task.done() and (task.cancelled() or task.exception() is None)
    assert c.state == "disconnected"
    loop.set_exception_handler(None)
    assert errors == []


async def test_unexpected_exception_is_counted_not_fatal_to_task():
    c, _, _ = make([("bug",)] * 5, max_attempts=2)
    task = c.start()
    assert await wait_for(lambda: c.state == "failed")
    await asyncio.sleep(0.01)
    assert task.done() and task.exception() is None
    assert c.status_snapshot()["last_error_type"] == "ValueError"
    await c.aclose()


async def test_restart_after_failure_clears_failed_state():
    c, _, _ = make([("fail",)] * 3 + [("ok", 1, 0.1, "hang")], max_attempts=1)
    c.start()
    assert await wait_for(lambda: c.state == "failed")
    c.start()
    try:
        assert await wait_for(lambda: c.state == "healthy")
    finally:
        await c.aclose()


# ---- TASK-27A-C: bounded automatic recovery from `failed` ---------------------------


def _rec(script, **kw):
    return make(script, max_recovery_cycles=kw.pop("cycles", 2), recovery_cooldown_seconds=0.02,
                max_recovery_cooldown_seconds=0.05, **kw)


async def test_auto_recovery_from_failed_state():
    # budget (max 1 -> 2 tries) exhausted, cool-down, then a healthy session
    c, _, connects = _rec([("fail",)] * 2 + [("ok", 2, 6.0, "hang")], max_attempts=1)
    c.start()
    try:
        assert await wait_for(lambda: c.state == "failed")  # visible while cooling down
        assert c.status_snapshot()["next_recovery_in_seconds"] is not None
        assert await wait_for(lambda: c.state == "healthy")
        s = c.status_snapshot()
        assert s["budget_exhausted"] is False and s["recovery_cycles"] == 0  # stable session resets cycles
        assert len(connects) == 3
    finally:
        await c.aclose()


async def test_repeated_failure_is_bounded_by_recovery_cycles():
    c, _, connects = _rec([("fail",)] * 100, max_attempts=1, cycles=2)
    task = c.start()
    assert await wait_for(lambda: task.done(), timeout=3)
    s = c.status_snapshot()
    assert s["state"] == "failed" and s["recovery_exhausted"] and s["recovery_cycles"] == 2
    # (1 initial + 2 recovery) cycles x (1 try + 1 retry)
    assert len(connects) == 6
    with pytest.raises(ConnectionError):
        await c.next_event(timeout=0.1)
    await c.aclose()


async def test_flapping_after_recovery_does_not_reset_cycles():
    c, _, connects = _rec([("fail",)] * 2 + [("ok", 1, 0.1, "close")] * 40, max_attempts=1, cycles=2)
    task = c.start()
    assert await wait_for(lambda: task.done(), timeout=3)
    assert c.status_snapshot()["recovery_exhausted"] and len(connects) <= 8


async def test_shutdown_during_recovery_cooldown_is_clean_and_does_not_reconnect():
    c, _, connects = make([("fail",)] * 5, max_attempts=1, max_recovery_cycles=3,
                          recovery_cooldown_seconds=30.0, max_recovery_cooldown_seconds=30.0)
    loop = asyncio.get_running_loop()
    errors: list[dict] = []
    loop.set_exception_handler(lambda _l, ctx: errors.append(ctx))
    task = c.start()
    assert await wait_for(lambda: c.state == "failed" and c.status_snapshot()["next_recovery_in_seconds"] is not None)
    n = len(connects)
    await asyncio.wait_for(c.aclose(), timeout=2)
    await asyncio.sleep(0.05)
    assert task.done() and len(connects) == n and c.state in ("failed", "disconnected")
    loop.set_exception_handler(None)
    assert errors == []


async def test_manual_start_after_exhaustion_still_works():
    c, _, _ = _rec([("fail",)] * 6 + [("ok", 1, 0.1, "hang")], max_attempts=1, cycles=2)
    task = c.start()
    assert await wait_for(lambda: task.done(), timeout=3)
    c.start()
    try:
        assert await wait_for(lambda: c.state == "healthy")
        assert c.status_snapshot()["recovery_exhausted"] is False
    finally:
        await c.aclose()
