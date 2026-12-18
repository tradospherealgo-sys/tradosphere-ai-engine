"""Targeted regression tests for Task 18B pre-soak reliability remediation."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import httpx
import pytest

from tests._market_stubs import ticker_at
from app.alerts.service import AlertService
from app.config import Settings
from app.database.models import PaperOrderRecord, PaperPositionRecord
from app.database.repositories import MarketDataRepository, StrategyRepository
from app.database.session import DatabaseManager, DatabaseStatus, DatabaseUnavailableError
from app.exchange.delta_rest import DeltaRestClient, DeltaRestError
from app.exchange.delta_ws import DeltaPublicWsClient, WsReconnectedEvent
from app.exchange.schemas import DeltaProduct, InstrumentKind
from app.main import create_app
from app.market_data.normalizer import NormalizedCandle, NormalizedWsCandle
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.risk.schemas import RiskConfig
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService
from app.strategy.schemas import (
    ConfluenceEvidence,
    DataQualityReport,
    EntryZone,
    MultiTimeframeEmaAlignment,
    TargetLevel,
    TimeframeEmaState,
    TradeSetup,
)
from tests.test_delta_ws import FakeWebSocket, _ws_candle_json


def _upgrade_sqlite(tmp_path: Path, name: str) -> tuple[str, DatabaseManager]:
    db_path = tmp_path / name
    db_url = f"sqlite:///{db_path.as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(enabled=True, database_url=db_url)
    st = db.connect()
    assert st.connected
    return db_url, db


def _btc_product() -> DeltaProduct:
    return DeltaProduct.model_validate(
        {
            "id": 27,
            "symbol": "BTCUSD",
            "contract_type": "perpetual_futures",
            "state": "live",
            "trading_status": "operational",
            "tick_size": "0.5",
            "contract_value": "0.001",
            "minimum_quantity": "1",
            "quantity_step": "1",
            "underlying_asset": {"symbol": "BTC"},
            "quoting_asset": {"symbol": "USD"},
            "settling_asset": {"symbol": "USD"},
        }
    )


def _make_valid_setup(symbol: str = "BTCUSD", *, ts: datetime) -> TradeSetup:
    return TradeSetup(
        instrument=symbol,
        market_type=InstrumentKind.PERPETUAL,
        is_underlying_only=True,
        direction="LONG",
        relevant_timeframe="15m",
        setup_timestamp=ts,
        entry_zone=EntryZone(low=50000.0, high=50100.0),
        stop_loss=49500.0,
        targets=[TargetLevel(label="tp_1", price=51000.0, risk_reward=1.72)],
        risk_reward=1.72,
        evidence=None,
        data_quality=DataQualityReport(
            is_valid=True,
            evaluation_time=ts,
            rejection_reasons=[],
        ),
        rejection_reasons=[],
    )


# ---------------------------------------------------------------------------
# 1 & 2. Async DB Connection Check & Monitoring During DB Outage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_monitoring_status_uses_async_db_check_and_handles_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "mon_async.db")
    try:
        settings = Settings(
            _env_file=None,
            market_data_enabled=False,
            database_enabled=True,
            database_url=db_url,
        )
        paper = PaperTradingService(database_manager=db)
        md = MarketDataService(settings=settings, database_manager=db)
        monitor = StrategyMonitorService(
            market_data_service=md,
            paper_trading_service=paper,
            database_manager=db,
            enabled=True,
        )
        app = create_app(settings=settings, database_manager=db, market_data_service=md)
        app.state.database_manager = db
        app.state.paper_trading_service = paper
        app.state.strategy_monitor = monitor

        sync_calls_on_event_loop = 0
        async_calls = 0
        orig_ensure = db.ensure_connected
        orig_aensure = db.aensure_connected
        loop_thread_id: int | None = None

        import threading

        def tracked_sync(*, min_probe_interval_seconds: float = 5.0) -> DatabaseStatus:
            nonlocal sync_calls_on_event_loop
            if loop_thread_id is not None and threading.get_ident() == loop_thread_id:
                sync_calls_on_event_loop += 1
            return orig_ensure(min_probe_interval_seconds=min_probe_interval_seconds)

        async def tracked_async(*, min_probe_interval_seconds: float = 5.0) -> DatabaseStatus:
            nonlocal async_calls
            async_calls += 1
            return await orig_aensure(min_probe_interval_seconds=min_probe_interval_seconds)

        loop_thread_id = threading.get_ident()
        monkeypatch.setattr(db, "ensure_connected", tracked_sync)
        monkeypatch.setattr(db, "aensure_connected", tracked_async)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as ac:
            resp = await ac.get("/monitoring/status")
            assert resp.status_code == 200
            assert async_calls >= 1
            assert sync_calls_on_event_loop == 0

            # Simulate genuine DB outage -> GET /monitoring/status still succeeds cleanly without event-loop blocking
            monkeypatch.setattr(
                db,
                "ping",
                lambda: DatabaseStatus(
                    enabled=True,
                    connected=False,
                    status="unavailable",
                    dialect="sqlite",
                    last_error="OperationalError",
                ),
            )
            db._connected = False
            db._last_checked_at = None

            outage_resp = await ac.get("/monitoring/status")
            assert outage_resp.status_code == 200
            body = outage_resp.json()
            assert body["last_error"] is not None
            assert sync_calls_on_event_loop == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Concurrent Paper-Order Submissions Respect Position & Idempotency Limits
# ---------------------------------------------------------------------------


def test_concurrent_paper_order_submissions_enforce_limits_and_idempotency(
    tmp_path: Path,
) -> None:
    _, db = _upgrade_sqlite(tmp_path, "paper_conc.db")
    prod = _btc_product()
    t0 = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)
    try:
        paper = PaperTradingService(
            database_manager=db,
            risk_config=RiskConfig(
                max_open_positions=2,
                max_total_exposure_pct=Decimal("1.0"),
                max_exposure_per_instrument_pct=Decimal("1.0"),
                max_exposure_per_underlying_pct=Decimal("1.0"),
                cooldown_minutes_between_trades=0,
                cooldown_minutes_after_loss=0,
            ),
            paper_config=PaperTradingConfig(starting_balance=Decimal("50000")),
            utc_now_fn=lambda: t0,
        )

        def submit_distinct(idx: int) -> Any:
            return paper.execute_proposal(
                idempotency_key=f"conc-distinct-{idx}",
                symbol="BTCUSD",
                direction="LONG",
                entry_price=Decimal("50000"),
                stop_loss=Decimal("49000"),
                targets=[{"label": "tp_1", "price": "51800"}],
                product=prod,
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(submit_distinct, range(6)))

        executed_count = sum(1 for o in outcomes if o.executed)
        assert executed_count == 2  # Never exceeds max_open_positions=2

        with db.session() as sess:
            open_pos = list(
                sess.query(PaperPositionRecord).filter(PaperPositionRecord.status == "OPEN").all()
            )
            assert len(open_pos) == 2

        # Concurrent identical idempotency key executes at most once and replays cleanly
        def submit_same(_: int) -> Any:
            return paper.execute_proposal(
                idempotency_key="conc-same-key",
                symbol="BTCUSD",
                direction="LONG",
                entry_price=Decimal("50000"),
                stop_loss=Decimal("49000"),
                targets=[{"label": "tp_1", "price": "51800"}],
                product=prod,
            )

        # Reset balance & raise open-positions limit so idempotency race starts from clean state
        paper.reset_account(starting_balance=Decimal("100000"))
        paper.update_configs(
            risk_config=RiskConfig(
                max_open_positions=5,
                max_total_exposure_pct=Decimal("1.0"),
                max_exposure_per_instrument_pct=Decimal("1.0"),
                max_exposure_per_underlying_pct=Decimal("1.0"),
                cooldown_minutes_between_trades=0,
                cooldown_minutes_after_loss=0,
            )
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            same_outcomes = list(pool.map(submit_same, range(4)))

        assert sum(1 for o in same_outcomes if o.executed and not o.idempotent_replay) == 1
        assert all(o.executed for o in same_outcomes)
        with db.session() as sess:
            orders = (
                sess.query(PaperOrderRecord)
                .filter(PaperOrderRecord.idempotency_key == "conc-same-key")
                .all()
            )
            assert len(orders) == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4 & 5. Evaluation & Alert Persistence Failures in StrategyMonitor
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_strategy_monitor_halts_accepted_signal_on_eval_persist_failure_and_guards_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "mon_fail.db")
    t0 = datetime(2026, 9, 5, 9, 0, tzinfo=timezone.utc)
    try:
        settings = Settings(
            _env_file=None,
            market_data_enabled=False,
            database_enabled=True,
            database_url=db_url,
        )
        alerts = AlertService(database_manager=db)
        paper = PaperTradingService(
            database_manager=db,
            alert_service=alerts,
            paper_config=PaperTradingConfig(auto_execute_signals=True),
            utc_now_fn=lambda: t0,
        )
        md = MarketDataService(settings=settings, database_manager=db)
        prod = _btc_product()
        md._eligible_products = {"BTCUSD": prod}
        md.stream_manager.hydrate_confirmed_candles(
            "BTCUSD",
            "15m",
            [
                NormalizedCandle(
                    symbol="BTCUSD",
                    resolution="15m",
                    timestamp=t0,
                    close_time=t0 + timedelta(minutes=15),
                    open=50000.0,
                    high=50300.0,
                    low=49950.0,
                    close=50200.0,
                    volume=100.0,
                    is_complete=True,
                    is_future=False,
                )
            ],
        )

        monitor = StrategyMonitorService(
            market_data_service=md,
            paper_trading_service=paper,
            alert_service=alerts,
            database_manager=db,
            enabled=True,
        )

        valid_setup = _make_valid_setup("BTCUSD", ts=t0 + timedelta(minutes=15))

        async def fake_eval(*args: Any, **kwargs: Any) -> TradeSetup:
            return valid_setup

        assert valid_setup.entry_zone is not None
        live_px = valid_setup.entry_zone.midpoint

        async def fake_ticker(symbol: str) -> Any:
            return ticker_at(symbol, live_px)

        monkeypatch.setattr(md, "evaluate_strategy", fake_eval)
        monkeypatch.setattr(md.rest_client, "get_ticker", fake_ticker)

        # Force evaluation persistence failure
        def boom_record(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated eval write failure")

        monkeypatch.setattr(StrategyRepository, "record_evaluation", boom_record)

        res1 = await monitor.evaluate_once(symbol="BTCUSD", resolution="15m")
        assert res1 is not None
        assert monitor._paper_executions_total == 0
        assert monitor._accepted_signals_total == 0
        assert monitor._paper_rejections_total == 1
        assert "Evaluation persistence failed" in (monitor._last_error or "")
        positions, total_pos = paper.list_positions()
        assert total_pos == 0 and positions == []
        # Key must NOT be permanently suppressed when persistence failed
        assert len(monitor._eval_keys_seen) == 0

        # Restore persistence, but fail AlertService inside _handle_accepted_signal & _handle_rejected_signal
        monkeypatch.undo()
        monkeypatch.setattr(md, "evaluate_strategy", fake_eval)
        monkeypatch.setattr(md.rest_client, "get_ticker", fake_ticker)

        def boom_alert(*args: Any, **kwargs: Any) -> Any:
            raise DatabaseUnavailableError("alert DB down")

        monkeypatch.setattr(alerts, "raise_alert", boom_alert)
        monkeypatch.setattr(alerts, "resolve_alert", boom_alert)

        res2 = await monitor.evaluate_once(symbol="BTCUSD", resolution="15m")
        assert res2 is not None
        # Worker survived alert persistence failure and executed paper order cleanly
        assert monitor._accepted_signals_total == 1
        assert monitor._paper_executions_total == 1

        rejected_setup = valid_setup.model_copy(
            update={
                "direction": "NO_TRADE",
                "entry_zone": None,
                "stop_loss": None,
                "targets": [],
                "data_quality": DataQualityReport(
                    is_valid=False,
                    evaluation_time=t0 + timedelta(minutes=30),
                    rejection_reasons=["stale"],
                ),
            }
        )

        async def fake_eval_rejected(*args: Any, **kwargs: Any) -> TradeSetup:
            return rejected_setup

        monkeypatch.setattr(md, "evaluate_strategy", fake_eval_rejected)
        res3 = await monitor.evaluate_once(symbol="BTCUSD", resolution="15m", force=True)
        assert res3 is not None
        assert "Rejected signal alert persistence failed" in (monitor._last_error or "")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6 & 7. Empty-DB Cold-Start Backfill & Empty Discovery Retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cold_start_empty_db_backfill_and_empty_discovery_retry(
    tmp_path: Path,
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "cold_start.db")
    base_ts = 1797343800  # aligned 5m timestamp
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/v2/products":
            calls += 1
            if calls == 1:
                # Initially only an expired/spot product -> 0 eligible perpetuals
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "result": [
                            {
                                "id": 999,
                                "symbol": "BTCUSD_SPOT",
                                "contract_type": "spot",
                                "state": "live",
                                "trading_status": "operational",
                            }
                        ],
                        "meta": {"after": None},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [_btc_product().model_dump(mode="json")],
                    "meta": {"after": None},
                },
            )
        if request.url.path == "/v2/history/candles":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "time": base_ts,
                            "open": 50000.0,
                            "high": 50200.0,
                            "low": 49900.0,
                            "close": 50100.0,
                            "volume": 120.0,
                        }
                    ],
                },
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(base_url="https://mock.delta", transport=httpx.MockTransport(handler))
    ws_client = DeltaPublicWsClient(
        connect_fn=lambda _: asyncio.sleep(0, result=FakeWebSocket()),  # type: ignore[arg-type]
        heartbeat_interval=60.0,
        stale_feed_timeout=None,
    )
    settings = Settings(
        _env_file=None,
        database_enabled=True,
        database_url=db_url,
        market_data_daily_enabled=False,
        market_data_symbols=["BTCUSD"],
        market_data_resolutions=["5m"],
    )
    now_dt = datetime.fromtimestamp(base_ts + 600, tz=timezone.utc)
    md = MarketDataService(
        settings=settings,
        rest_client=DeltaRestClient(base_url="https://mock.delta", client=http, max_retries=0),
        ws_client=ws_client,
        database_manager=db,
        utc_now_fn=lambda: now_dt,
        discovery_retry_interval_seconds=0.02,
    )
    try:
        await md.start()
        # First pass found empty eligible perpetuals -> stays in retryable degraded discovery state
        assert md._rest_discovery_ok is False
        assert md._discovery_task is not None

        for _ in range(40):
            if md._rest_discovery_ok is True:
                break
            await asyncio.sleep(0.02)

        assert md._rest_discovery_ok is True
        assert md.subscribed_symbols == ["BTCUSD"]
        # Empty DB (hydrated == 0) still triggered initial REST backfill & persisted confirmed candle!
        confirmed = md.stream_manager.get_confirmed_candles("BTCUSD", "5m")
        assert len(confirmed) == 1
        assert int(confirmed[0].timestamp.timestamp()) == base_ts

        with db.session() as sess:
            db_candles, total = MarketDataRepository.get_candles(
                sess, symbol="BTCUSD", resolution="5m", include_provisional=False
            )
            assert total == 1 and len(db_candles) == 1
    finally:
        await md.stop()
        await http.aclose()
        db.close()


# ---------------------------------------------------------------------------
# 8. Stale WebSocket Feed Detection & Non-Null Config Default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_ws_feed_default_and_detection_reconnect() -> None:
    default_settings = Settings(_env_file=None)
    assert default_settings.ws_stale_feed_timeout_seconds == 120.0

    # WS sends ack and pongs, but zero candle frames -> triggers DeltaWsStaleFeedError reconnect
    ack = '{"type":"subscriptions","channels":[{"name":"candlestick_5m","symbols":["BTCUSD"]}]}'
    socks: list[FakeWebSocket] = []

    async def connect_fn(_: str) -> FakeWebSocket:
        ws = FakeWebSocket([ack], auto_pong=True)
        socks.append(ws)
        if len(socks) >= 2:
            # Second socket sends a live candle so reconnect recovers cleanly
            ws.push(
                _ws_candle_json(
                    sy="BTCUSD",
                    res="5m",
                    cst=1797343800_000_000,
                    ts=1797343850_000_000,
                    o=50000.0,
                    h=50200.0,
                    l=49950.0,
                    c=50150.0,
                )
            )
        return ws

    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=0.05,
        pong_timeout=0.5,
        stale_feed_timeout=0.08,
        initial_feed_grace_period=0.0,
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.005,
        jitter_factor=0.0,
    )
    try:
        await client.subscribe_candles(["BTCUSD"], ["5m"])
        client.start()
        reconnected = False
        for _ in range(20):
            ev = await client.next_event(timeout=1.5)
            if isinstance(ev, WsReconnectedEvent):
                reconnected = True
                break
        assert reconnected is True
        assert client._reconnect_count >= 1
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 9 & 10. Options/AI Route Error Handling & Backtest Gap-Fill Failure Reporting
# ---------------------------------------------------------------------------


def test_options_ai_and_backtest_gap_fill_error_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "route_errs.db")
    try:
        settings = Settings(
            _env_file=None,
            database_enabled=True,
            database_url=db_url,
            market_data_enabled=False,
        )
        app = create_app(settings=settings, database_manager=db)

        class BrokenOptionsService:
            async def analyze_chain(self, **kwargs: Any) -> Any:
                raise RuntimeError("unexpected options boom")

            async def analyze_single_contract(self, symbol: str) -> Any:
                raise ValueError("bad option ticker format")

            async def aclose(self) -> None:
                return None

        class BrokenAiService:
            async def analyze_symbol(self, *args: Any, **kwargs: Any) -> Any:
                raise DeltaRestError("secret sk-leak-test should be redacted on exchange outage")

        app.state.options_service = BrokenOptionsService()
        app.state.ai_service = BrokenAiService()

        def failing_rest_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="exchange down")

        http = httpx.AsyncClient(
            base_url="https://mock.delta", transport=httpx.MockTransport(failing_rest_handler)
        )
        md = MarketDataService(
            settings=settings,
            rest_client=DeltaRestClient(base_url="https://mock.delta", client=http, max_retries=0),
            database_manager=db,
        )
        app.state.market_data_service = md

        try:
            with TestClient(app) as client:
                opt_resp = client.get("/options/chain", params={"underlying_symbol": "BTC"})
                assert opt_resp.status_code == 503
                assert "Options analytics unavailable" in opt_resp.json()["detail"]

                single_resp = client.post(
                    "/options/analyze-contract", json={"symbol": "C-BTC-50000-250926"}
                )
                assert single_resp.status_code == 422

                ai_resp = client.post("/ai/analyze", json={"symbol": "BTCUSD"})
                assert ai_resp.status_code == 503
                assert "sk-leak-test" not in ai_resp.text
                assert "[REDACTED]" in ai_resp.json()["detail"]

                # Insufficient candles after REST gap-fill failure -> clean 503 instead of silent drop
                bt_fail_resp = client.post(
                    "/backtests/run",
                    json={
                        "symbol": "BTCUSD",
                        "trigger_timeframe": "15m",
                        "lookback_days": 2,
                        "train_ratio": None,
                        "fetch_missing_from_exchange": True,
                    },
                )
                assert bt_fail_resp.status_code == 503
                assert "gap-fill failure" in bt_fail_resp.json()["detail"].lower()
        finally:
            asyncio.run(http.aclose())
    finally:
        db.close()


@pytest.mark.asyncio
async def test_ai_analyze_handles_buffered_confirmed_and_provisional_candles() -> None:
    from app.ai.service import AiResearchService

    t0 = datetime(2026, 9, 5, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=15)
    settings = Settings(_env_file=None, database_enabled=False, market_data_enabled=False, ai_enabled=False)
    md = MarketDataService(settings=settings, utc_now_fn=lambda: t1 + timedelta(minutes=5))
    md.stream_manager.hydrate_confirmed_candles(
        "BTCUSD",
        "15m",
        [
            NormalizedCandle(
                symbol="BTCUSD",
                resolution="15m",
                timestamp=t0,
                close_time=t1,
                open=50000.0,
                high=50200.0,
                low=49900.0,
                close=50100.0,
                volume=100.0,
                is_complete=True,
                is_future=False,
            )
        ],
    )
    t2 = t1 + timedelta(minutes=2)
    ws_candle = NormalizedWsCandle(
        symbol="BTCUSD",
        resolution="15m",
        timestamp=t1,
        close_time=t1 + timedelta(minutes=15),
        open=50100.0,
        high=50150.0,
        low=50050.0,
        close=50120.0,
        volume=12.0,
        update_timestamp=t2,
        candle_start_us=int(t1.timestamp() * 1_000_000),
        update_timestamp_us=int(t2.timestamp() * 1_000_000),
        is_complete=False,
    )
    md.stream_manager.ingest_ws_candle(ws_candle)

    ai_svc = AiResearchService(settings=settings, market_data_service=md)
    report = await ai_svc.analyze_symbol("BTCUSD", trigger_timeframe="15m", include_ai=False)
    assert report.symbol == "BTCUSD"
    confirmed_fact = next(f for f in report.facts if "15m Latest Confirmed Candle" in f.label)
    assert confirmed_fact.timestamp == t0
    prov_fact = next(f for f in report.facts if "15m Provisional Candle" in f.label)
    assert prov_fact.timestamp == t1
