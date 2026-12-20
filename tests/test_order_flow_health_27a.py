"""TASK-27A: order-flow health reporting, watchdog alert, settings."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.core.health import evaluate_readiness
from app.core.watchdog import HealthWatchdog
from app.intelligence.live_order_flow import LiveOrderFlowService


class FakeFeed:
    def __init__(self, state="healthy", **extra):
        self.state = state
        self.extra = extra

    def status_snapshot(self):
        return {"state": self.state, "last_message_age_seconds": 1.0, "consecutive_failures": 0,
                "max_reconnect_attempts": 10, "reconnects_total": 0, "last_error_type": None, **self.extra}

    def start(self): ...
    async def aclose(self): ...


class _Alive:
    def done(self):
        return False


def _service(state, *, consumer=True):
    svc = LiveOrderFlowService(FakeFeed(state))  # type: ignore[arg-type]
    if consumer:
        svc._consumer_task = _Alive()  # type: ignore[assignment]
    return svc


def _check(svc, **settings):
    st = SimpleNamespace(live_order_flow_service=svc)
    cfg = SimpleNamespace(live_order_flow_enabled=True, database_enabled=False, market_data_enabled=False,
                          strategy_monitor_enabled=False, ai_enabled=False, **settings)
    rep = evaluate_readiness(st, cfg)
    return rep, next(c for c in rep.checks if c.name == "order_flow")


@pytest.mark.parametrize("feed_state,expected", [
    ("healthy", "ok"), ("connecting", "warn"), ("reconnecting", "warn"), ("degraded", "warn"),
    ("disconnected", "fail"), ("failed", "fail"),
])
def test_feed_states_map_to_check_states(feed_state, expected):
    rep, chk = _check(_service(feed_state))
    assert chk.state == expected and chk.essential is False
    assert "state=" + feed_state in (chk.detail or "")
    # a dead feed degrades the app but never makes it falsely "healthy"
    assert rep.status == ("healthy" if expected == "ok" else "degraded")
    assert rep.ready is True  # non-essential: does not flip readiness to 503


def test_dead_consumer_with_healthy_feed_is_failed_not_healthy():
    rep, chk = _check(_service("healthy", consumer=False))
    assert chk.state == "fail"
    assert rep.status == "degraded"


def test_disabled_or_absent_service():
    _, chk = _check(None)
    assert chk.state == "disabled"


def test_diagnostics_contain_no_secrets():
    _, chk = _check(_service("failed"))
    low = (chk.detail or "").lower()
    assert "key" not in low.replace("last_error", "") and "secret" not in low and "token" not in low


def test_health_probe_is_synchronous_and_cheap():
    import time
    svc = _service("healthy")
    t = time.perf_counter()
    for _ in range(200):
        svc.health_snapshot()
    assert time.perf_counter() - t < 0.5


class _Alerts:
    def __init__(self):
        self.raised, self.resolved = [], []

    def raise_alert(self, **kw):
        self.raised.append(kw)

    def resolve_alert(self, key):
        self.resolved.append(key)


@pytest.mark.asyncio
async def test_watchdog_alerts_on_failed_feed_and_resolves_on_recovery():
    feed_state = {"s": "failed"}

    def evaluate():
        return _check(_service(feed_state["s"]))[0]

    alerts = _Alerts()
    wd = HealthWatchdog(evaluate=evaluate, alert_service=alerts, interval_seconds=60, unhealthy_after=2)
    await wd.check_once()
    assert alerts.raised == []
    await wd.check_once()
    assert len(alerts.raised) == 1 and alerts.raised[0]["alert_key"] == "system:order_flow"
    await wd.check_once()
    assert len(alerts.raised) == 1  # no re-alert flood
    feed_state["s"] = "healthy"
    await wd.check_once()
    assert alerts.resolved == ["system:order_flow"]


def test_settings_defaults_and_env_overrides(monkeypatch):
    for k in ("LIVE_ORDER_FLOW_ENABLED", "LIVE_ORDER_FLOW_SYMBOLS", "TRADOSPHERE_LIVE_SYMBOLS",
              "TRADOSPHERE_LIVE_ORDER_FLOW"):
        monkeypatch.delenv(k, raising=False)
    d = Settings(_env_file=None)
    assert d.live_order_flow_enabled is True and d.live_order_flow_symbols == "BTCUSD,ETHUSD"
    monkeypatch.setenv("LIVE_ORDER_FLOW_SYMBOLS", "BTCUSD,ETHUSD,XRPUSD")
    monkeypatch.setenv("LIVE_ORDER_FLOW_ENABLED", "false")
    s = Settings(_env_file=None)
    assert s.live_order_flow_symbols.endswith("XRPUSD") and s.live_order_flow_enabled is False
    monkeypatch.delenv("LIVE_ORDER_FLOW_SYMBOLS"); monkeypatch.delenv("LIVE_ORDER_FLOW_ENABLED")
    monkeypatch.setenv("TRADOSPHERE_LIVE_SYMBOLS", "SOLUSD")
    monkeypatch.setenv("TRADOSPHERE_LIVE_ORDER_FLOW", "0")  # legacy names still honoured
    s = Settings(_env_file=None)
    assert s.live_order_flow_symbols == "SOLUSD" and s.live_order_flow_enabled is False


def test_dotenv_file_is_honoured(tmp_path, monkeypatch):
    for k in ("LIVE_ORDER_FLOW_SYMBOLS", "TRADOSPHERE_LIVE_SYMBOLS"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / "t.env"
    env.write_text("LIVE_ORDER_FLOW_SYMBOLS=BTCUSD,XRPUSD\n")
    assert Settings(_env_file=str(env)).live_order_flow_symbols == "BTCUSD,XRPUSD"
