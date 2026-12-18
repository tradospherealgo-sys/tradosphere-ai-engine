"""Task 22 trading-integrity regressions (P2-03 repeated signals from one sweep)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.exchange.schemas import InstrumentKind
from app.services.strategy_monitor import StrategyMonitorService, signal_identity
from app.strategy.schemas import (
    ConfluenceEvidence,
    DataQualityReport,
    EntryZone,
    LiquiditySweep,
    MultiTimeframeEmaAlignment,
    SwingPoint,
    TargetLevel,
    TradeSetup,
)

T0 = datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)


def _setup(eval_time: datetime, sweep_time: datetime, direction: str = "SHORT") -> TradeSetup:
    sweep = LiquiditySweep(
        direction="bearish" if direction == "SHORT" else "bullish",
        timeframe="5m",
        swept_swing=SwingPoint(kind="high", price=101.0, timestamp=sweep_time - timedelta(hours=1),
                               confirmed_at=sweep_time - timedelta(minutes=30), bar_index=3),
        sweep_candle_timestamp=sweep_time,
        sweep_candle_close_time=sweep_time + timedelta(minutes=5),
        sweep_extreme_price=101.5,
        reclaim_close_price=100.5,
        penetration_pct=0.1,
    )
    return TradeSetup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        is_underlying_only=True,
        direction=direction,  # type: ignore[arg-type]
        entry_zone=EntryZone(low=100.0, high=100.5),
        stop_loss=101.6,
        targets=[TargetLevel(label="T1", price=97.0, risk_reward=2.0)],
        risk_reward=2.0,
        relevant_timeframe="5m",
        setup_timestamp=eval_time,
        evidence=ConfluenceEvidence(condition="bearish", liquidity_sweeps=[sweep],
                                    ema_alignment=MultiTimeframeEmaAlignment(alignment="bearish")),
        data_quality=DataQualityReport(is_valid=True, evaluation_time=eval_time),
    )


def test_signal_identity_follows_the_sweep_not_the_evaluation_time() -> None:
    a = _setup(T0, T0 - timedelta(minutes=20))
    b = _setup(T0 + timedelta(minutes=5), T0 - timedelta(minutes=20))  # next close, same sweep
    c = _setup(T0 + timedelta(minutes=10), T0)  # a new sweep
    assert signal_identity(a, "5m") == signal_identity(b, "5m")
    assert signal_identity(a, "5m") != signal_identity(c, "5m")
    assert signal_identity(a, "5m") != signal_identity(a, "15m")


class _Alerts:
    def __init__(self) -> None:
        self.keys: list[str] = []

    def raise_alert(self, **kwargs) -> None:
        self.keys.append(kwargs["alert_key"])


class _Paper:
    def get_configs(self, fail_on_db_outage: bool = False):
        return None, SimpleNamespace(auto_execute_signals=False)


@pytest.mark.asyncio
async def test_repeat_signal_from_same_sweep_raises_one_alert() -> None:
    alerts = _Alerts()
    monitor = StrategyMonitorService(
        market_data_service=SimpleNamespace(),  # type: ignore[arg-type]
        paper_trading_service=_Paper(),  # type: ignore[arg-type]
        alert_service=alerts,  # type: ignore[arg-type]
    )
    sweep_t = T0 - timedelta(minutes=20)
    for i in range(3):  # three consecutive 5m closes still see the same sweep
        await monitor._handle_accepted_signal(
            setup=_setup(T0 + timedelta(minutes=5 * i), sweep_t), eval_key=f"k{i}",
            evaluation_id=None, resolution="5m",
        )
    assert len(alerts.keys) == 1
    assert monitor.get_status().duplicate_signals_suppressed == 2
    await monitor._handle_accepted_signal(
        setup=_setup(T0 + timedelta(minutes=30), T0 + timedelta(minutes=20)), eval_key="k9",
        evaluation_id=None, resolution="5m",
    )
    assert len(alerts.keys) == 2 and alerts.keys[0] != alerts.keys[1]


from decimal import Decimal  # noqa: E402

from app.execution.fill_model import stop_exit_base_price, target_exit_base_price  # noqa: E402
from app.paper_trading.schemas import PaperTradingConfig  # noqa: E402
from app.paper_trading.service import PaperTradingService  # noqa: E402


def test_shared_exit_pricing_gap_rules() -> None:
    d = Decimal
    assert stop_exit_base_price("LONG", d("49000"), d("48500")) == d("48500")  # gapped through
    assert stop_exit_base_price("LONG", d("49000"), d("49500")) == d("49000")  # touched intrabar
    assert stop_exit_base_price("SHORT", d("51000"), d("51800")) == d("51800")
    assert target_exit_base_price("LONG", d("51500"), d("52000")) == d("52000")
    assert target_exit_base_price("SHORT", d("48000"), d("48200")) == d("48000")
    assert stop_exit_base_price("LONG", d("49000"), None) == d("49000")


def _paper(now: datetime) -> PaperTradingService:
    return PaperTradingService(
        paper_config=PaperTradingConfig(starting_balance=Decimal("10000"), fee_rate=Decimal("0"),
                                        slippage_bps=Decimal("0")),
        utc_now_fn=lambda: now,
    )


@pytest.mark.parametrize("open_price, expected_exit", [(Decimal("48500"), Decimal("48500")), (None, Decimal("49000"))])
def test_paper_stop_gap_exits_at_open_like_backtest(open_price, expected_exit) -> None:
    """P2-04: a stop the bar gaps through exits at the open, not at the stop."""
    from app.exchange.schemas import DeltaProduct

    product = DeltaProduct.model_validate({
        "id": 1, "symbol": "BTCUSD", "contract_type": "perpetual_futures", "state": "live",
        "trading_status": "operational", "tick_size": "0.1", "contract_value": "0.001",
        "underlying_asset": {"symbol": "BTC"},
    })
    svc = _paper(T0)
    out = svc.execute_proposal(
        product=product,
        idempotency_key="gap-1", symbol="BTCUSD", direction="LONG",
        entry_price=Decimal("50000"), stop_loss=Decimal("49000"),
        targets=[{"label": "tp_1", "price": "53000", "risk_reward": "3"}],
        market_price=Decimal("50000"),
    )
    assert out.executed is True
    closed = svc.process_market_bar(
        symbol="BTCUSD", high_price=Decimal("48700"), low_price=Decimal("48000"),
        close_price=Decimal("48200"), bar_timestamp=T0 + timedelta(minutes=15),
        bar_open_time=T0 + timedelta(minutes=10), open_price=open_price,
    )
    assert closed and closed[0].status == "CLOSED"
    fills, _ = svc.list_fills(limit=10)
    exit_fill = next(f for f in fills if f.fill_role == "FINAL_EXIT")
    assert exit_fill.base_price == expected_exit


def test_paper_auto_execute_is_false_by_default_and_requires_opt_in() -> None:
    from app.config import Settings

    s = Settings(_env_file=None)
    assert s.paper_trading_auto_execute is False
    cfg = PaperTradingConfig()
    assert cfg.auto_execute_signals is False
    svc = PaperTradingService(utc_now_fn=lambda: T0)
    _, loaded = svc.get_configs()
    assert loaded.auto_execute_signals is False


def test_delta_funding_units_sign_and_interval_accounting() -> None:
    from app.backtesting.engine import run_backtest
    from app.backtesting.schemas import BacktestConfig, FundingRatePoint, HistoricalDataset
    from app.exchange.schemas import DeltaProduct
    from app.execution.funding import calculate_funding_cashflow, iter_funding_boundaries
    from app.market_data.normalizer import NormalizedCandle, NormalizedCandleSeries
    from app.strategy.schemas import DailyCandle, StrategyConfig

    # Delta returns funding_rate in percentage: 0.01 = 0.01% = 0.0001 fraction.
    # Notional = 100 * 0.001 * 50000 = 5000 USD; 0.01% of 5000 = 0.50 USD.
    assert calculate_funding_cashflow(
        side="LONG",
        instrument_kind="perpetual",
        quantity=Decimal("100"),
        contract_value=Decimal("0.001"),
        mark_price=Decimal("50000"),
        funding_rate_pct=Decimal("0.01"),
    ) == Decimal("-0.5000000000")
    assert calculate_funding_cashflow(
        side="SHORT",
        instrument_kind="perpetual",
        quantity=Decimal("100"),
        contract_value=Decimal("0.001"),
        mark_price=Decimal("50000"),
        funding_rate_pct=Decimal("0.01"),
    ) == Decimal("0.5000000000")
    # Negative funding: SHORT pays, LONG receives
    assert calculate_funding_cashflow(
        side="LONG",
        instrument_kind="perpetual",
        quantity=Decimal("100"),
        contract_value=Decimal("0.001"),
        mark_price=Decimal("50000"),
        funding_rate_pct=Decimal("-0.01"),
    ) == Decimal("0.5000000000")
    # Non-perpetuals settle zero funding
    assert calculate_funding_cashflow(
        side="LONG",
        instrument_kind="call_option",
        quantity=Decimal("100"),
        contract_value=Decimal("0.001"),
        mark_price=Decimal("50000"),
        funding_rate_pct=Decimal("0.01"),
    ) == Decimal("0")

    # 8h boundaries: 07:30 -> 08:15 crosses only 08:00 UTC
    t_open = datetime(2026, 12, 18, 7, 30, tzinfo=timezone.utc)
    t_close = datetime(2026, 12, 18, 8, 15, tzinfo=timezone.utc)
    assert iter_funding_boundaries(window_start=t_open, window_end=t_close) == [
        datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    ]

    # Paper trading settles funding once at 08:00Z across multiple bars
    prod = DeltaProduct.model_validate({
        "id": 27, "symbol": "BTCUSD", "contract_type": "perpetual_futures", "state": "live",
        "trading_status": "operational", "tick_size": "0.5", "contract_value": "0.001",
        "product_specs": {"rate_exchange_interval": 28800},
        "underlying_asset": {"symbol": "BTC"},
    })
    clock = {"now": t_open}
    paper = PaperTradingService(
        paper_config=PaperTradingConfig(starting_balance=Decimal("10000"), fee_rate=Decimal("0"), slippage_bps=Decimal("0")),
        utc_now_fn=lambda: clock["now"],
    )
    out = paper.execute_proposal(
        idempotency_key="fund-1", symbol="BTCUSD", direction="LONG",
        entry_price=Decimal("50000"), stop_loss=Decimal("49500"),
        targets=[{"label": "tp_1", "price": "52000", "risk_reward": "4"}],
        product=prod, market_price=Decimal("50000"),
    )
    assert out.executed and out.position is not None
    # Default max_exposure_per_instrument_pct=0.40 -> 4000 notional = 80 contracts -> -0.40 USD funding at 0.01%
    assert out.position.initial_quantity == Decimal("80")

    # Bar ending at 08:00Z settles 08:00Z once: -0.40 USD
    clock["now"] = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    res1 = paper.process_market_bar(
        symbol="BTCUSD", high_price=Decimal("50100"), low_price=Decimal("49900"),
        close_price=Decimal("50000"), bar_timestamp=clock["now"],
        bar_open_time=datetime(2026, 12, 18, 7, 45, tzinfo=timezone.utc),
        open_price=Decimal("50000"), funding_rate_pct=Decimal("0.01"), mark_price=Decimal("50000"),
    )
    assert res1[0].funding_pnl == Decimal("-0.4000000000")
    assert paper.get_account_summary().total_funding_pnl == Decimal("-0.4000000000")

    # Subsequent bar at 08:15Z must NOT re-settle 08:00Z
    clock["now"] = t_close
    res2 = paper.process_market_bar(
        symbol="BTCUSD", high_price=Decimal("50100"), low_price=Decimal("49900"),
        close_price=Decimal("50000"), bar_timestamp=clock["now"],
        bar_open_time=datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc),
        open_price=Decimal("50000"), funding_rate_pct=Decimal("0.01"), mark_price=Decimal("50000"),
    )
    assert res2[0].funding_pnl == Decimal("-0.4000000000")

    # Backtest causal funding parity over the exact same window
    start_bt = datetime(2026, 12, 18, 7, 15, tzinfo=timezone.utc)
    bars = [
        NormalizedCandle(
            symbol="BTCUSD", resolution="15m",
            timestamp=start_bt + timedelta(minutes=15 * i),
            close_time=start_bt + timedelta(minutes=15 * (i + 1)),
            open=50000.0, high=50100.0, low=49900.0, close=50000.0, volume=10.0,
            is_complete=True, is_future=False,
        )
        for i in range(4)  # 07:15..08:15
    ]
    def _stub_eval(**kwargs):
        ev_t = kwargs["evaluation_time"]
        if ev_t == datetime(2026, 12, 18, 7, 30, tzinfo=timezone.utc):
            return _setup(ev_t, ev_t - timedelta(minutes=15), direction="LONG").model_copy(
                update={
                    "entry_zone": EntryZone(low=50000.0, high=50000.0),
                    "stop_loss": 49500.0,
                    "targets": [TargetLevel(label="tp_1", price=52000.0, risk_reward=4.0)],
                    "risk_reward": 4.0,
                }
            )
        return TradeSetup(
            instrument="BTCUSD", market_type=InstrumentKind.PERPETUAL, is_underlying_only=True,
            direction="NO_TRADE", relevant_timeframe="15m", setup_timestamp=ev_t,
            data_quality=DataQualityReport(is_valid=True, evaluation_time=ev_t),
        )

    dataset = HistoricalDataset(
        symbol="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        start_time=start_bt,
        end_time=t_close,
        series_by_resolution={"15m": NormalizedCandleSeries(symbol="BTCUSD", resolution="15m", candles=bars, missing_timestamps=[])},
        daily_candles=[DailyCandle(symbol="BTCUSD", timestamp=datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc),
                                   close_time=datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc),
                                   open=49000.0, high=51000.0, low=48500.0, close=50000.0, volume=100.0, is_complete=True)],
        funding_rates=[FundingRatePoint(timestamp=datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc), rate_pct=0.01, mark_price=50000.0)],
    )
    bt = run_backtest(
        dataset,
        config=BacktestConfig(
            strategy_config=StrategyConfig(), trigger_timeframe="15m",
            position_notional=4000.0, fee_rate=0.0, slippage_bps=0.0, contract_value=0.001,
        ),
        signal_evaluator=_stub_eval,
    )
    assert bt.metrics.executed_trades == 1
    assert bt.metrics.total_funding_pnl == pytest.approx(-0.4, abs=1e-9)
    assert bt.journal[0].funding_pnl == pytest.approx(-0.4, abs=1e-9)
    assert bt.journal[0].net_pnl == pytest.approx(-0.4, abs=1e-9)


@pytest.mark.asyncio
async def test_delta_rest_funding_history_parses_negative_rates_and_none_volume() -> None:
    import httpx

    from app.exchange.delta_rest import DeltaRestClient

    seen_symbols: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_symbols.append(req.url.params["symbol"])
        return httpx.Response(200, json={
            "success": True,
            "result": [
                {"time": 1797584400, "open": -0.00158569, "high": -0.00158569,
                 "low": -0.00158569, "close": -0.00158569, "volume": None},
            ],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = DeltaRestClient(client=http, max_retries=0)
        rows = await client.get_funding_history(symbol="BTCUSD", resolution="1h", start=1797580000, end=1797588000)
    assert seen_symbols == ["FUNDING:BTCUSD"]
    assert len(rows) == 1 and rows[0].close == pytest.approx(-0.00158569) and rows[0].volume is None


def test_api_fallback_exception_paths_log_cleanly_without_nameerror(tmp_path: Path) -> None:
    """BLK-002 regression: REST/DB fallback exception handlers must not raise NameError('logger')."""
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.main import create_app

    class _BoomRest:
        async def get_all_products(self):
            raise RuntimeError("rest down")

        async def get_products_cached(self, **kwargs):
            raise RuntimeError("rest down")

        async def get_ticker(self, symbol: str):
            raise RuntimeError("rest down")

        async def aclose(self) -> None:
            return None

    settings = Settings(
        _env_file=None,
        app_env="test",
        database_enabled=False,
        market_data_enabled=False,
        strategy_monitor_enabled=False,
        health_watchdog_enabled=False,
        local_api_token_auto=False,
        log_dir=str(tmp_path / "logs"),
    )
    app = create_app(settings=settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        app.state.market_data_service.rest_client = _BoomRest()
        resp = client.post(
            "/paper/orders",
            json={
                "symbol": "BTCUSD",
                "direction": "LONG",
                "entry_price": 50000,
                "stop_loss": 49500,
                "targets": [51000],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["executed"] is False
