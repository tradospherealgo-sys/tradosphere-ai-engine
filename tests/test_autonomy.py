"""Autonomous-operation guarantees: notifications, watchdog, off-loop backtests."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import time

import httpx
import pytest

from app.alerts.notifier import AlertNotifier
from app.alerts.service import AlertService
from app.backtesting.runner import BacktestRunner
from app.backtesting.schemas import BacktestConfig
from app.core.health import HealthCheck, ReadinessReport
from app.core.logging import redact_secrets
from app.core.watchdog import HealthWatchdog


# --- Outbound notifier ------------------------------------------------------------


def _recording_client(sink: list[httpx.Request], status: int = 200) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        sink.append(request)
        return httpx.Response(status, json={"ok": True})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_notifier_disabled_without_channels() -> None:
    n = AlertNotifier()
    assert n.enabled is False
    assert n.notify(key="k", severity="CRITICAL", title="t", message="m") is False


def test_notifier_sends_dedupes_and_filters_severity() -> None:
    sent: list[httpx.Request] = []
    clock = [0.0]
    n = AlertNotifier(
        webhook_url="https://hooks.example.test/abc",
        http_client=_recording_client(sent),
        cooldown_seconds=60,
        monotonic_fn=lambda: clock[0],
    )
    try:
        assert n.notify(key="db", severity="INFO", title="t", message="m") is False  # below WARNING
        assert n.notify(key="db", severity="CRITICAL", title="DB down", message="m") is True
        assert n.notify(key="db", severity="CRITICAL", title="DB down", message="m") is False  # deduped
        clock[0] = 61.0
        assert n.notify(key="db", severity="CRITICAL", title="DB down", message="m") is True
        n.flush()
        deadline = time.monotonic() + 5
        while len(sent) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(sent) == 2
        body = json.loads(sent[0].content)
        assert body["severity"] == "CRITICAL" and "DB down" in body["text"]
        assert n.suppressed_total == 1
    finally:
        n.close()


def test_notifier_never_logs_telegram_token(caplog: pytest.LogCaptureFixture) -> None:
    sent: list[httpx.Request] = []
    token = "123456789:AAFakeTelegramTokenValue_abcdefghij"
    n = AlertNotifier(
        telegram_bot_token=token,
        telegram_chat_id="42",
        http_client=_recording_client(sent, status=500),
        retry_backoff_seconds=0.0,
    )
    with caplog.at_level(logging.DEBUG):
        n.notify(key="x", severity="ERROR", title="t", message="m")
        deadline = time.monotonic() + 15
        while n.failed_total == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
    n.close()
    assert n.failed_total == 1
    assert token in str(sent[0].url)  # it was used...
    assert token not in caplog.text  # ...but never logged
    assert token not in (n.last_error or "")
    assert "[REDACTED]" in redact_secrets(f"POST https://api.telegram.org/bot{token}/sendMessage")


def test_alert_service_pushes_warning_alerts_to_notifier() -> None:
    sent: list[httpx.Request] = []
    n = AlertNotifier(webhook_url="https://hooks.example.test/x", http_client=_recording_client(sent))
    svc = AlertService(notifier=n)
    svc.raise_alert(alert_key="info", category="SIGNAL", severity="INFO", title="sig", message="m")
    svc.raise_alert(alert_key="ws", category="WEBSOCKET", severity="ERROR", title="WS down", message="m")
    deadline = time.monotonic() + 5
    while len(sent) < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    n.close()
    assert [json.loads(r.content)["key"] for r in sent] == ["ws"]


# --- Watchdog ---------------------------------------------------------------------


def _report(status: str) -> ReadinessReport:
    checks = [
        HealthCheck(
            name="database",
            state="fail" if status == "unhealthy" else "ok",
            essential=True,
            detail="PostgreSQL unavailable" if status == "unhealthy" else None,
        )
    ]
    return ReadinessReport(
        status=status,  # type: ignore[arg-type]
        ready=status != "unhealthy",
        checked_at=datetime.now(timezone.utc),
        uptime_seconds=1.0,
        checks=checks,
    )


@pytest.mark.asyncio
async def test_watchdog_alerts_after_consecutive_failures_and_resolves() -> None:
    alerts = AlertService()
    seq = iter(["unhealthy", "unhealthy", "unhealthy", "healthy"])
    wd = HealthWatchdog(evaluate=lambda: _report(next(seq)), alert_service=alerts, unhealthy_after=2)

    await wd.check_once()
    assert wd.alert_active is False  # one blip is not an incident
    await wd.check_once()
    assert wd.alert_active is True
    active = [a for a in alerts.list_alerts()[0] if a.alert_key == "system:readiness"]
    assert active and active[0].severity == "CRITICAL" and active[0].status == "ACTIVE"
    await wd.check_once()  # still unhealthy: no duplicate alert
    await wd.check_once()  # recovered
    assert wd.alert_active is False
    resolved = [a for a in alerts.list_alerts()[0] if a.alert_key == "system:readiness"]
    assert resolved[0].status == "RESOLVED"


# --- Backtests off the event loop ------------------------------------------------------


def _slow_dataset():
    from tests.test_backtesting import _simple_base_dataset  # reuse the real fixture

    return _simple_base_dataset(bar_count=400)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["process", "thread"])
async def test_backtest_does_not_block_event_loop(kind: str) -> None:
    dataset = _slow_dataset()
    runner = BacktestRunner(kind=kind)  # type: ignore[arg-type]
    ticks = 0
    stop = asyncio.Event()

    async def heartbeat() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    hb = asyncio.create_task(heartbeat())
    try:
        started = time.monotonic()
        result, _ = await runner.run(dataset, BacktestConfig())
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        await hb
        runner.shutdown()
    assert result is not None
    # The loop kept running while the backtest executed.
    assert ticks >= max(2, int(elapsed / 0.005 * 0.2))
    assert runner.completed_total == 1


@pytest.mark.asyncio
async def test_backtest_runner_recovers_after_worker_crash() -> None:
    runner = BacktestRunner(kind="process")
    loop = asyncio.get_running_loop()
    executor = runner._get_executor()
    import os

    # Kill the worker process to simulate an OOM / crash.
    await loop.run_in_executor(executor, os.getpid)
    for proc in list(executor._processes.values()):  # type: ignore[attr-defined]
        proc.kill()
    with pytest.raises(RuntimeError, match="crashed"):
        await runner.run(_slow_dataset(), BacktestConfig())
    assert runner.worker_restarts_total == 1
    result, _ = await runner.run(_slow_dataset(), BacktestConfig())
    assert result is not None
    runner.shutdown()
