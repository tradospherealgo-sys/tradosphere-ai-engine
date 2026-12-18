"""Deterministic unit and integration tests for historical backtesting and journal."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.backtesting import (
    BacktestConfig,
    HistoricalDataset,
    compute_backtest_metrics,
    fetch_historical_dataset,
    normalize_daily_candles,
    run_backtest,
    run_train_test_backtest,
    validate_historical_dataset,
)
from app.exchange.delta_rest import DeltaRestClient
from app.exchange.schemas import InstrumentKind
from app.market_data.normalizer import (
    NormalizedCandle,
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
    SupportedResolution,
)
from app.strategy import evaluate_trade_setup
from app.strategy.schemas import (
    DailyCandle,
    DataQualityReport,
    EntryZone,
    TargetLevel,
    TradeSetup,
)


def _candle(
    symbol: str,
    resolution: SupportedResolution,
    ts: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
    v: float = 10.0,
    *,
    is_complete: bool = True,
) -> NormalizedCandle:
    return NormalizedCandle(
        symbol=symbol,
        resolution=resolution,
        timestamp=ts,
        close_time=ts + timedelta(seconds=RESOLUTION_SECONDS[resolution]),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=v,
        is_complete=is_complete,
        is_future=False,
    )


def _trend_candles(
    symbol: str,
    resolution: SupportedResolution,
    end_time: datetime,
    count: int,
    *,
    start_price: float,
    step_delta: float,
) -> list[NormalizedCandle]:
    step = timedelta(seconds=RESOLUTION_SECONDS[resolution])
    first = end_time - (step * count)
    out: list[NormalizedCandle] = []
    for i in range(count):
        base = start_price + (i * step_delta)
        o = base
        c = base + (0.4 * step_delta if step_delta != 0 else 0.1)
        h = max(o, c) + 0.3
        l = min(o, c) - 0.3
        out.append(_candle(symbol, resolution, first + (step * i), o, h, l, c))
    return out


def _make_daily(
    symbol: str,
    day_start: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
    *,
    is_complete: bool = True,
) -> DailyCandle:
    return DailyCandle(
        symbol=symbol,
        timestamp=day_start,
        close_time=day_start + timedelta(days=1),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=1000.0,
        is_complete=is_complete,
        is_future=False,
    )


def _simple_base_dataset(
    symbol: str = "BTCUSD",
    *,
    start_time: datetime | None = None,
    bar_count: int = 12,
    bars_ohlc: list[tuple[float, float, float, float]] | None = None,
) -> HistoricalDataset:
    t0 = start_time or datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    step = timedelta(minutes=15)
    candles_15m: list[NormalizedCandle] = []
    if bars_ohlc is not None:
        for i, (o, h, l, c) in enumerate(bars_ohlc):
            candles_15m.append(_candle(symbol, "15m", t0 + step * i, o, h, l, c))
        end_time = t0 + step * len(bars_ohlc)
    else:
        for i in range(bar_count):
            candles_15m.append(
                _candle(symbol, "15m", t0 + step * i, 100.0, 101.0, 99.0, 100.5)
            )
        end_time = t0 + step * bar_count

    return HistoricalDataset(
        symbol=symbol,
        market_type=InstrumentKind.PERPETUAL,
        start_time=t0,
        end_time=end_time,
        series_by_resolution={
            "4h": NormalizedCandleSeries(
                symbol=symbol,
                resolution="4h",
                candles=_trend_candles(symbol, "4h", end_time, 6, start_price=95.0, step_delta=1.0),
                missing_timestamps=[],
            ),
            "1h": NormalizedCandleSeries(
                symbol=symbol,
                resolution="1h",
                candles=_trend_candles(symbol, "1h", end_time, 12, start_price=95.0, step_delta=0.5),
                missing_timestamps=[],
            ),
            "15m": NormalizedCandleSeries(
                symbol=symbol,
                resolution="15m",
                candles=candles_15m,
                missing_timestamps=[],
            ),
            "5m": NormalizedCandleSeries(
                symbol=symbol,
                resolution="5m",
                candles=_trend_candles(symbol, "5m", end_time, 36, start_price=95.0, step_delta=0.2),
                missing_timestamps=[],
            ),
        },
        daily_candles=[
            _make_daily(
                symbol,
                (t0 - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0),
                95.0,
                112.0,
                90.0,
                101.0,
                is_complete=True,
            )
        ],
    )


def _dummy_setup(
    *,
    instrument: str,
    eval_time: datetime,
    direction: str,
    entry_low: float = 99.5,
    entry_high: float = 100.5,
    stop_loss: float = 95.0,
    target_price: float = 110.0,
    rejection_reasons: list[str] | None = None,
) -> TradeSetup:
    quality = DataQualityReport(
        is_valid=True, evaluation_time=eval_time, rejection_reasons=[]
    )
    if direction == "NO_TRADE":
        return TradeSetup(
            instrument=instrument,
            market_type=InstrumentKind.PERPETUAL,
            is_underlying_only=True,
            direction="NO_TRADE",
            setup_timestamp=eval_time,
            data_quality=quality,
            rejection_reasons=rejection_reasons or ["No confluence"],
        )
    mid = (entry_low + entry_high) / 2.0
    rr = abs(target_price - mid) / abs(mid - stop_loss)
    return TradeSetup(
        instrument=instrument,
        market_type=InstrumentKind.PERPETUAL,
        is_underlying_only=True,
        direction=direction,  # type: ignore[arg-type]
        entry_zone=EntryZone(low=entry_low, high=entry_high),
        stop_loss=stop_loss,
        targets=[TargetLevel(label="pivot_r1", price=target_price, risk_reward=rr)],
        risk_reward=rr,
        relevant_timeframe="15m",
        setup_timestamp=eval_time,
        data_quality=quality,
        rejection_reasons=[],
    )


@pytest.mark.asyncio
async def test_fetch_historical_dataset_via_delta_rest_and_detect_missing_without_fabrication() -> None:
    start = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    requests: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        requests.append(params)
        res = params["resolution"]
        req_start = int(params["start"])
        req_end = int(params["end"])
        step = 86400 if res == "1d" else RESOLUTION_SECONDS[res]
        rows: list[dict[str, Any]] = []
        ts = ((req_start + step - 1) // step) * step
        while ts <= req_end:
            # Omit one 15m candle intentionally to confirm missing detection never fabricates bars.
            if res == "15m" and ts == int(start.timestamp()) + 1800:
                ts += step
                continue
            rows.append(
                {
                    "time": ts,
                    "open": 100.0,
                    "high": 102.0,
                    "low": 99.0,
                    "close": 101.0,
                    "volume": 25.0,
                }
            )
            ts += step
        return httpx.Response(200, json={"success": True, "result": rows})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(base_url="https://api.india.delta.exchange", transport=transport) as http_client:
        rest_client = DeltaRestClient(client=http_client)
        dataset = await fetch_historical_dataset(
            rest_client,
            symbol="BTCUSD",
            start=start,
            end=end,
            max_candles_per_request=20,
            daily_lookback_days=1,
        )

    assert set(dataset.series_by_resolution) == {"4h", "1h", "15m", "5m"}
    assert len(dataset.daily_candles) == 2  # Dec 13 (complete) and Dec 14 (incomplete as of Dec 14 08:00Z)
    assert dataset.daily_candles[0].is_complete is True
    assert dataset.daily_candles[1].is_complete is False

    report = validate_historical_dataset(dataset)
    assert report.is_valid is False
    assert datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc) in report.missing_candles_by_timeframe["15m"]
    assert not any(
        c.timestamp == datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc)
        for c in dataset.series_by_resolution["15m"].candles
    )
    # Chunking over 5m (97 buckets > max 20) emitted multiple non-overlapping REST calls
    five_min_reqs = [r for r in requests if r["resolution"] == "5m"]
    assert len(five_min_reqs) > 1

    # Daily unit rejection (non-midnight timestamp fails closed)
    with pytest.raises(Exception, match="00:00Z"):
        normalize_daily_candles(
            [{"time": int(start.timestamp()) + 3600, "open": 1, "high": 2, "low": 1, "close": 1.5, "volume": 1}],
            symbol="BTCUSD",
        )


def test_chronological_real_strategy_backtest_no_lookahead_and_journal_completeness() -> None:
    eval_end = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    prev_day = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    step_15m = timedelta(minutes=15)
    total_bars = 40
    first_15m = eval_end - (step_15m * total_bars)

    candles_15m: list[NormalizedCandle] = []
    for i in range(total_bars):
        dt = first_15m + (step_15m * i)
        if i < 15:
            o, h, l, c = 94.0 + i * 0.2, 97.5 + i * 0.2, 93.5 + i * 0.2, 94.2 + i * 0.2
        elif i in (15, 16, 17):
            o, h, l, c = 96.0, 96.5, 93.8 - (i - 15) * 0.3, 94.0
        elif i == 18:
            # Confirmed swing low near previous-day S1 (92.596)
            o, h, l, c = 94.0, 94.5, 92.60, 93.4
        elif i in (19, 20, 21):
            o, h, l, c = 93.5 + (i - 19) * 0.4, 95.5 + (i - 19) * 0.5, 93.1, 94.2 + (i - 19) * 0.5
        elif i == 22:
            o, h, l, c = 95.5, 99.0, 95.0, 96.0
        elif i in (23, 24):
            o, h, l, c = 96.0, 97.0, 93.2, 93.6
        elif i == 25:
            # Bullish sweep of bar 18
            o, h, l, c = 93.4, 94.0, 92.10, 93.10
        elif i <= 31:
            base = 93.5 + (i - 25) * 1.4
            o, h, l, c = base, base + 0.8, base - 0.3, base + 0.6
        elif i == 32:
            # Pullback into entry_zone [92.60, 93.10] triggers limit fill at 92.85!
            o, h, l, c = 96.0, 96.2, 92.75, 95.0
        else:
            # Rally reaches PP=101.0 target on i == 34
            base = 96.0 + (i - 32) * 3.0
            o, h, l, c = base, base + 2.5, base - 0.5, base + 2.0
        candles_15m.append(_candle("BTCUSD", "15m", dt, o, h, l, c))

    dataset = HistoricalDataset(
        symbol="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        start_time=first_15m,
        end_time=eval_end,
        series_by_resolution={
            "4h": NormalizedCandleSeries(
                symbol="BTCUSD",
                resolution="4h",
                candles=_trend_candles("BTCUSD", "4h", eval_end, 35, start_price=80.0, step_delta=1.0),
                missing_timestamps=[],
            ),
            "1h": NormalizedCandleSeries(
                symbol="BTCUSD",
                resolution="1h",
                candles=_trend_candles("BTCUSD", "1h", eval_end, 35, start_price=85.0, step_delta=0.8),
                missing_timestamps=[],
            ),
            "15m": NormalizedCandleSeries(
                symbol="BTCUSD", resolution="15m", candles=candles_15m, missing_timestamps=[]
            ),
            "5m": NormalizedCandleSeries(
                symbol="BTCUSD",
                resolution="5m",
                candles=_trend_candles("BTCUSD", "5m", eval_end, 60, start_price=90.0, step_delta=0.4),
                missing_timestamps=[],
            ),
        },
        daily_candles=[_make_daily("BTCUSD", prev_day, 95.0, 112.0, 90.0, 101.0, is_complete=True)],
    )

    cfg = BacktestConfig(fee_rate=0.0, slippage_bps=0.0, allow_overlapping_positions=False)
    res_full = run_backtest(dataset, config=cfg)

    # Strict chronological ordering & complete journal
    assert res_full.metrics.total_evaluations == total_bars
    assert res_full.metrics.rejected_evaluations > 0
    assert res_full.metrics.executed_trades >= 1
    assert any(e.execution_status == "REJECTED_BY_STRATEGY" for e in res_full.journal)
    executed = [e for e in res_full.journal if e.execution_status == "EXECUTED"]
    assert executed[0].direction == "LONG"
    assert executed[0].outcome == "WIN"
    assert executed[0].exit_reason == "TAKE_PROFIT"
    assert executed[0].evidence is not None
    assert executed[0].entry_fill_timestamp is not None
    assert executed[0].exit_timestamp is not None
    assert executed[0].entry_fill_timestamp >= executed[0].signal_timestamp
    assert executed[0].exit_timestamp > executed[0].entry_fill_timestamp

    # Look-ahead invariance: truncating future bars after cutoff t_cut gives IDENTICAL decisions through t_cut
    t_cut = candles_15m[31].close_time
    truncated_candles_15m = [
        _candle("BTCUSD", "15m", c.timestamp, c.open, c.high, c.low, c.close)
        if i <= 31
        else _candle("BTCUSD", "15m", c.timestamp, c.open, 250.0, 10.0, 12.0)
        for i, c in enumerate(candles_15m)
    ]
    perturbed = dataset.model_copy(
        update={
            "series_by_resolution": {
                **dataset.series_by_resolution,
                "15m": NormalizedCandleSeries(
                    symbol="BTCUSD",
                    resolution="15m",
                    candles=truncated_candles_15m,
                    missing_timestamps=[],
                ),
            }
        }
    )
    res_before_cut_orig = run_backtest(dataset, config=cfg, evaluation_end=t_cut)
    res_before_cut_pert = run_backtest(perturbed, config=cfg, evaluation_end=t_cut)
    assert res_before_cut_orig.journal == res_before_cut_pert.journal


def test_execution_conservative_sl_tp_conflict_unfilled_and_fees_slippage() -> None:
    t0 = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    # Bars 0..10:
    # Bar 0 (closes 00:15): emits LONG signal -> entry_zone [99, 101] mid=100, SL=95, TP=110
    # Bar 1 (00:15-00:30): low=99.5, high=102 -> FILLS at 100 * (1 + slip)
    # Bar 2 (00:30-00:45): touches BOTH SL (95) AND TP (110) -> CONSERVATIVE STOP_LOSS_AMBIGUOUS_BAR
    # Bar 4 (closes 01:15): emits SHORT signal -> entry mid=100, SL=105, TP=90
    # Bar 5..8: stays at 98..99 -> never touches 100 -> EXPIRES (NO_FILL)
    # Bar 9 (closes 02:30): emits SHORT signal -> entry mid=100, SL=105, TP=90
    # Bar 10 (02:30-02:45): high=100.5, low=99 -> FILLS at 100 * (1 - slip)
    # Bar 11 (02:45-03:00): low=89 -> hits TP=90 (WIN)
    bars = [
        (102.0, 103.0, 101.0, 102.0),  # 0: LONG signal
        (101.0, 102.0, 99.5, 101.5),   # 1: fills LONG
        (101.5, 112.0, 94.0, 108.0),   # 2: both SL=95 & TP=110 hit! Conservative SL wins
        (102.0, 103.0, 101.0, 102.0),  # 3: neutral
        (98.0, 99.0, 97.5, 98.0),      # 4: SHORT signal (entry 100)
        (98.0, 99.0, 97.0, 98.5),      # 5: wait 1
        (98.5, 99.0, 97.5, 98.0),      # 6: wait 2 -> expires (entry_expiry_bars=2)
        (98.0, 99.0, 97.0, 98.0),      # 7: SHORT signal 2 (entry 100, SL 105, TP 90)
        (98.5, 100.5, 98.0, 99.0),     # 8: fills SHORT
        (99.0, 99.5, 89.0, 90.0),      # 9: hits TP=90 (WIN)
    ]
    dataset = _simple_base_dataset(start_time=t0, bars_ohlc=bars)

    def evaluator(*, instrument: str, evaluation_time: datetime, **_: Any) -> TradeSetup:
        if evaluation_time == t0 + timedelta(minutes=15):
            return _dummy_setup(
                instrument=instrument, eval_time=evaluation_time, direction="LONG",
                entry_low=99.0, entry_high=101.0, stop_loss=95.0, target_price=110.0
            )
        if evaluation_time == t0 + timedelta(minutes=75):
            return _dummy_setup(
                instrument=instrument, eval_time=evaluation_time, direction="SHORT",
                entry_low=99.0, entry_high=101.0, stop_loss=105.0, target_price=90.0
            )
        if evaluation_time == t0 + timedelta(minutes=120):
            return _dummy_setup(
                instrument=instrument, eval_time=evaluation_time, direction="SHORT",
                entry_low=99.0, entry_high=101.0, stop_loss=105.0, target_price=90.0
            )
        return _dummy_setup(
            instrument=instrument, eval_time=evaluation_time, direction="NO_TRADE"
        )

    cfg = BacktestConfig(
        initial_capital=10000.0,
        position_notional=1000.0,
        fee_rate=0.001,        # 10 bps per side
        slippage_bps=10.0,     # 10 bps adverse slippage
        entry_expiry_bars=2,
        apply_slippage_to_targets=False,
    )
    res = run_backtest(dataset, config=cfg, signal_evaluator=evaluator)

    assert res.metrics.total_signals == 3
    assert res.metrics.executed_trades == 2
    assert res.metrics.unfilled_signals == 1
    assert res.metrics.winning_trades == 1
    assert res.metrics.losing_trades == 1

    # Verify LONG conservative conflict loss math
    long_trade = next(e for e in res.journal if e.direction == "LONG")
    assert long_trade.both_sl_tp_touched is True
    assert long_trade.exit_reason == "STOP_LOSS_AMBIGUOUS_BAR"
    assert long_trade.outcome == "LOSS"
    expected_entry = 100.0 * 1.001
    expected_exit = 95.0 * 0.999
    qty = 1000.0 / expected_entry
    expected_gross = qty * (expected_exit - expected_entry)
    expected_fees = qty * (expected_entry + expected_exit) * 0.001
    expected_slip = qty * ((expected_entry - 100.0) + (95.0 - expected_exit))
    assert long_trade.entry_fill_price == pytest.approx(expected_entry)
    assert long_trade.exit_price == pytest.approx(expected_exit)
    assert long_trade.gross_pnl == pytest.approx(expected_gross)
    assert long_trade.fees == pytest.approx(expected_fees)
    assert long_trade.slippage_cost == pytest.approx(expected_slip)
    assert long_trade.net_pnl == pytest.approx(expected_gross - expected_fees)
    assert long_trade.realized_r == pytest.approx(
        long_trade.net_pnl / (qty * (expected_entry - 95.0))
    )

    # Verify unfilled SHORT signal
    expired = [e for e in res.journal if e.execution_status == "EXPIRED"]
    assert len(expired) == 1
    assert expired[0].outcome == "NO_FILL"

    # Verify SHORT winning trade + analytics + drawdown + breakdowns
    short_win = next(
        e for e in res.journal if e.direction == "SHORT" and e.execution_status == "EXECUTED"
    )
    assert short_win.outcome == "WIN"
    assert res.metrics.max_drawdown == pytest.approx(abs(long_trade.net_pnl))
    assert res.metrics.profit_factor == pytest.approx(
        short_win.net_pnl / abs(long_trade.net_pnl)
    )
    assert res.metrics.win_rate == pytest.approx(0.5)
    assert res.metrics.expectancy == pytest.approx(res.metrics.net_pnl / 2.0)
    assert "BTCUSD" in res.metrics.by_instrument
    assert "LONG" in res.metrics.by_direction and "SHORT" in res.metrics.by_direction
    assert "15m" in res.metrics.by_timeframe
    assert res.metrics.sample_size_warning is not None


def test_same_bar_entry_protection_overlapping_skip_and_edge_metrics() -> None:
    t0 = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    # Bar 0 closes -> LONG signal (entry 100, SL 95, TP 110)
    # Bar 1 fills at 100 AND high=112 (no SL): with allow_same_bar_entry_and_tp=False, does NOT claim TP on bar 1!
    # Also Bar 1 closes -> another LONG signal -> SKIPPED_ACTIVE_TRADE while Bar 1 opened position
    # Bar 2 hits TP=110 -> WIN
    # Bar 3 closes -> LONG signal (entry 100, SL 95, TP 110)
    # Bar 4 opens at 101, drops to 94 (touches both 100 entry and 95 SL on fill bar) -> STOP_LOSS_SAME_BAR_AS_ENTRY
    bars = [
        (101.0, 102.0, 100.5, 101.5),  # 0: signal 1
        (101.0, 112.0, 99.5, 108.0),   # 1: fill 1 (TP touched same bar, ignored), signal 2 skipped
        (108.0, 111.0, 106.0, 110.5),  # 2: TP 1 closed
        (102.0, 103.0, 101.0, 102.0),  # 3: signal 3
        (101.0, 101.5, 94.0, 94.5),    # 4: fills 100 AND stops at 95 same bar
    ]
    dataset = _simple_base_dataset(start_time=t0, bars_ohlc=bars)

    def evaluator(*, instrument: str, evaluation_time: datetime, **_: Any) -> TradeSetup:
        idx = int((evaluation_time - t0).total_seconds() // 900) - 1
        if idx in (0, 1, 3):
            return _dummy_setup(
                instrument=instrument, eval_time=evaluation_time, direction="LONG",
                entry_low=99.0, entry_high=101.0, stop_loss=95.0, target_price=110.0,
            )
        return _dummy_setup(
            instrument=instrument, eval_time=evaluation_time, direction="NO_TRADE"
        )

    cfg = BacktestConfig(fee_rate=0.0, slippage_bps=0.0, allow_same_bar_entry_and_tp=False)
    res = run_backtest(dataset, config=cfg, signal_evaluator=evaluator)

    skipped = [e for e in res.journal if e.execution_status == "SKIPPED_ACTIVE_TRADE"]
    assert len(skipped) == 1
    trade1 = res.journal[0]
    assert trade1.exit_timestamp == t0 + timedelta(minutes=45)  # Closed bar 2, NOT bar 1!
    assert trade1.bars_held == 2
    same_bar_sl = [e for e in res.journal if e.exit_reason == "STOP_LOSS_SAME_BAR_AS_ENTRY"]
    assert len(same_bar_sl) == 1

    # Zero-trade edge metrics (never divides by zero)
    zero_metrics = compute_backtest_metrics([], cfg)
    assert zero_metrics.executed_trades == 0
    assert zero_metrics.win_rate is None
    assert zero_metrics.profit_factor is None
    assert zero_metrics.expectancy is None
    assert zero_metrics.max_drawdown == 0.0
    assert zero_metrics.final_equity == cfg.initial_capital
    assert zero_metrics.sample_size_warning is not None

    # Zero-loss edge case: profit_factor stays None rather than dividing by zero
    zero_loss_metrics = compute_backtest_metrics([trade1], cfg)
    assert zero_loss_metrics.winning_trades == 1
    assert zero_loss_metrics.losing_trades == 0
    assert zero_loss_metrics.profit_factor is None


def test_missing_historical_candles_rejected_by_strategy_engine() -> None:
    dataset = _simple_base_dataset(bar_count=35)
    candles_15m = list(dataset.series_by_resolution["15m"].candles)
    missing_ts = candles_15m[10].timestamp
    del candles_15m[10]
    broken = dataset.model_copy(
        update={
            "series_by_resolution": {
                **dataset.series_by_resolution,
                "15m": NormalizedCandleSeries(
                    symbol="BTCUSD",
                    resolution="15m",
                    candles=candles_15m,
                    missing_timestamps=[missing_ts],
                ),
            }
        }
    )
    res = run_backtest(broken, config=BacktestConfig(fee_rate=0.0, slippage_bps=0.0))
    assert res.data_validation.is_valid is False
    assert missing_ts in res.data_validation.missing_candles_by_timeframe["15m"]
    assert res.metrics.executed_trades == 0
    assert any(
        "Missing candle gap" in reason or "Missing candle reported" in reason
        for entry in res.journal
        for reason in entry.rejection_reasons
    )


def test_chronological_train_test_validation_and_overfitting_diagnostics() -> None:
    t0 = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    # 10 bars: first 6 train (1 win), last 4 test (1 loss) -> positive IS vs negative OOS triggers warning
    bars = [
        (101.0, 102.0, 100.5, 101.5),  # 0: train LONG signal
        (101.0, 102.0, 99.5, 101.5),   # 1: train fill
        (102.0, 111.0, 101.0, 110.5),  # 2: train TP WIN
        (105.0, 106.0, 104.0, 105.0),  # 3
        (105.0, 106.0, 104.0, 105.0),  # 4
        (105.0, 106.0, 104.0, 105.0),  # 5
        (102.0, 103.0, 101.0, 102.0),  # 6: test LONG signal
        (101.0, 102.0, 99.5, 100.5),   # 7: test fill
        (100.0, 101.0, 94.0, 94.5),    # 8: test SL LOSS
        (95.0, 96.0, 94.0, 95.0),      # 9
    ]
    dataset = _simple_base_dataset(start_time=t0, bars_ohlc=bars)

    def evaluator(*, instrument: str, evaluation_time: datetime, **_: Any) -> TradeSetup:
        idx = int((evaluation_time - t0).total_seconds() // 900) - 1
        if idx in (0, 6):
            return _dummy_setup(
                instrument=instrument, eval_time=evaluation_time, direction="LONG",
                entry_low=99.0, entry_high=101.0, stop_loss=95.0, target_price=110.0,
            )
        return _dummy_setup(
            instrument=instrument, eval_time=evaluation_time, direction="NO_TRADE"
        )

    cfg = BacktestConfig(fee_rate=0.0, slippage_bps=0.0, min_reliable_sample_size=10)
    tt = run_train_test_backtest(
        dataset, config=cfg, train_ratio=0.6, signal_evaluator=evaluator
    )

    assert tt.config_hash == tt.in_sample.config_hash == tt.out_of_sample.config_hash
    assert tt.split_info.train_evaluation_end < tt.split_info.test_evaluation_start
    assert tt.in_sample.metrics.net_pnl > 0.0
    assert tt.out_of_sample.metrics.net_pnl < 0.0
    assert tt.diagnostics.win_rate_delta == pytest.approx(-1.0)
    assert any("overfitting risk" in w.lower() for w in tt.diagnostics.risk_warnings)

    # Reproducibility: repeating with identical dataset & config returns identical hashes and metrics
    tt_repeat = run_train_test_backtest(
        dataset, config=cfg, train_ratio=0.6, signal_evaluator=evaluator
    )
    assert tt_repeat == tt
