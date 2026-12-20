"""TASK-27A-F: strategy monitor + paper trading across a REAL PostgreSQL connection outage.

Opt-in (``TEST_DATABASE_URL``, database name must contain "test"; the schema is
dropped).  The outage is real: the app talks to PostgreSQL through a local TCP proxy
whose listener and live sockets are torn down, so psycopg sees genuine connection
loss/refusal and later a genuine reconnect.  Verification reads go straight to
PostgreSQL (bypassing the proxy).
"""

from __future__ import annotations

import os
import socket
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from app.alerts.service import AlertService
from app.config import Settings
from app.database.models import PaperOrderRecord, PaperPositionRecord, StrategyEvaluationRecord, SystemAlertRecord
from app.database.session import DatabaseManager, to_sync_sqlalchemy_url
from app.market_data.normalizer import NormalizedCandle
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService
from tests._market_stubs import ticker_at
from tests.test_pre_soak_remediation import _btc_product, _make_valid_setup

_RAW = os.environ.get("TEST_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not _RAW, reason="TEST_DATABASE_URL not set (PostgreSQL tests are opt-in)")

T0 = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)


class TcpProxy:
    def __init__(self, host: str, port: int, listen_port: int) -> None:
        self.target = (host, port)
        self.listen_port = listen_port
        self._srv: socket.socket | None = None
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()

    def start(self) -> None:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.listen_port))
        s.listen(32)
        self._srv = s
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()

    def _accept(self, srv: socket.socket) -> None:
        while True:
            try:
                c, _ = srv.accept()
                u = socket.create_connection(self.target, timeout=5)
            except OSError:
                return
            with self._lock:
                self._conns += [c, u]
            for a, b in ((c, u), (u, c)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    @staticmethod
    def _pump(a: socket.socket, b: socket.socket) -> None:
        try:
            while (d := a.recv(65536)):
                b.sendall(d)
        except OSError:
            pass
        for x in (a, b):
            try:
                x.close()
            except OSError:
                pass

    def sever(self) -> None:
        """Genuine outage: stop listening and kill every live connection."""
        if self._srv is not None:
            self._srv.close()
            self._srv = None
        with self._lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()


@pytest.fixture(scope="module")
def pg() -> dict[str, Any]:
    direct = to_sync_sqlalchemy_url(_RAW)
    u = make_url(direct)
    if u.get_backend_name() != "postgresql" or "test" not in (u.database or "").lower():
        pytest.fail("TEST_DATABASE_URL must be a PostgreSQL database whose name contains 'test'")
    eng = create_engine(direct)
    with eng.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", direct)
    command.upgrade(cfg, "head")
    proxy = TcpProxy(u.host or "127.0.0.1", u.port or 5432, 55433)
    proxy.start()
    via_proxy = u.set(host="127.0.0.1", port=55433).render_as_string(hide_password=False)
    yield {"direct": eng, "via_proxy": via_proxy, "proxy": proxy}
    proxy.sever()
    eng.dispose()


class World:
    def __init__(self, pg: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tag: str) -> None:
        self.pg = pg
        self.proxy: TcpProxy = pg["proxy"]
        self.db = DatabaseManager(enabled=True, database_url=pg["via_proxy"], connect_timeout_seconds=2)
        settings = Settings(_env_file=None, market_data_enabled=False, database_enabled=True, database_url=pg["via_proxy"])
        self.alerts = AlertService(database_manager=self.db)
        self.paper = PaperTradingService(
            database_manager=self.db, alert_service=self.alerts,
            paper_config=PaperTradingConfig(auto_execute_signals=True), utc_now_fn=lambda: T0,
        )
        self.md = MarketDataService(settings=settings, database_manager=self.db)
        self.md._eligible_products = {"BTCUSD": _btc_product()}
        self.monitor = self.new_monitor()
        self.setup = _make_valid_setup("BTCUSD", ts=T0 + timedelta(minutes=15))
        self.eval_calls = 0

        async def fake_eval(*a: Any, **k: Any):
            self.eval_calls += 1
            return self.setup

        async def fake_ticker(symbol: str):
            assert self.setup.entry_zone is not None
            return ticker_at(symbol, self.setup.entry_zone.midpoint)

        monkeypatch.setattr(self.md, "evaluate_strategy", fake_eval)
        monkeypatch.setattr(self.md.rest_client, "get_ticker", fake_ticker)
        self.set_bars(1)

    def new_monitor(self) -> StrategyMonitorService:
        return StrategyMonitorService(market_data_service=self.md, paper_trading_service=self.paper,
                                      alert_service=self.alerts, database_manager=self.db, enabled=True)

    def set_bars(self, n: int) -> None:
        cs = []
        for i in range(n):
            t = T0 + timedelta(minutes=15 * i)
            cs.append(NormalizedCandle(symbol="BTCUSD", resolution="15m", timestamp=t, close_time=t + timedelta(minutes=15),
                                       open=50000.0, high=50300.0, low=49950.0, close=50200.0, volume=100.0,
                                       is_complete=True, is_future=False))
        self.md.stream_manager.hydrate_confirmed_candles("BTCUSD", "15m", cs)

    def counts(self) -> dict[str, int]:
        with self.pg["direct"].connect() as c:
            return {
                "orders": c.execute(select(func.count()).select_from(PaperOrderRecord)).scalar_one(),
                "positions": c.execute(select(func.count()).select_from(PaperPositionRecord)).scalar_one(),
                "evaluations": c.execute(select(func.count()).select_from(StrategyEvaluationRecord)).scalar_one(),
            }

    def outage(self) -> None:
        self.proxy.sever()

    def restore(self) -> None:
        self.proxy.start()
        self.db._last_checked_at = None  # allow an immediate re-probe (the 5 s probe throttle is not under test)

    def close(self) -> None:
        self.db.close()


def _clean(pg):
    with pg["direct"].begin() as c:
        for t in ("paper_fills", "paper_orders", "paper_positions", "paper_accounts", "risk_events",
                  "strategy_evaluations", "system_alerts"):
            c.execute(text(f"DELETE FROM {t}"))


@pytest.fixture
def w(pg, monkeypatch):
    _clean(pg)
    world = World(pg, monkeypatch, "x")
    assert world.db.connect().connected
    yield world
    if world.proxy._srv is None:
        world.proxy.start()
    world.close()


@pytest.mark.asyncio
async def test_healthy_path_persists_one_evaluation_and_one_paper_order(w):
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None
    c = w.counts()
    assert c == {"orders": 1, "positions": 1, "evaluations": 1}, c
    assert w.monitor.get_status().db_degraded is False


@pytest.mark.asyncio
async def test_signal_first_seen_during_real_outage_is_deferred_then_executed_exactly_once(w):
    w.outage()
    for _ in range(5):  # repeated polls during the outage: no processing, no persistence, no duplicates
        assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is None
    st = w.monitor.get_status()
    assert st.db_degraded and st.db_deferred_evaluations_total == 1 and "DEFERRED" in (st.degraded_mode_note or "")
    # the first poll may run the (pure) strategy computation before the stale connection state is
    # detected; nothing may be recorded, counted as accepted/rejected, or executed
    assert w.eval_calls <= 1 and st.accepted_signals_total == 0 and st.paper_executions_total == 0
    assert st.rejected_signals_total == 0 and st.evaluations_total == 0
    assert w.counts() == {"orders": 0, "positions": 0, "evaluations": 0}
    w.restore()
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None
    assert w.monitor.get_status().db_degraded is False
    assert w.counts() == {"orders": 1, "positions": 1, "evaluations": 1}
    # polling again after recovery must not reprocess the same bar
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is None
    assert w.counts() == {"orders": 1, "positions": 1, "evaluations": 1}
    assert w.eval_calls <= 2  # at most: one pre-detection computation + the real post-recovery evaluation


@pytest.mark.asyncio
async def test_outage_after_execution_then_new_bar_after_recovery_creates_no_duplicate_order(w):
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None
    before = w.counts()
    w.set_bars(2)                      # next bar closes while the DB is gone
    w.outage()
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is None
    assert w.counts() == before        # nothing lost, nothing half-written
    w.restore()
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None
    after = w.counts()
    assert after["orders"] == before["orders"] == 1 and after["positions"] == 1  # same sweep => no second order
    assert after["evaluations"] == 2   # the new bar IS evaluated and recorded exactly once
    assert w.monitor.get_status().duplicate_signals_suppressed == 1


@pytest.mark.asyncio
async def test_monitor_restart_after_recovery_is_idempotent_via_database(w):
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None
    w.outage(); w.restore()
    fresh = w.new_monitor()            # simulates a process restart: in-memory dedupe state is gone
    assert await fresh.evaluate_once(symbol="BTCUSD", resolution="15m") is None
    assert fresh.get_status().duplicate_evals_skipped == 1
    assert w.counts() == {"orders": 1, "positions": 1, "evaluations": 1}


@pytest.mark.asyncio
async def test_paper_execution_during_outage_is_refused_not_lost_and_idempotent_after(w):
    kw: dict[str, Any] = dict(
        idempotency_key="outage-1", symbol="BTCUSD", direction="LONG", entry_price=Decimal("50050"),
        stop_loss=Decimal("49500"), targets=[{"label": "tp_1", "price": "51000"}],
        product=_btc_product(), market_price=Decimal("50000"))
    w.outage()
    try:
        out = w.paper.execute_proposal(**kw)
        refused = not out.executed          # service reports a refusal outcome ...
        detail = out.message
    except Exception as exc:                # ... or raises a database error; both are acceptable, silence is not
        refused, detail = True, type(exc).__name__
    assert refused, "execution must not appear to succeed while the DB is down"
    assert detail
    assert w.counts()["orders"] == 0
    w.restore()
    first = w.paper.execute_proposal(**kw)
    second = w.paper.execute_proposal(**kw)
    assert first.executed and second.idempotent_replay
    assert w.counts()["orders"] == 1


@pytest.mark.asyncio
async def test_repeated_flaps_do_not_accumulate_tasks_or_duplicate_records(w):
    tasks_before = len(__import__("asyncio").all_tasks())
    for _ in range(3):
        w.outage()
        await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m")
        w.restore()
    assert await w.monitor.evaluate_once(symbol="BTCUSD", resolution="15m") is not None
    assert w.counts() == {"orders": 1, "positions": 1, "evaluations": 1}
    assert len(__import__("asyncio").all_tasks()) == tasks_before
