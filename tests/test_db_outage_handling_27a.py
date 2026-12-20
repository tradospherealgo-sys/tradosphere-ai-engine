"""TASK-27A: PostgreSQL outage handling in the strategy monitor (SQLite stand-in
for the real DB; the outage is simulated at DatabaseManager.aensure_connected).

BLOCKED (needs a real PostgreSQL server, not available on this host): real
psycopg connection-loss/recovery behaviour.  These tests prove the monitor's
control flow, not the driver's.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.alerts.service import AlertService
from app.config import Settings
from app.database.session import DatabaseStatus
from app.market_data.normalizer import NormalizedCandle
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService
from tests.test_pre_soak_remediation import _btc_product, _make_valid_setup, _upgrade_sqlite

T0 = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)


def _candle(i: int) -> NormalizedCandle:
    t = T0 + timedelta(minutes=15 * i)
    return NormalizedCandle(symbol="BTCUSD", resolution="15m", timestamp=t, close_time=t + timedelta(minutes=15),
                            open=50000.0, high=50300.0, low=49950.0, close=50200.0, volume=100.0,
                            is_complete=True, is_future=False)


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auto_execute: bool = False) -> None:
        _, self.db = _upgrade_sqlite(tmp_path, "outage.db")
        settings = Settings(_env_file=None, market_data_enabled=False, database_enabled=True,
                            database_url=f"sqlite:///{tmp_path / 'outage.db'}")
        self.alerts = AlertService(database_manager=self.db)
        self.paper = PaperTradingService(database_manager=self.db, alert_service=self.alerts,
                                         paper_config=PaperTradingConfig(auto_execute_signals=auto_execute),
                                         utc_now_fn=lambda: T0)
        self.md = MarketDataService(settings=settings, database_manager=self.db)
        self.md._eligible_products = {"BTCUSD": _btc_product()}
        self.monitor = StrategyMonitorService(market_data_service=self.md, paper_trading_service=self.paper,
                                              alert_service=self.alerts, database_manager=self.db, enabled=True)
        self.eval_calls = 0
        self.db_up = True
        setup = _make_valid_setup("BTCUSD", ts=T0 + timedelta(minutes=15))

        async def fake_eval(*a: Any, **k: Any):
            self.eval_calls += 1
            return setup

        monkeypatch.setattr(self.md, "evaluate_strategy", fake_eval)
        orig = self.db.aensure_connected

        async def toggled(*, min_probe_interval_seconds: float = 5.0) -> DatabaseStatus:
            if not self.db_up:
                return DatabaseStatus(enabled=True, connected=False, status="unavailable",
                                      dialect="sqlite", last_error="OperationalError")
            return await orig(min_probe_interval_seconds=min_probe_interval_seconds)

        monkeypatch.setattr(self.db, "aensure_connected", toggled)
        self.set_bars(1)

    def set_bars(self, n: int) -> None:
        self.md.stream_manager.hydrate_confirmed_candles("BTCUSD", "15m", [_candle(i) for i in range(n)])


@pytest.fixture
def h(tmp_path, monkeypatch):
    x = Harness(tmp_path, monkeypatch)
    yield x
    x.db.close()


@pytest.mark.asyncio
async def test_database_available_evaluates_and_is_not_degraded(h):
    res = await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m")
    assert res is not None and h.eval_calls == 1
    st = h.monitor.get_status()
    assert st.db_degraded is False and st.degraded_mode_note is None and st.db_deferred_evaluations_total == 0


@pytest.mark.asyncio
async def test_database_unavailable_at_startup_defers_and_discloses(h, caplog):
    h.db_up = False
    caplog.set_level(logging.INFO)
    assert await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is None
    assert h.eval_calls == 0, "no half-processing while the DB is down"
    st = h.monitor.get_status()
    assert st.db_degraded and st.db_outage_since is not None
    assert "DEFERRED" in (st.degraded_mode_note or "") and st.last_error == st.degraded_mode_note
    assert st.accepted_signals_total == st.rejected_signals_total == st.evaluations_total == 0
    assert st.db_deferred_evaluations_total == 1
    assert st.tracked_streams == {}, "deferred bar must not be marked evaluated"


@pytest.mark.asyncio
async def test_outage_mid_run_then_recovery_processes_exactly_once(h, caplog):
    caplog.set_level(logging.INFO)
    assert await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None  # bar0 ok
    h.set_bars(2)
    h.db_up = False
    assert await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is None
    assert h.monitor.get_status().db_degraded
    h.db_up = True
    assert await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None  # bar1 after recovery
    st = h.monitor.get_status()
    assert st.db_degraded is False and st.degraded_mode_note is None
    # same bar again -> deduplicated, no duplicate processing after recovery
    assert await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is None
    assert h.eval_calls == 2
    assert st.evaluations_total == 2
    assert sum("PostgreSQL recovered" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.asyncio
async def test_repeated_failures_do_not_flood_logs_or_inflate_counters(h, caplog):
    h.db_up = False
    caplog.set_level(logging.WARNING)
    for _ in range(100):
        await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m")
    msgs = [r for r in caplog.records if "PostgreSQL unavailable" in r.getMessage()]
    assert len(msgs) == 1, f"expected throttled logging, got {len(msgs)}"
    assert h.monitor.get_status().db_deferred_evaluations_total == 1
    assert h.eval_calls == 0


@pytest.mark.asyncio
async def test_recovery_cycle_does_not_spawn_background_tasks(h):
    before = len(asyncio.all_tasks())
    for up in (False, True, False, True):
        h.db_up = up
        await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m", force=False)
    assert len(asyncio.all_tasks()) == before


@pytest.mark.asyncio
async def test_forced_evaluation_path_unchanged_during_outage(h):
    h.db_up = False
    res = await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m", force=True)
    assert res is not None  # manual/forced call keeps the pre-existing contract


def test_log_throttle_unit():
    from app.core.log_throttle import LogThrottle

    t = [0.0]
    lt = LogThrottle(10, clock=lambda: t[0])
    assert lt.allow("k") == (True, 0)
    assert lt.allow("k") == (False, 0) and lt.allow("k") == (False, 0)
    t[0] = 11
    assert lt.allow("k") == (True, 2)
    lt.reset("k")
    assert lt.allow("k") == (True, 0)


@pytest.mark.asyncio
async def test_persistence_worker_outage_logging_is_throttled_and_recovery_reported(h, caplog):
    caplog.set_level(logging.INFO)
    h.db_up = False
    for _ in range(50):
        assert await h.md._run_db_write(lambda: None) is False
    fails = [r for r in caplog.records if "Database persistence failed" in r.getMessage()]
    assert len(fails) == 1
    assert h.md._db_failed_writes == 50 and h.md._db_sync_needed is True  # failures still counted, not hidden
    h.db_up = True
    assert await h.md._run_db_write(lambda: None) is True
    assert sum("persistence recovered" in r.getMessage() for r in caplog.records) == 1
