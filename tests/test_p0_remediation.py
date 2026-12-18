"""Comprehensive regression tests for Task 17 P0 remediation (P0-A through P0-F)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy.exc import IntegrityError, OperationalError
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from tests._market_stubs import StaticTickerRest, ticker_response_json
from app.ai.provider import AiProviderError, AiProviderRegistry, GeminiProvider
from app.ai.service import AiResearchService
from app.alerts.service import AlertService
from app.config import Settings
from app.core.telemetry import SystemTelemetryService
from app.database.models import PaperAccountRecord
from app.database.session import DatabaseManager, DatabaseUnavailableError
from app.derivatives.options_analytics import OptionsAnalyticsService
from app.exchange.delta_rest import DeltaRestClient
from app.exchange.delta_ws import (
    DeltaPublicWsClient,
    DeltaWsReconnectExhaustedError,
    WsCandleEvent,
)
from app.exchange.schemas import DeltaProduct, InstrumentKind
from app.main import create_app
from app.market_data.normalizer import RESOLUTION_SECONDS, NormalizedCandle
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.risk.schemas import RiskConfig
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService
from app.strategy.schemas import (
    ConfluenceEvidence,
    DailyPivotLevels,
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
    db.connect()
    return db_url, db


def _btc_product(
    *,
    tick_size: str = "0.1",
    contract_value: str = "0.001",
    product_specs: dict[str, Any] | None = None,
) -> DeltaProduct:
    return DeltaProduct.model_validate(
        {
            "id": 101,
            "symbol": "BTCUSD",
            "contract_type": "perpetual_futures",
            "state": "live",
            "trading_status": "operational",
            "tick_size": tick_size,
            "contract_value": contract_value,
            "product_specs": product_specs,
            "underlying_asset": {"symbol": "BTC"},
        }
    )


def _raw_candles(symbol: str, res: str, count: int, end_open: datetime) -> list[dict[str, Any]]:
    step = RESOLUTION_SECONDS[res]  # type: ignore[index]
    end_s = int(end_open.timestamp())
    start_s = end_s - (count - 1) * step
    bars: list[dict[str, Any]] = []
    for i in range(count):
        px = 50000.0 + i * 25.0
        bars.append(
            {
                "time": start_s + i * step,
                "open": px - 5.0,
                "high": px + 30.0,
                "low": px - 25.0,
                "close": px,
                "volume": 100.0,
            }
        )
    return bars


# ---------------------------------------------------------------------------
# P0-A: Trading Execution Integrity
# ---------------------------------------------------------------------------


def test_p0_a_cross_timeframe_historical_bar_dedup_qty_step_and_missing_spec(
    tmp_path: Path,
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "p0a.db")
    t_entry = datetime(2026, 9, 1, 12, 5, tzinfo=timezone.utc)

    prod_step10 = _btc_product(
        tick_size="0.5",
        contract_value="0.001",
        product_specs={"minimum_order_size": "10", "quantity_step": "10"},
    )
    svc = PaperTradingService(
        database_manager=db,
        risk_config=RiskConfig(
            risk_per_trade_pct=Decimal("0.02"),
            max_exposure_per_instrument_pct=Decimal("0.80"),
        ),
        paper_config=PaperTradingConfig(
            starting_balance=Decimal("10000"),
            fee_rate=Decimal("0"),
            slippage_bps=Decimal("0"),
            partial_exit_ratio=Decimal("0.33"),
            move_stop_to_breakeven_after_tp1=False,
        ),
        utc_now_fn=lambda: t_entry,
    )
    try:
        # 1. Missing product spec MUST fail closed
        missing = svc.execute_proposal(
            idempotency_key="missing-spec-1",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[{"label": "tp_1", "price": "51500"}],
            product=None,
        )
        assert missing.executed is False
        assert "missing" in missing.message.lower()

        # 2. Client key at max 128 chars fits TradeJournalRecord("paper:"+...) cleanly without DataError
        #    Note: max_total_exposure_pct=0.80 yields $8000 max notional -> 160 units at 50k.
        long_key = "k" * 128
        opened = svc.execute_proposal(
            idempotency_key=long_key,
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[
                {"label": "tp_1", "price": "51500", "risk_reward": "1.5"},
                {"label": "tp_2", "price": "53000", "risk_reward": "3.0"},
            ],
            product=prod_step10,
        )
        assert opened.executed is True
        assert opened.position is not None
        assert opened.position.initial_quantity == Decimal("100")

        # 3. Historical 4h bar closing BEFORE position opened_at (12:00 <= 12:05) must NOT touch position
        svc.process_market_bar(
            symbol="BTCUSD",
            high_price=Decimal("55000"),
            low_price=Decimal("40000"),
            close_price=Decimal("45000"),
            bar_timestamp=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            bar_open_time=datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc),
        )
        # Boundary timestamp bar_close == opened_at (12:05 == 12:05) must NOT touch position
        svc.process_market_bar(
            symbol="BTCUSD",
            high_price=Decimal("55000"),
            low_price=Decimal("40000"),
            close_price=Decimal("45000"),
            bar_timestamp=t_entry,
            bar_open_time=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
        )
        # Wide 15m bar [12:00, 12:15] whose open_time < opened_at must NOT trigger pre-entry SL/TP wick
        svc.process_market_bar(
            symbol="BTCUSD",
            high_price=Decimal("52000"),
            low_price=Decimal("48000"),
            close_price=Decimal("50500"),
            bar_timestamp=datetime(2026, 9, 1, 12, 15, tzinfo=timezone.utc),
            bar_open_time=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
        )
        pos_after_pre = svc.list_positions(status="OPEN")[0][0]
        assert pos_after_pre.remaining_quantity == Decimal("100")

        # 4. Valid post-entry 5m bar [12:15, 12:20] triggers TP1 quantized to quantity_step=10 (33% of 100 -> 30)
        tp1_close = datetime(2026, 9, 1, 12, 20, tzinfo=timezone.utc)
        res1 = svc.process_market_bar(
            symbol="BTCUSD",
            high_price=Decimal("51600"),
            low_price=Decimal("50100"),
            close_price=Decimal("51500"),
            bar_timestamp=tp1_close,
            bar_open_time=datetime(2026, 9, 1, 12, 15, tzinfo=timezone.utc),
        )
        assert res1[0].remaining_quantity == Decimal("70")
        assert (Decimal("100") - res1[0].remaining_quantity) % Decimal("10") == Decimal("0")

        # 5. Duplicate bar at same tp1_close must NOT re-process or overwrite
        res_dup = svc.process_market_bar(
            symbol="BTCUSD",
            high_price=Decimal("54000"),
            low_price=Decimal("40000"),
            close_price=Decimal("41000"),
            bar_timestamp=tp1_close,
            bar_open_time=datetime(2026, 9, 1, 12, 15, tzinfo=timezone.utc),
        )
        assert res_dup == []
        assert svc.list_positions(status="OPEN")[0][0].remaining_quantity == Decimal("70")
    finally:
        db.close()

    # 6. Restart recovery: same tp1_close must stay deduplicated via PaperFillRecord check and step=10 persists
    db2 = DatabaseManager(enabled=True, database_url=db_url)
    db2.connect()
    try:
        svc2 = PaperTradingService(database_manager=db2, utc_now_fn=lambda: t_entry + timedelta(minutes=30))
        assert (
            svc2.process_market_bar(
                symbol="BTCUSD",
                high_price=Decimal("54000"),
                low_price=Decimal("40000"),
                close_price=Decimal("41000"),
                bar_timestamp=datetime(2026, 9, 1, 12, 20, tzinfo=timezone.utc),
                bar_open_time=datetime(2026, 9, 1, 12, 15, tzinfo=timezone.utc),
            )
            == []
        )
        pos_open = svc2.list_positions(status="OPEN")[0][0]
        assert pos_open.remaining_quantity == Decimal("70")
    finally:
        db2.close()


@pytest.mark.asyncio
async def test_p0_a_strategy_monitor_restart_idempotency_and_manual_order_keys(
    tmp_path: Path,
) -> None:
    db_url, db1 = _upgrade_sqlite(tmp_path, "monitor_restart.db")
    bar_open = datetime(2026, 9, 2, 10, 0, tzinfo=timezone.utc)
    bar_close = bar_open + timedelta(minutes=15)
    prod = _btc_product(tick_size="0.5", contract_value="0.001")

    candles_15m = [
        NormalizedCandle(
            symbol="BTCUSD",
            resolution="15m",
            timestamp=bar_open,
            close_time=bar_close,
            open=50000.0,
            high=50200.0,
            low=49900.0,
            close=50100.0,
            volume=100.0,
            is_complete=True,
            is_future=False,
        )
    ]

    class StubMd:
        def __init__(self) -> None:
            self._eligible_products = {"BTCUSD": prod}
            self._stopping = False
            self.subscribed_symbols = ["BTCUSD"]
            self.subscribed_resolutions = ["15m"]
            self.stream_manager = self
            # Live executable price at the entry-zone midpoint (limit is marketable).
            self.rest_client = StaticTickerRest(50000.0)

        def get_confirmed_candles(self, symbol: str, res: str) -> list[NormalizedCandle]:
            return candles_15m if symbol == "BTCUSD" and res == "15m" else []

        async def evaluate_strategy(self, symbol: str, **kwargs: Any) -> TradeSetup:
            return TradeSetup(
                instrument="BTCUSD",
                market_type=InstrumentKind.PERPETUAL,
                is_underlying_only=True,
                direction="LONG",
                relevant_timeframe="15m",
                setup_timestamp=bar_close,
                entry_zone=EntryZone(low=49950.0, high=50050.0),
                stop_loss=49500.0,
                targets=[TargetLevel(label="tp_1", price=51000.0, risk_reward=2.0)],
                risk_reward=2.0,
                data_quality=DataQualityReport(is_valid=True, evaluation_time=bar_close),
                evidence=ConfluenceEvidence(
                    condition="bullish",
                    liquidity_sweeps=[],
                    daily_pivots=DailyPivotLevels(
                        session_date=date(2026, 9, 1),
                        session_start=datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
                        session_end=datetime(2026, 9, 2, 0, 0, tzinfo=timezone.utc),
                        pp=50000.0,
                        r1=50500.0,
                        r2=51000.0,
                        r3=51500.0,
                        s1=49500.0,
                        s2=49000.0,
                        s3=48500.0,
                        prev_high=51000.0,
                        prev_low=49000.0,
                        prev_close=50000.0,
                    ),
                    ema_alignment=MultiTimeframeEmaAlignment(
                        alignment="bullish",
                        timeframes={
                            "4h": TimeframeEmaState(timeframe="4h", resolution="4h", period=9, ema_value=49800.0, previous_ema_value=49700.0, latest_close=50100.0, latest_timestamp=bar_open, latest_close_time=bar_close, bias="bullish", bar_count=30),
                            "1h": TimeframeEmaState(timeframe="1h", resolution="1h", period=9, ema_value=49900.0, previous_ema_value=49800.0, latest_close=50100.0, latest_timestamp=bar_open, latest_close_time=bar_close, bias="bullish", bar_count=30),
                            "15m": TimeframeEmaState(timeframe="15m", resolution="15m", period=9, ema_value=50000.0, previous_ema_value=49950.0, latest_close=50100.0, latest_timestamp=bar_open, latest_close_time=bar_close, bias="bullish", bar_count=30),
                            "5m": TimeframeEmaState(timeframe="5m", resolution="5m", period=9, ema_value=50050.0, previous_ema_value=50020.0, latest_close=50100.0, latest_timestamp=bar_open, latest_close_time=bar_close, bias="bullish", bar_count=30),
                        },
                        notes=["Aligned bullish"],
                    ),
                ),
            )

    alerts1 = AlertService(database_manager=db1)
    paper1 = PaperTradingService(
        database_manager=db1,
        alert_service=alerts1,
        risk_config=RiskConfig(max_exposure_per_instrument_pct=Decimal("0.50")),
        paper_config=PaperTradingConfig(auto_execute_signals=True),
        utc_now_fn=lambda: bar_close,
    )
    mon1 = StrategyMonitorService(
        market_data_service=StubMd(),  # type: ignore[arg-type]
        paper_trading_service=paper1,
        alert_service=alerts1,
        database_manager=db1,
    )
    try:
        setup1 = await mon1.evaluate_once(symbol="BTCUSD", resolution="15m")
        assert setup1 is not None and setup1.direction == "LONG"
        assert mon1.get_status().accepted_signals_total == 1
        assert mon1.get_status().paper_executions_total == 1
        _, open_cnt1 = paper1.list_positions(status="OPEN")
        assert open_cnt1 == 1
    finally:
        db1.close()

    # Simulated full restart with fresh StrategyMonitorService against same PostgreSQL/SQLite DB
    db2 = DatabaseManager(enabled=True, database_url=db_url)
    db2.connect()
    try:
        alerts2 = AlertService(database_manager=db2)
        paper2 = PaperTradingService(
            database_manager=db2,
            alert_service=alerts2,
            utc_now_fn=lambda: bar_close + timedelta(minutes=1),
        )
        mon2 = StrategyMonitorService(
            market_data_service=StubMd(),  # type: ignore[arg-type]
            paper_trading_service=paper2,
            alert_service=alerts2,
            database_manager=db2,
        )
        dup_setup = await mon2.evaluate_once(symbol="BTCUSD", resolution="15m")
        assert dup_setup is None
        assert mon2.get_status().duplicate_evals_skipped == 1
        assert mon2.get_status().accepted_signals_total == 0
        assert mon2.get_status().paper_executions_total == 0
        _, open_cnt2 = paper2.list_positions(status="OPEN")
        assert open_cnt2 == 1
        sig_alerts, sig_total = alerts2.list_alerts(category="SIGNAL")
        assert sig_total == 1
        assert sig_alerts[0].occurrence_count == 1
    finally:
        db2.close()

    # Repeated manual POST /paper/orders at identical price produce distinct orders when idempotency_key omitted
    db_url_m, db_m = _upgrade_sqlite(tmp_path, "manual_orders.db")
    settings_m = Settings(_env_file=None, database_enabled=True, database_url=db_url_m, market_data_enabled=False)

    def rest_prod(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v2/products":
            return httpx.Response(200, json={"success": True, "result": [prod.model_dump(mode="json")], "meta": {"after": None}})
        if req.url.path == "/v2/tickers/BTCUSD":
            return httpx.Response(200, json=ticker_response_json("BTCUSD", 50000.0))
        return httpx.Response(404)

    http_m = httpx.AsyncClient(base_url="https://mock.delta", transport=httpx.MockTransport(rest_prod))
    md_m = MarketDataService(settings=settings_m, rest_client=DeltaRestClient(base_url="https://mock.delta", client=http_m), database_manager=db_m)
    app_m = create_app(settings=settings_m, database_manager=db_m, market_data_service=md_m)
    app_m.state.paper_trading_service = PaperTradingService(
        database_manager=db_m,
        alert_service=AlertService(database_manager=db_m),
        risk_config=RiskConfig(
            cooldown_minutes_between_trades=0,
            max_exposure_per_instrument_pct=Decimal("0.80"),
        ),
    )
    try:
        with TestClient(app_m) as client:
            payload = {
                "symbol": "BTCUSD",
                "direction": "LONG",
                "entry_price": 50000,
                "stop_loss": 49500,
                "targets": [51000],
                "requested_quantity": 20,
            }
            r1 = client.post("/paper/orders", json=payload)
            r2 = client.post("/paper/orders", json=payload)
            assert r1.status_code == 200 and r2.status_code == 200
            assert r1.json()["executed"] is True and r2.json()["executed"] is True
            assert r2.json()["idempotent_replay"] is False
            assert r1.json()["order"]["id"] != r2.json()["order"]["id"]

            # Unknown instrument fails closed
            bad = client.post(
                "/paper/orders",
                json={
                    "symbol": "UNKNOWNUSD",
                    "direction": "LONG",
                    "entry_price": 100,
                    "stop_loss": 90,
                    "targets": [120],
                },
            )
            assert bad.status_code == 200
            assert bad.json()["executed"] is False
            assert "missing" in bad.json()["message"].lower()
    finally:
        await http_m.aclose()
        db_m.close()


# ---------------------------------------------------------------------------
# P0-B: Live Options Analytics Repair
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_b_options_chain_query_serialization_expired_specs_and_subscribed_symbols() -> None:
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    past_exp = now - timedelta(hours=2)
    future_exp = now + timedelta(days=3)
    ts_micros = int(now.timestamp() * 1_000_000)
    captured_ticker_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "id": 10,
                            "symbol": "C-BTC-50000-100926",
                            "contract_type": "call_options",
                            "state": "expired",
                            "trading_status": "settled",
                            "settlement_time": past_exp.isoformat(),
                            "strike_price": "50000",
                            "tick_size": "0.5",
                            "contract_value": "0.001",
                            "underlying_asset": {"symbol": "BTC"},
                        },
                        {
                            "id": 11,
                            "symbol": "C-BTC-52000-130926",
                            "contract_type": "call_options",
                            "state": "live",
                            "trading_status": "operational",
                            "settlement_time": future_exp.isoformat(),
                            "strike_price": "52000",
                            "tick_size": "0.5",
                            "contract_value": "0.001",
                            "underlying_asset": {"symbol": "BTC"},
                        },
                        {
                            "id": 12,
                            "symbol": "P-ETH-3000-130926",
                            "contract_type": "put_options",
                            "state": "live",
                            "trading_status": "operational",
                            "settlement_time": future_exp.isoformat(),
                            "strike_price": "3000",
                            # Missing tick_size & contract_value -> invalid spec fails closed
                            "underlying_asset": {"symbol": "ETH"},
                        },
                    ],
                    "meta": {"after": None},
                },
            )
        if request.url.path == "/v2/tickers":
            captured_ticker_params.append(dict(request.url.params))
            underlying = request.url.params.get("underlying_asset_symbols", "")
            ct = request.url.params.get("contract_types", "")
            assert ct == "call_options,put_options"
            if underlying == "BTC":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "result": [
                            {
                                "symbol": "C-BTC-50000-100926",
                                "product_id": 10,
                                "contract_type": "call_options",
                                "underlying_asset_symbol": "BTC",
                                "strike_price": "50000",
                                "spot_price": "51000",
                                "mark_price": "10",
                                "mark_vol": "0.5",
                                "oi_contracts": "50",
                                "timestamp": ts_micros,
                                "quotes": {"best_bid": "9", "best_ask": "11", "mark_iv": "0.5"},
                            },
                            {
                                "symbol": "C-BTC-52000-130926",
                                "product_id": 11,
                                "contract_type": "call_options",
                                "underlying_asset_symbol": "BTC",
                                "strike_price": "52000",
                                "spot_price": "51000",
                                "mark_price": "400",
                                "mark_vol": "0.6",
                                "oi_contracts": "80",
                                "product_trading_status": "operational",
                                "timestamp": ts_micros,
                                "quotes": {"best_bid": "395", "best_ask": "405", "mark_iv": "0.6"},
                            },
                        ],
                    },
                )
            if underlying == "ETH":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "result": [
                            {
                                "symbol": "P-ETH-3000-130926",
                                "product_id": 12,
                                "contract_type": "put_options",
                                "underlying_asset_symbol": "ETH",
                                "strike_price": "3000",
                                "spot_price": "3050",
                                "mark_price": "100",
                                "mark_vol": "0.6",
                                "oi_contracts": "80",
                                "product_trading_status": "operational",
                                "timestamp": ts_micros,
                                "quotes": {"best_bid": "98", "best_ask": "102", "mark_iv": "0.6"},
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"success": True, "result": []})
        return httpx.Response(503)

    http = httpx.AsyncClient(base_url="https://mock.delta", transport=httpx.MockTransport(handler))
    settings = Settings(_env_file=None, database_enabled=False, market_data_enabled=False, options_min_oi_contracts=10.0)
    md = MarketDataService(settings=settings, rest_client=DeltaRestClient(base_url="https://mock.delta", client=http), utc_now_fn=lambda: now)
    md._subscribed_symbols = ["BTCUSD"]
    md._subscribed_resolutions = ["15m"]
    opts = OptionsAnalyticsService(
        settings=settings,
        market_data_service=md,
        rest_client=DeltaRestClient(base_url="https://mock.delta", client=http),
        utc_now_fn=lambda: now,
    )
    app = create_app(settings=settings, market_data_service=md)
    app.state.options_service = opts

    try:
        # 1. BTC chain works end-to-end with subscribed_symbols active, ignoring past_exp as selected_expiry
        with TestClient(app) as client:
            btc = client.get("/options/chain", params={"underlying_symbol": "BTC"})
            assert btc.status_code == 200
            btc_data = btc.json()
            assert btc_data["underlying_strategy_context"]["instrument"] == "BTCUSD"
            assert btc_data["eligible_count"] == 1
            assert len(btc_data["available_expiries"]) == 1  # Expired expiry excluded
            assert btc_data["contracts"][0]["symbol"] == "C-BTC-52000-130926"

            # 2. ETH chain rejects invalid contract missing tick_size/contract_value
            eth = client.get("/options/chain", params={"underlying_symbol": "ETH"})
            assert eth.status_code == 200
            assert eth.json()["eligible_count"] == 0
            assert eth.json()["rejected_count"] == 1

            # 3. Missing / empty underlying returns unavailable cleanly
            sol = client.get("/options/chain", params={"underlying_symbol": "SOL"})
            assert sol.status_code == 200
            assert sol.json()["data_source_status"] == "unavailable"
            assert sol.json()["contracts"] == []

        assert captured_ticker_params[0]["underlying_asset_symbols"] == "BTC"
        assert captured_ticker_params[1]["underlying_asset_symbols"] == "ETH"
        assert captured_ticker_params[2]["underlying_asset_symbols"] == "SOL"
    finally:
        await http.aclose()


# ---------------------------------------------------------------------------
# P0-C: DB Recovery, IntegrityError Isolation & No Split-Brain
# ---------------------------------------------------------------------------


def test_p0_c_integrity_error_vs_outage_recovery_no_split_brain_and_thread_safe(
    tmp_path: Path,
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "p0c.db")
    prod = _btc_product()
    t0 = datetime(2026, 9, 3, 10, 0, tzinfo=timezone.utc)
    paper = PaperTradingService(database_manager=db, utc_now_fn=lambda: t0)

    try:
        # 1. Thread-safe concurrent connect/session init
        db_concurrent = DatabaseManager(enabled=True, database_url=db_url)
        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(lambda _: db_concurrent.connect().connected, range(6)))
        assert all(statuses)
        assert db_concurrent.engine is not None
        db_concurrent.close()

        # 2. IntegrityError must NOT flip DB status to disconnected
        with db.session() as sess:
            sess.add(PaperAccountRecord(id="seed-1", account_key="default"))
        with pytest.raises(IntegrityError):
            with db.session() as sess:
                sess.add(PaperAccountRecord(id="dup-1", account_key="default"))
        assert db.get_status().connected is True

        # 3. Real trade persisted, then genuine DB outage occurs -> fail-closed (no split-brain memory)
        ok = paper.execute_proposal(
            idempotency_key="p0c-1",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[{"label": "tp_1", "price": "51500"}],
            product=prod,
        )
        assert ok.executed is True

        # Simulate DB outage by pointing engine connect / ping failure and dropping _connected
        with db._lock:
            db._connected = False
            db._last_checked_at = t0 - timedelta(seconds=10)
            orig_engine = db._engine

        class BrokenConn:
            def execute(self, *args: Any, **kwargs: Any) -> Any:
                raise OperationalError("SELECT 1", {}, Exception("connection refused"))

            def __enter__(self) -> "BrokenConn":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

        orig_connect = orig_engine.connect  # type: ignore[union-attr]
        orig_engine.connect = lambda: BrokenConn()  # type: ignore[method-assign, union-attr]
        try:
            halted = paper.execute_proposal(
                idempotency_key="p0c-2",
                symbol="BTCUSD",
                direction="LONG",
                entry_price=Decimal("50000"),
                stop_loss=Decimal("49000"),
                targets=[{"label": "tp_1", "price": "51500"}],
                product=prod,
            )
            assert halted.executed is False
            assert "unavailable" in halted.message.lower()
            assert len(paper._mem_positions) == 0  # NO silent in-memory split-brain execution!

            with pytest.raises(DatabaseUnavailableError):
                paper.get_account_summary()
            with pytest.raises(DatabaseUnavailableError):
                paper.process_market_bar(
                    symbol="BTCUSD",
                    high_price=Decimal("51000"),
                    low_price=Decimal("49500"),
                    close_price=Decimal("50500"),
                    bar_timestamp=t0 + timedelta(minutes=5),
                )

            # FastAPI returns sanitized 503 during DB outage
            settings = Settings(_env_file=None, database_enabled=True, database_url=db_url, market_data_enabled=False)
            app = create_app(settings=settings, database_manager=db)
            with TestClient(app) as client:
                r_acc = client.get("/paper/account")
                assert r_acc.status_code == 503
        finally:
            orig_engine.connect = orig_connect  # type: ignore[method-assign, union-attr]

        # 4. Simulate DB recovery WITHOUT calling /health/database -> next PaperTradingService call auto-recovers
        with db._lock:
            db._last_checked_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        summary = paper.get_account_summary()
        assert summary.open_positions_count == 1
        replay = paper.execute_proposal(
            idempotency_key="p0c-1",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[{"label": "tp_1", "price": "51500"}],
            product=prod,
        )
        assert replay.idempotent_replay is True
    finally:
        db.close()


# ---------------------------------------------------------------------------
# P0-D: AI Provider URL Security (SSRF, Redirects, Malformed, Non-Leakage)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_d_ai_provider_url_security_and_redirect_blocking() -> None:
    secret_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        secret_calls.append(str(request.url))
        if "redirect.example" in str(request.url) or "generativelanguage.googleapis.com" in str(request.url):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    try:
        settings = Settings(
            _env_file=None,
            ai_enabled=True,
            ai_provider="gemini",
            gemini_api_key="AIzaSySuperSecretNeverLeak999",
            local_ai_enabled=True,
            local_ai_base_url="http://127.0.0.1:11434/v1",
            market_data_enabled=False,
            database_enabled=False,
        )
        app = create_app(settings=settings)
        app.state.ai_service = AiResearchService(
            settings=settings,
            provider_registry=AiProviderRegistry(settings, http_client=http),
        )

        with TestClient(app) as client:
            # 1. Standard provider arbitrary external URL override rejected -> 422, key never sent!
            for bad_url in (
                "https://evil-attacker.example.com/v1",
                "http://169.254.169.254/latest",
                "http://10.0.0.5:8080/v1",
                "https://user:pass@generativelanguage.googleapis.com/v1beta",
                "http://[::1",
            ):
                resp = client.put(
                    "/ai/providers/select",
                    json={"provider_id": "gemini", "base_url": bad_url},
                )
                assert resp.status_code == 422, f"Expected 422 for {bad_url}"
                assert "AIzaSySuperSecretNeverLeak999" not in resp.text

            # 2. local_openai rejects non-loopback / private / metadata / malformed URLs
            for bad_local in (
                "http://169.254.169.254/v1",
                "http://192.168.1.10:11434/v1",
                "https://metadata.google.internal/v1",
                "http://[::ffff:169.254.169.254]/v1",
                "ftp://127.0.0.1:11434/v1",
                "http://user:pw@127.0.0.1:11434/v1",
            ):
                resp = client.put(
                    "/ai/providers/select",
                    json={"provider_id": "local_openai", "base_url": bad_local},
                )
                assert resp.status_code == 422, f"Expected 422 for local {bad_local}"

            # 3. Legitimate loopback local_openai succeeds cleanly
            ok_local = client.put(
                "/ai/providers/select",
                json={"provider_id": "local_openai", "base_url": "http://127.0.0.1:11434/v1"},
            )
            assert ok_local.status_code == 200
            hc_local = client.post("/ai/providers/local_openai/health")
            assert hc_local.status_code == 200
            assert hc_local.json()["last_health_ok"] is True

        assert secret_calls == ["http://127.0.0.1:11434/v1/chat/completions"]

        # 4. Redirect attempt rejected without following redirect or exposing secret
        gem = GeminiProvider(api_key="AIzaSySecret123", http_client=http)
        with pytest.raises(AiProviderError, match="redirect"):
            await gem.generate_structured_explanation(
                system_prompt="sys", user_prompt="usr", max_output_tokens=16, temperature=0.0
            )
    finally:
        await http.aclose()


# ---------------------------------------------------------------------------
# P0-E: Worker, REST Recovery, WS Ack-Without-Data & Telemetry Supervision
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_e_rest_recovery_ws_ack_reconnect_limit_and_telemetry_restart() -> None:
    # 1. WS repeated ack/pong without candles does NOT reset _consecutive_reconnects
    session_idx = 0

    async def ws_ack_only(_: str) -> FakeWebSocket:
        nonlocal session_idx
        session_idx += 1
        ws = FakeWebSocket(
            [
                json.dumps(
                    {
                        "type": "subscriptions",
                        "channels": [{"name": "candlestick_5m", "symbols": ["BTCUSD"]}],
                    }
                )
            ],
            auto_pong=True,
        )
        # Keep frame delivered then simulate socket drop cleanly via close_after_recv
        return ws

    ws_client = DeltaPublicWsClient(
        connect_fn=ws_ack_only,
        heartbeat_interval=0.01,
        pong_timeout=0.05,
        stale_feed_timeout=0.03,
        initial_feed_grace_period=0.0,
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.005,
        jitter_factor=0.0,
    )
    await ws_client.subscribe_candles(["BTCUSD"], ["5m"])
    ws_client.start()
    with pytest.raises(DeltaWsReconnectExhaustedError):
        while True:
            await ws_client.next_event(timeout=2.0)
    assert ws_client.reconnect_count == 3  # Exhausted after 2 reconnects despite acks!
    await ws_client.aclose()

    # 2. Genuine candle data resets reconnect counter cleanly
    s_good = 0
    cst_us = 1797343800 * 1_000_000

    async def ws_recovers(_: str) -> FakeWebSocket:
        nonlocal s_good
        s_good += 1
        if s_good == 1:
            return FakeWebSocket([ConnectionClosedError(Close(1006, "drop"), None)], auto_pong=False)
        return FakeWebSocket(
            [
                _ws_candle_json(
                    sy="BTCUSD",
                    res="5m",
                    cst=cst_us,
                    ts=cst_us + 1000,
                    o=50000.0,
                    h=50100.0,
                    l=49900.0,
                    c=50050.0,
                    v=10.0,
                )
            ],
            auto_pong=True,
        )

    ws_ok = DeltaPublicWsClient(
        connect_fn=ws_recovers,
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.005,
        jitter_factor=0.0,
    )
    await ws_ok.subscribe_candles(["BTCUSD"], ["5m"])
    ws_ok.start()
    while True:
        ev = await ws_ok.next_event(timeout=2.0)
        if isinstance(ev, WsCandleEvent):
            break
    assert ws_ok._consecutive_reconnects == 0
    await ws_ok.aclose()

    # 3. Initial REST discovery outage -> background retry recovery + clean shutdown
    rest_calls = 0

    def flaky_rest(request: httpx.Request) -> httpx.Response:
        nonlocal rest_calls
        if request.url.path == "/v2/products":
            rest_calls += 1
            if rest_calls == 1:
                return httpx.Response(503, text="down")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [_btc_product().model_dump(mode="json")],
                    "meta": {"after": None},
                },
            )
        return httpx.Response(200, json={"success": True, "result": []})

    http = httpx.AsyncClient(base_url="https://mock.delta", transport=httpx.MockTransport(flaky_rest))
    ws_sub = DeltaPublicWsClient(
        connect_fn=lambda _: asyncio.sleep(0, result=FakeWebSocket()),  # type: ignore[arg-type]
        heartbeat_interval=60.0,
        stale_feed_timeout=None,
    )
    md = MarketDataService(
        settings=Settings(_env_file=None, database_enabled=False, market_data_daily_enabled=False, market_data_symbols=["BTCUSD"], market_data_resolutions=["5m"]),
        rest_client=DeltaRestClient(base_url="https://mock.delta", client=http, max_retries=0),
        ws_client=ws_sub,
        discovery_retry_interval_seconds=0.02,
    )
    try:
        await md.start()
        assert md._rest_discovery_ok is False
        # Wait briefly for background retry recovery
        for _ in range(30):
            if md._rest_discovery_ok is True:
                break
            await asyncio.sleep(0.02)
        assert md._rest_discovery_ok is True
        assert md.subscribed_symbols == ["BTCUSD"]
        assert md._consumer_task is not None and not md._consumer_task.done()
    finally:
        await md.stop()
        await http.aclose()
    assert md._consumer_task is None
    assert md._discovery_task is None

    # 4. Telemetry worker supervision + queue depth reads _events.qsize()
    tel_settings = Settings(_env_file=None, database_enabled=False).model_copy(
        update={"soak_snapshot_interval_seconds": 0.02}
    )
    tel = SystemTelemetryService(settings=tel_settings, error_backoff_seconds=0.02)
    orig_capture = tel.capture_snapshot
    snap_calls = 0

    def flaky_capture() -> Any:
        nonlocal snap_calls
        snap_calls += 1
        if snap_calls == 1:
            raise RuntimeError("transient sample glitch")
        return orig_capture()

    tel.capture_snapshot = flaky_capture  # type: ignore[method-assign]
    tel.start()
    try:
        for _ in range(40):
            if len(tel._snapshots) >= 1 and tel._worker_restarts >= 1:
                break
            await asyncio.sleep(0.05)
        assert tel._worker_restarts >= 1
        assert tel.get_soak_summary().total_snapshots >= 1
    finally:
        await tel.stop()


# ---------------------------------------------------------------------------
# P0-F: Fail-Closed API Validation (NaN/Inf, Blank Symbols, Sanitized 503)
# ---------------------------------------------------------------------------


def test_p0_f_fail_closed_api_validation_and_whitespace_rejection(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, database_enabled=False, market_data_enabled=False, ai_enabled=False)
    app = create_app(settings=settings)
    with TestClient(app) as client:
        # Non-finite JSON (Infinity / NaN) rejected 422 cleanly
        for bad_val in ("Infinity", "NaN"):
            raw_json = (
                f'{{"symbol":"BTCUSD","direction":"LONG","entry_price":{bad_val},'
                f'"stop_loss":49000,"targets":[51000]}}'
            )
            r_ord = client.post(
                "/paper/orders",
                content=raw_json,
                headers={"Content-Type": "application/json"},
            )
            assert r_ord.status_code == 422

        # Whitespace symbols rejected 422 across endpoints
        assert client.get("/market-data/candles", params={"symbol": "   ", "resolution": "5m"}).status_code == 422
        assert client.get("/market-data/daily-pivots", params={"symbol": "   "}).status_code == 422
        assert client.get("/options/chain", params={"underlying_symbol": "   "}).status_code == 422
        assert client.post("/options/analyze-contract", json={"symbol": "   "}).status_code == 422
        assert client.post("/ai/analyze", json={"symbol": "   "}).status_code == 422
        assert (
            client.post(
                "/paper/orders",
                json={"symbol": "   ", "direction": "LONG", "entry_price": 100, "stop_loss": 90, "targets": [110]},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/backtests/run",
                json={"symbol": "   ", "trigger_timeframe": "15m"},
            ).status_code
            == 422
        )
