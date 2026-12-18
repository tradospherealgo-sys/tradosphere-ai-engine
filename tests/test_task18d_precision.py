"""Task 18D regression tests for Options IV/Greeks precision & Backtest Decimal/Paper reconciliation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import math
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest

from app.backtesting.engine import run_backtest
from app.backtesting.schemas import BacktestConfig, HistoricalDataset
from app.database.session import DatabaseManager
from app.derivatives.black_scholes import compute_black_scholes_greeks, solve_implied_volatility
from app.derivatives.options_analytics import analyze_option_contract
from app.exchange.schemas import (
    DeltaProduct,
    DeltaTicker,
    InstrumentKind,
)
from app.market_data.normalizer import NormalizedCandle, NormalizedCandleSeries
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.risk.schemas import RiskConfig
from app.strategy.schemas import DailyCandle, EntryZone, TargetLevel, TradeSetup


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _upgrade_sqlite(tmp_path: Path, db_name: str) -> DatabaseManager:
    db_path = tmp_path / db_name
    db_url = f"sqlite:///{db_path.as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(database_url=db_url, enabled=True)
    assert db.ensure_connected().connected is True
    return db


def _btc_option_product(symbol: str, strike: str, opt_type: str, settlement: datetime) -> DeltaProduct:
    return DeltaProduct.model_validate(
        {
            "id": 9001,
            "symbol": symbol,
            "contract_type": f"{opt_type}_options",
            "state": "live",
            "trading_status": "operational",
            "strike_price": strike,
            "settlement_time": settlement.isoformat().replace("+00:00", "Z"),
            "tick_size": "0.5",
            "contract_value": "0.001",
            "underlying_asset": {"symbol": "BTC"},
            "quoting_asset": {"symbol": "USD"},
        }
    )


def _btc_perp_product(
    *,
    tick_size: str = "0.5",
    contract_value: str = "0.001",
    quantity_step: str = "1",
) -> DeltaProduct:
    return DeltaProduct.model_validate(
        {
            "id": 27,
            "symbol": "BTCUSD",
            "contract_type": "perpetual_futures",
            "state": "live",
            "trading_status": "operational",
            "tick_size": tick_size,
            "contract_value": contract_value,
            "underlying_asset": {"symbol": "BTC"},
            "quoting_asset": {"symbol": "USD"},
            "product_specs": {"minimum_order_size": quantity_step, "quantity_step": quantity_step},
        }
    )


def _candle(
    symbol: str,
    res: str,
    ts: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
) -> NormalizedCandle:
    step = {"4h": 14400, "1h": 3600, "15m": 900, "5m": 300}[res]
    return NormalizedCandle(
        symbol=symbol,
        resolution=res,  # type: ignore[arg-type]
        interval_seconds=step,
        timestamp=ts,
        close_time=ts + timedelta(seconds=step),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=100.0,
        is_confirmed=True,
        is_complete=True,
    )


def _flat_series(symbol: str, res: str, end_time: datetime, count: int, price: float) -> NormalizedCandleSeries:
    step = timedelta(seconds={"4h": 14400, "1h": 3600, "15m": 900, "5m": 300}[res])
    aligned_end = end_time - (step * count)
    candles = [
        _candle(symbol, res, aligned_end + step * i, price, price + 1.0, price - 1.0, price)
        for i in range(count)
    ]
    return NormalizedCandleSeries(symbol=symbol, resolution=res, candles=candles, missing_timestamps=[])


def _daily(symbol: str, day_ts: datetime, price: float) -> DailyCandle:
    return DailyCandle(
        symbol=symbol,
        timestamp=day_ts,
        close_time=day_ts + timedelta(days=1),
        open=price,
        high=price + 50.0,
        low=price - 50.0,
        close=price,
        volume=1000.0,
        is_complete=True,
    )


# ---------------------------------------------------------------------------
# Blocker 2 — Options IV solver & Greeks provenance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("option_type", ["call", "put"])
@pytest.mark.parametrize("strike", [42000.0, 50000.0, 58000.0])  # ITM, ATM, OTM relative to spot=50000
@pytest.mark.parametrize("tte_days", [1.0, 30.0, 90.0])
@pytest.mark.parametrize("true_iv", [0.12, 0.75, 2.80, 4.50])
def test_solve_implied_volatility_converges_across_strikes_expiries_and_regimes(
    option_type: str,
    strike: float,
    tte_days: float,
    true_iv: float,
) -> None:
    spot = 50000.0
    tte = tte_days / 365.0
    ref = compute_black_scholes_greeks(
        option_type=option_type,  # type: ignore[arg-type]
        spot=spot,
        strike=strike,
        time_to_expiry_years=tte,
        iv=true_iv,
        risk_free_rate=0.04,
    )
    assert ref.calculation_status == "computed"
    assert ref.theoretical_price is not None

    solved = solve_implied_volatility(
        option_type=option_type,  # type: ignore[arg-type]
        market_price=ref.theoretical_price,
        spot=spot,
        strike=strike,
        time_to_expiry_years=tte,
        risk_free_rate=0.04,
    )
    # Deep ITM/OTM 1-day options at very low IV have ~zero vega, so price precision may equal 0 intrinsic;
    # whenever price is cleanly above intrinsic + epsilon, solver must converge closely.
    disc = math.exp(-0.04 * tte)
    intrinsic = max(0.0, spot - strike * disc) if option_type == "call" else max(0.0, strike * disc - spot)
    if ref.theoretical_price <= intrinsic + 1e-6:
        assert solved is None or solved > 0.0
        return

    assert solved is not None
    recheck = compute_black_scholes_greeks(
        option_type=option_type,  # type: ignore[arg-type]
        spot=spot,
        strike=strike,
        time_to_expiry_years=tte,
        iv=solved,
        risk_free_rate=0.04,
    )
    assert recheck.theoretical_price == pytest.approx(ref.theoretical_price, abs=1e-4)
    if ref.vega_per_1pct is not None and ref.vega_per_1pct > 0.05:
        assert solved == pytest.approx(true_iv, rel=1e-4)


def test_solve_implied_volatility_rejects_invalid_expired_and_arbitrage_violating_inputs() -> None:
    # Zero / negative / non-finite / expired / arbitrage bounds
    assert solve_implied_volatility(option_type="call", market_price=0.0, spot=50000.0, strike=50000.0, time_to_expiry_years=0.1) is None
    assert solve_implied_volatility(option_type="call", market_price=-5.0, spot=50000.0, strike=50000.0, time_to_expiry_years=0.1) is None
    assert solve_implied_volatility(option_type="call", market_price=float("nan"), spot=50000.0, strike=50000.0, time_to_expiry_years=0.1) is None
    assert solve_implied_volatility(option_type="call", market_price=500.0, spot=50000.0, strike=50000.0, time_to_expiry_years=0.0) is None
    # Below intrinsic for ITM call (50000 - 45000 = 5000)
    assert solve_implied_volatility(option_type="call", market_price=4999.0, spot=50000.0, strike=45000.0, time_to_expiry_years=0.1) is None
    # Above upper bound spot
    assert solve_implied_volatility(option_type="call", market_price=50001.0, spot=50000.0, strike=50000.0, time_to_expiry_years=0.1) is None
    # Price above max_vol=8.0 cap fails cleanly instead of extrapolating
    assert solve_implied_volatility(option_type="put", market_price=49999.0, spot=50000.0, strike=50000.0, time_to_expiry_years=0.01, max_vol=1.0) is None


def test_options_analytics_exposes_iv_source_and_never_substitutes_model_iv_for_missing_or_invalid_mark_iv() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    settlement = now + timedelta(days=7)
    quote_ts_micros = int(now.timestamp() * 1_000_000)
    prod = _btc_option_product("C-BTC-50000-080626", "50000", "call", settlement)

    # 1. Valid exchange mark_iv -> model Greeks computed from exchange_mark_iv
    valid_ticker = DeltaTicker.model_validate(
        {
            "symbol": "C-BTC-50000-080626",
            "product_id": 9001,
            "contract_type": "call_options",
            "product_trading_status": "operational",
            "spot_price": 50000.0,
            "mark_price": 1950.0,
            "strike_price": "50000",
            "oi_contracts": 50.0,
            "tick_size": "0.5",
            "contract_value": "0.001",
            "timestamp": quote_ts_micros,
            "quotes": {
                "best_bid": 1940.0,
                "best_ask": 1960.0,
                "bid_size": 10.0,
                "ask_size": 10.0,
                "mark_iv": 0.70,
                "bid_iv": 0.68,
                "ask_iv": 0.72,
            },
            "greeks": {"delta": 0.52, "gamma": 0.0001, "theta": -120.0, "vega": 28.0, "spot": 50000.0},
        }
    )
    ok = analyze_option_contract(ticker=valid_ticker, product=prod, now_utc=now)
    assert ok.eligibility_status == "eligible"
    assert ok.mark_iv_status == "exchange_provided"
    assert ok.model_iv_status == "solved_from_mid"
    assert ok.iv_source_used_for_greeks == "exchange_mark_iv"
    assert ok.model_greeks.calculation_status == "computed"
    assert ok.model_greeks.delta is not None and 0.0 < ok.model_greeks.delta < 1.0
    assert ok.model_greeks.gamma is not None and ok.model_greeks.gamma > 0.0
    assert ok.model_greeks.vega_per_1pct is not None and ok.model_greeks.vega_per_1pct > 0.0
    assert ok.model_greeks.theta_per_day is not None and ok.model_greeks.theta_per_day < 0.0

    # 2. Missing mark_iv -> model_derived_iv solved for transparency ONLY, NEVER substituted into Greeks
    assert valid_ticker.quotes is not None
    missing_iv_ticker = valid_ticker.model_copy(
        update={
            "quotes": valid_ticker.quotes.model_copy(
                update={"mark_iv": None, "bid_iv": None, "ask_iv": None}
            )
        }
    )
    missing = analyze_option_contract(ticker=missing_iv_ticker, product=prod, now_utc=now)
    assert missing.eligibility_status == "rejected"
    assert missing.mark_iv is None
    assert missing.mark_iv_status == "missing"
    assert missing.model_derived_iv is not None and 0.5 < missing.model_derived_iv < 0.9
    assert missing.model_iv_status == "solved_from_mid"
    assert missing.iv_source_used_for_greeks == "unavailable"
    assert missing.model_greeks.calculation_status == "insufficient_inputs"
    assert any("not substituted into Greeks" in note for note in missing.risk_notes)

    # 3. Non-positive or non-finite mark_iv -> rejected as invalid, not silently accepted
    invalid_iv_ticker = valid_ticker.model_copy(
        update={
            "quotes": valid_ticker.quotes.model_copy(
                update={"mark_iv": -0.25, "bid_iv": None, "ask_iv": None}
            )
        }
    )
    invalid = analyze_option_contract(ticker=invalid_iv_ticker, product=prod, now_utc=now)
    assert invalid.eligibility_status == "rejected"
    assert invalid.mark_iv is None
    assert invalid.mark_iv_status == "invalid"
    assert invalid.iv_source_used_for_greeks == "unavailable"
    assert any("Invalid exchange mark_iv" in reason for reason in invalid.rejection_reasons)

    # 4. Expired contract -> rejected fail-closed
    expired_ticker = valid_ticker.model_copy(
        update={"settlement_time": (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")}
    )
    expired = analyze_option_contract(
        ticker=expired_ticker,
        product=_btc_option_product("C-BTC-50000-EXP", "50000", "call", now - timedelta(minutes=1)),
        now_utc=now,
    )
    assert expired.eligibility_status == "rejected"
    assert expired.iv_source_used_for_greeks == "unavailable"


# ---------------------------------------------------------------------------
# Blocker 3 — Backtest Decimal Precision & Paper Trading Reconciliation
# ---------------------------------------------------------------------------


def test_backtest_decimal_accounting_reconciles_identically_with_paper_trading(
    tmp_path: Path,
) -> None:
    """Verify exact equivalence between Backtest Decimal engine and PaperTradingService."""
    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    t_fill = t0 + timedelta(minutes=15)
    t_exit = t_fill + timedelta(minutes=15)

    bar0 = _candle("BTCUSD", "15m", t0, 50200.0, 50300.0, 50150.0, 50250.0)
    bar_fill = _candle("BTCUSD", "15m", t_fill, 50100.0, 50200.0, 49950.0, 50050.0)
    bar_tp = _candle("BTCUSD", "15m", t_exit, 50100.0, 51600.0, 50000.0, 51500.0)

    dataset = HistoricalDataset(
        symbol="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        start_time=t0 - timedelta(hours=12),
        end_time=bar_tp.close_time,
        series_by_resolution={
            "4h": _flat_series("BTCUSD", "4h", bar_tp.close_time, 10, 50000.0),
            "1h": _flat_series("BTCUSD", "1h", bar_tp.close_time, 16, 50000.0),
            "15m": NormalizedCandleSeries(
                symbol="BTCUSD", resolution="15m", candles=[bar0, bar_fill, bar_tp], missing_timestamps=[]
            ),
            "5m": _flat_series("BTCUSD", "5m", bar_tp.close_time, 40, 50000.0),
        },
        daily_candles=[_daily("BTCUSD", datetime(2026, 6, 30, 0, 0, tzinfo=timezone.utc), 50000.0)],
    )

    def _single_long_eval(**kwargs: object) -> TradeSetup:
        eval_t: datetime = kwargs["evaluation_time"]  # type: ignore[assignment]
        if eval_t == bar0.close_time:
            return TradeSetup(
                instrument="BTCUSD",
                market_type=InstrumentKind.PERPETUAL,
                is_underlying_only=True,
                direction="LONG",
                relevant_timeframe="15m",
                setup_timestamp=eval_t,
                entry_zone=EntryZone(low=50000.0, high=50000.0, midpoint=50000.0),
                stop_loss=49000.0,
                targets=[TargetLevel(label="tp_1", price=51500.0, risk_reward=1.5)],
                risk_reward=1.5,
                data_quality={"is_valid": True, "evaluation_time": eval_t, "rejection_reasons": []},
                rejection_reasons=[],
            )
        return TradeSetup(
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            is_underlying_only=True,
            direction="NO_TRADE",
            relevant_timeframe="15m",
            setup_timestamp=eval_t,
            data_quality={"is_valid": True, "evaluation_time": eval_t, "rejection_reasons": []},
            rejection_reasons=["idle"],
        )

    # position_notional = 5002.5 USD -> at entry_fill=50025.0 & contract_value=0.001, yields 100 contracts,
    # matching PaperTradingService's 100-contract position at planned entry 50000 with 1% risk on 10,000 balance.
    bt_cfg = BacktestConfig(
        initial_capital=10000.0,
        position_notional=5002.5,
        fee_rate=0.0005,
        slippage_bps=5.0,
        contract_value=0.001,
        tick_size=0.5,
        quantity_step=1.0,
        apply_slippage_to_targets=True,
        allow_same_bar_entry_and_tp=False,
    )
    bt_res = run_backtest(dataset, config=bt_cfg, signal_evaluator=_single_long_eval)
    bt_exec = [e for e in bt_res.journal if e.execution_status == "EXECUTED"]
    assert len(bt_exec) == 1
    bt_trade = bt_exec[0]

    # Zero-slippage equivalent run verifies exact R-multiple agreement too
    bt_noslip_res = run_backtest(
        dataset,
        config=BacktestConfig(
            initial_capital=10000.0,
            position_notional=5000.0,
            fee_rate=0.0005,
            slippage_bps=0.0,
            contract_value=0.001,
            tick_size=0.5,
            quantity_step=1.0,
            apply_slippage_to_targets=False,
        ),
        signal_evaluator=_single_long_eval,
    )
    bt_noslip = next(e for e in bt_noslip_res.journal if e.execution_status == "EXECUTED")

    # Now execute equivalent trades in PaperTradingService against real SQLite DB
    db = _upgrade_sqlite(tmp_path, "reconcile.db")
    prod = _btc_perp_product(tick_size="0.5", contract_value="0.001", quantity_step="1")
    paper = PaperTradingService(
        database_manager=db,
        risk_config=RiskConfig(
            risk_per_trade_pct=Decimal("0.01"),
            max_exposure_per_instrument_pct=Decimal("0.80"),
            max_total_exposure_pct=Decimal("0.80"),
            min_reward_to_risk=Decimal("1.2"),
        ),
        paper_config=PaperTradingConfig(
            starting_balance=Decimal("10000"),
            fee_rate=Decimal("0.0005"),
            slippage_bps=Decimal("5.0"),
            partial_exit_ratio=Decimal("1.0"),
            move_stop_to_breakeven_after_tp1=False,
        ),
        utc_now_fn=lambda: t_fill,
    )
    try:
        outcome = paper.execute_proposal(
            idempotency_key="reconcile-long-1",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[{"label": "tp_1", "price": "51500", "risk_reward": "1.5"}],
            product=prod,
        )
        assert outcome.executed is True
        assert outcome.position is not None
        assert float(outcome.position.initial_quantity) == bt_trade.quantity == 100.0

        paper._utc_now = lambda: t_exit  # type: ignore[method-assign]
        closed = paper.close_position(
            position_id=outcome.position.id,
            exit_price=Decimal("51500"),
            reason="TAKE_PROFIT",
        )
        assert closed is not None
        assert closed.status == "CLOSED"

        assert bt_trade.entry_fill_price == pytest.approx(float(closed.entry_price), abs=1e-9)
        assert bt_trade.exit_price == pytest.approx(float(closed.mark_price), abs=1e-9)
        assert bt_trade.fees == pytest.approx(float(closed.fees_paid), abs=1e-9)
        assert bt_trade.slippage_cost == pytest.approx(float(closed.slippage_paid), abs=1e-9)
        assert bt_trade.net_pnl == pytest.approx(float(closed.realized_pnl), abs=1e-9)

        # Also reconcile zero-slippage R-multiple identically (same initial risk = 100.0 USD)
        paper_noslip = PaperTradingService(
            database_manager=db,
            risk_config=RiskConfig(
                risk_per_trade_pct=Decimal("0.01"),
                max_exposure_per_instrument_pct=Decimal("0.80"),
                max_total_exposure_pct=Decimal("0.80"),
                min_reward_to_risk=Decimal("1.2"),
            ),
            paper_config=PaperTradingConfig(
                starting_balance=Decimal("10000"),
                fee_rate=Decimal("0.0005"),
                slippage_bps=Decimal("0"),
                partial_exit_ratio=Decimal("1.0"),
                move_stop_to_breakeven_after_tp1=False,
            ),
            utc_now_fn=lambda: t_fill,
        )
        paper_noslip.reset_account(starting_balance=Decimal("10000"))
        outcome_ns = paper_noslip.execute_proposal(
            idempotency_key="reconcile-long-noslip",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[{"label": "tp_1", "price": "51500", "risk_reward": "1.5"}],
            product=prod,
        )
        assert outcome_ns.position is not None
        paper_noslip._utc_now = lambda: t_exit  # type: ignore[method-assign]
        closed_ns = paper_noslip.close_position(
            position_id=outcome_ns.position.id,
            exit_price=Decimal("51500"),
            reason="TAKE_PROFIT",
        )
        assert closed_ns is not None
        assert bt_noslip.net_pnl == pytest.approx(float(closed_ns.realized_pnl), abs=1e-9)
        assert (
            Decimal(str(bt_noslip.realized_r)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            == closed_ns.realized_r
        )
    finally:
        db.close()


def test_backtest_decimal_rejects_zero_quantized_quantity_and_avoids_fp_drift() -> None:
    t0 = datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc)
    bars = [
        _candle("BTCUSD", "15m", t0, 50200.0, 50300.0, 50150.0, 50250.0),
        _candle("BTCUSD", "15m", t0 + timedelta(minutes=15), 50100.0, 50200.0, 49900.0, 50050.0),
        _candle("BTCUSD", "15m", t0 + timedelta(minutes=30), 50100.0, 51600.0, 50050.0, 51500.0),
    ]
    dataset = HistoricalDataset(
        symbol="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        start_time=t0 - timedelta(hours=12),
        end_time=bars[-1].close_time,
        series_by_resolution={
            "4h": _flat_series("BTCUSD", "4h", bars[-1].close_time, 10, 50000.0),
            "1h": _flat_series("BTCUSD", "1h", bars[-1].close_time, 16, 50000.0),
            "15m": NormalizedCandleSeries(symbol="BTCUSD", resolution="15m", candles=bars, missing_timestamps=[]),
            "5m": _flat_series("BTCUSD", "5m", bars[-1].close_time, 40, 50000.0),
        },
        daily_candles=[_daily("BTCUSD", datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc), 50000.0)],
    )

    def _eval(**kwargs: object) -> TradeSetup:
        eval_t: datetime = kwargs["evaluation_time"]  # type: ignore[assignment]
        if eval_t == bars[0].close_time:
            return TradeSetup(
                instrument="BTCUSD",
                market_type=InstrumentKind.PERPETUAL,
                is_underlying_only=True,
                direction="LONG",
                relevant_timeframe="15m",
                setup_timestamp=eval_t,
                entry_zone=EntryZone(low=50000.0, high=50000.0, midpoint=50000.0),
                stop_loss=49000.0,
                targets=[TargetLevel(label="tp_1", price=51500.0, risk_reward=1.5)],
                risk_reward=1.5,
                data_quality={"is_valid": True, "evaluation_time": eval_t, "rejection_reasons": []},
                rejection_reasons=[],
            )
        return TradeSetup(
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            is_underlying_only=True,
            direction="NO_TRADE",
            relevant_timeframe="15m",
            setup_timestamp=eval_t,
            data_quality={"is_valid": True, "evaluation_time": eval_t, "rejection_reasons": []},
            rejection_reasons=["idle"],
        )

    # Notional 20 USD vs contract_value=1.0 @ 50000 -> raw_qty = 0.0004, rounds DOWN to 0 on quantity_step=1 -> fail closed!
    res = run_backtest(
        dataset,
        config=BacktestConfig(
            position_notional=20.0,
            contract_value=1.0,
            quantity_step=1.0,
            fee_rate=0.001,
            slippage_bps=0.0,
        ),
        signal_evaluator=_eval,
    )
    rejected = [e for e in res.journal if e.execution_status == "REJECTED_INVALID_FILL"]
    assert len(rejected) == 1
    assert res.metrics.executed_trades == 0
    assert res.metrics.final_equity == 10000.0


def test_short_stop_loss_reconciliation_and_decimal_analytics_accumulation(
    tmp_path: Path,
) -> None:
    """Reconcile SHORT SL loss and verify Decimal metrics avoid binary FP drift (0.1 + 0.2 == 0.3)."""
    from app.backtesting.analytics import compute_backtest_metrics
    from app.backtesting.schemas import TradeJournalEntry

    # 1. Exact binary-FP-sensitive summation in metrics (0.1 + 0.2 + 0.3 = 0.6 exact)
    t_base = datetime(2026, 7, 3, 10, 0, tzinfo=timezone.utc)
    entries = [
        TradeJournalEntry(
            journal_id=f"T-{i}",
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            timeframe="15m",
            signal_timestamp=t_base + timedelta(minutes=15 * i),
            direction="LONG",
            execution_status="EXECUTED",
            outcome="WIN",
            exit_timestamp=t_base + timedelta(minutes=15 * i + 5),
            gross_pnl=float(pnl),
            net_pnl=float(pnl),
            fees=0.0,
            slippage_cost=0.0,
            realized_r=0.5,
        )
        for i, pnl in enumerate(("0.1", "0.2", "0.3"))
    ]
    metrics = compute_backtest_metrics(
        entries, BacktestConfig(initial_capital=1000.0, position_notional=100.0)
    )
    assert metrics.net_pnl == 0.6
    assert metrics.final_equity == 1000.6

    # 2. SHORT Stop-Loss reconciliation with PaperTradingService
    t0 = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)
    t_fill = t0 + timedelta(minutes=15)
    t_sl = t_fill + timedelta(minutes=15)
    bars = [
        _candle("BTCUSD", "15m", t0, 49800.0, 49900.0, 49700.0, 49750.0),
        _candle("BTCUSD", "15m", t_fill, 49900.0, 50050.0, 49850.0, 49950.0),
        _candle("BTCUSD", "15m", t_sl, 50000.0, 51050.0, 49900.0, 51020.0),
    ]
    dataset = HistoricalDataset(
        symbol="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        start_time=t0 - timedelta(hours=12),
        end_time=bars[-1].close_time,
        series_by_resolution={
            "4h": _flat_series("BTCUSD", "4h", bars[-1].close_time, 10, 50000.0),
            "1h": _flat_series("BTCUSD", "1h", bars[-1].close_time, 16, 50000.0),
            "15m": NormalizedCandleSeries(symbol="BTCUSD", resolution="15m", candles=bars, missing_timestamps=[]),
            "5m": _flat_series("BTCUSD", "5m", bars[-1].close_time, 40, 50000.0),
        },
        daily_candles=[_daily("BTCUSD", datetime(2026, 7, 2, 0, 0, tzinfo=timezone.utc), 50000.0)],
    )

    def _short_eval(**kwargs: object) -> TradeSetup:
        eval_t: datetime = kwargs["evaluation_time"]  # type: ignore[assignment]
        if eval_t == bars[0].close_time:
            return TradeSetup(
                instrument="BTCUSD",
                market_type=InstrumentKind.PERPETUAL,
                is_underlying_only=True,
                direction="SHORT",
                relevant_timeframe="15m",
                setup_timestamp=eval_t,
                entry_zone=EntryZone(low=50000.0, high=50000.0, midpoint=50000.0),
                stop_loss=51000.0,
                targets=[TargetLevel(label="tp_1", price=48500.0, risk_reward=1.5)],
                risk_reward=1.5,
                data_quality={"is_valid": True, "evaluation_time": eval_t, "rejection_reasons": []},
                rejection_reasons=[],
            )
        return TradeSetup(
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            is_underlying_only=True,
            direction="NO_TRADE",
            relevant_timeframe="15m",
            setup_timestamp=eval_t,
            data_quality={"is_valid": True, "evaluation_time": eval_t, "rejection_reasons": []},
            rejection_reasons=["idle"],
        )

    bt_res = run_backtest(
        dataset,
        config=BacktestConfig(
            initial_capital=10000.0,
            position_notional=4997.5,  # 100 contracts at 49975 fill (50000 - 5bps)
            fee_rate=0.0005,
            slippage_bps=5.0,
            contract_value=0.001,
            tick_size=0.5,
            quantity_step=1.0,
        ),
        signal_evaluator=_short_eval,
    )
    bt_short = next(e for e in bt_res.journal if e.execution_status == "EXECUTED")
    assert bt_short.outcome == "LOSS"
    assert bt_short.quantity == 100.0

    db = _upgrade_sqlite(tmp_path, "reconcile_short.db")
    prod = _btc_perp_product(tick_size="0.5", contract_value="0.001", quantity_step="1")
    paper = PaperTradingService(
        database_manager=db,
        risk_config=RiskConfig(
            risk_per_trade_pct=Decimal("0.01"),
            max_exposure_per_instrument_pct=Decimal("0.80"),
            max_total_exposure_pct=Decimal("0.80"),
            min_reward_to_risk=Decimal("1.2"),
        ),
        paper_config=PaperTradingConfig(
            starting_balance=Decimal("10000"),
            fee_rate=Decimal("0.0005"),
            slippage_bps=Decimal("5.0"),
            partial_exit_ratio=Decimal("0.5"),
            move_stop_to_breakeven_after_tp1=False,
        ),
        utc_now_fn=lambda: t_fill,
    )
    try:
        opened = paper.execute_proposal(
            idempotency_key="reconcile-short-1",
            symbol="BTCUSD",
            direction="SHORT",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("51000"),
            targets=[{"label": "tp_1", "price": "48500", "risk_reward": "1.5"}],
            product=prod,
        )
        assert opened.position is not None
        assert float(opened.position.initial_quantity) == 100.0
        paper._utc_now = lambda: t_sl  # type: ignore[method-assign]
        closed = paper.close_position(
            position_id=opened.position.id,
            exit_price=Decimal("51000"),
            reason="STOP_LOSS",
        )
        assert closed is not None
        assert bt_short.entry_fill_price == pytest.approx(float(closed.entry_price), abs=1e-9)
        assert bt_short.exit_price == pytest.approx(float(closed.mark_price), abs=1e-9)
        assert bt_short.fees == pytest.approx(float(closed.fees_paid), abs=1e-9)
        assert bt_short.slippage_cost == pytest.approx(float(closed.slippage_paid), abs=1e-9)
        assert bt_short.net_pnl == pytest.approx(float(closed.realized_pnl), abs=1e-9)
    finally:
        db.close()
