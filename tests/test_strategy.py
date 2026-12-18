from datetime import datetime, timedelta, timezone

import pytest

from app.exchange.schemas import InstrumentKind
from app.market_data.normalizer import (
    NormalizedCandle,
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
    SupportedResolution,
)
from app.strategy import (
    DailyCandle,
    StrategyConfig,
    calculate_ema_series,
    calculate_ema_state,
    calculate_previous_day_pivots,
    calculate_swing_fibonacci_retracement,
    detect_confirmed_swings,
    detect_liquidity_sweeps,
    evaluate_mtf_ema_alignment,
    evaluate_trade_setup,
)


def _make_candle(
    symbol: str,
    resolution: SupportedResolution,
    open_dt: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
    v: float = 100.0,
    *,
    is_complete: bool = True,
    is_future: bool = False,
) -> NormalizedCandle:
    step = timedelta(seconds=RESOLUTION_SECONDS[resolution])
    return NormalizedCandle(
        symbol=symbol,
        resolution=resolution,
        timestamp=open_dt,
        close_time=open_dt + step,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=v,
        is_complete=is_complete,
        is_future=is_future,
    )


def _make_series(
    symbol: str,
    resolution: SupportedResolution,
    candles: list[NormalizedCandle],
    *,
    missing_timestamps: list[datetime] | None = None,
) -> NormalizedCandleSeries:
    return NormalizedCandleSeries(
        symbol=symbol,
        resolution=resolution,
        candles=candles,
        missing_timestamps=missing_timestamps or [],
    )


def _build_trend_candles(
    symbol: str,
    resolution: SupportedResolution,
    end_close_dt: datetime,
    count: int,
    *,
    start_price: float,
    step_delta: float,
) -> list[NormalizedCandle]:
    step = timedelta(seconds=RESOLUTION_SECONDS[resolution])
    first_open = end_close_dt - (step * count)
    candles: list[NormalizedCandle] = []
    for i in range(count):
        open_dt = first_open + (step * i)
        o = start_price + (step_delta * i)
        c = o + step_delta
        h = max(o, c) + 0.4
        l = min(o, c) - 0.4
        candles.append(_make_candle(symbol, resolution, open_dt, o, h, l, c))
    return candles


def _make_daily(
    symbol: str,
    day_start: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
    *,
    is_complete: bool = True,
    is_future: bool = False,
) -> DailyCandle:
    return DailyCandle(
        symbol=symbol,
        timestamp=day_start,
        close_time=day_start + timedelta(days=1),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=10000.0,
        is_complete=is_complete,
        is_future=is_future,
    )


def test_ema_9_exact_formula_and_bias() -> None:
    closes = [10.0 + i for i in range(11)]  # 10..20
    ema = calculate_ema_series(closes, period=9)
    # SMA of first 9 closes (10..18) = 14.0
    assert ema[0] == pytest.approx(14.0)
    alpha = 2.0 / 10.0  # 0.2
    expected_1 = alpha * 19.0 + (1.0 - alpha) * 14.0  # 15.0
    expected_2 = alpha * 20.0 + (1.0 - alpha) * expected_1  # 16.0
    assert ema[1] == pytest.approx(expected_1)
    assert ema[2] == pytest.approx(expected_2)

    with pytest.raises(ValueError, match="Insufficient closes"):
        calculate_ema_series([10.0, 11.0], period=9)

    with pytest.raises(ValueError, match="Invalid close price"):
        calculate_ema_series([10.0] * 8 + [float("nan")], period=9)


def test_previous_day_fibonacci_pivots_and_session_boundaries() -> None:
    eval_time = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    prev_day = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    curr_day = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    old_day = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)

    # Include older day, prev completed day, and forming current day
    daily = [
        _make_daily("BTCUSD", old_day, 90.0, 95.0, 88.0, 92.0, is_complete=True),
        _make_daily("BTCUSD", prev_day, 92.0, 120.0, 90.0, 105.0, is_complete=True),
        _make_daily("BTCUSD", curr_day, 105.0, 150.0, 80.0, 140.0, is_complete=False),
    ]
    pivots = calculate_previous_day_pivots(daily[1])
    # H=120, L=90, C=105 -> R=30, PP=(120+90+105)/3 = 105.0
    assert pivots.session_date == prev_day.date()
    assert pivots.pp == pytest.approx(105.0)
    assert pivots.r1 == pytest.approx(105.0 + 0.382 * 30.0)
    assert pivots.r2 == pytest.approx(105.0 + 0.618 * 30.0)
    assert pivots.r3 == pytest.approx(105.0 + 1.000 * 30.0)
    assert pivots.s1 == pytest.approx(105.0 - 0.382 * 30.0)
    assert pivots.s2 == pytest.approx(105.0 - 0.618 * 30.0)
    assert pivots.s3 == pytest.approx(105.0 - 1.000 * 30.0)

    # Forming daily candle must be rejected by pivot calculator directly
    with pytest.raises(ValueError, match="completed and non-future"):
        calculate_previous_day_pivots(daily[2])


def test_confirmed_vs_unconfirmed_swings_and_lookahead_sweep_protection() -> None:
    t0 = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    # 12 bars of 15m; bar 3 is swing low (low=95), bars 4,5,6 confirm it at bar 6 close_time!
    # Bar 9 is a low (low=90) that only has 2 trailing bars (10, 11) -> UNCONFIRMED for right_bars=3
    lows = [102, 101, 100, 95, 98, 99, 100, 101, 102, 90, 96, 97]
    candles = []
    for i, low_val in enumerate(lows):
        candles.append(
            _make_candle(
                "BTCUSD",
                "15m",
                t0 + timedelta(minutes=15 * i),
                o=low_val + 3.0,
                h=low_val + 5.0,
                l=float(low_val),
                c=low_val + 4.0,
            )
        )

    swings = detect_confirmed_swings(candles, left_bars=3, right_bars=3)
    swing_lows = [s for s in swings if s.kind == "low"]
    assert len(swing_lows) == 1
    assert swing_lows[0].bar_index == 3
    assert swing_lows[0].price == 95.0
    assert swing_lows[0].confirmed_at == candles[6].close_time

    # Bar 7 sweeps bar 3's swing low (95.0) and closes above it (low=94.5, close=96.0) -> VALID
    candles_with_sweep = list(candles)
    candles_with_sweep[7] = _make_candle(
        "BTCUSD", "15m", candles[7].timestamp, o=96.0, h=97.0, l=94.5, c=96.5
    )
    sweeps = detect_liquidity_sweeps(
        candles_with_sweep, swings, timeframe="15m", lookback_bars=12
    )
    assert len(sweeps) == 1
    assert sweeps[0].direction == "bullish"
    assert sweeps[0].swept_swing.bar_index == 3
    assert sweeps[0].sweep_extreme_price == 94.5
    assert sweeps[0].reclaim_close_price == 96.5

    # Look-ahead test: if bar 5 (BEFORE confirmation at bar 6 close) tries to sweep bar 3, it MUST NOT count
    candles_premature = list(candles)
    candles_premature[5] = _make_candle(
        "BTCUSD", "15m", candles[5].timestamp, o=96.0, h=97.0, l=94.5, c=96.0
    )
    # Note: bar 5's low=94.5 also invalidates bar 3 from even being a swing low!
    swings_premature = detect_confirmed_swings(candles_premature, left_bars=3, right_bars=3)
    assert not any(s.kind == "low" and s.bar_index == 3 for s in swings_premature)


def test_swing_anchor_selection_and_fibonacci_retracement() -> None:
    t0 = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    # Create a clear swing low at bar 3 (100.0) then swing high at bar 8 (200.0)
    prices = [
        (115, 110), (112, 108), (110, 105), (105, 100),
        (112, 106), (118, 110), (130, 120), (160, 145),
        (200, 175), (185, 170), (180, 165), (175, 160),
    ]
    candles = [
        _make_candle(
            "ETHUSD",
            "1h",
            t0 + timedelta(hours=i),
            o=float(l + 2),
            h=float(h),
            l=float(l),
            c=float(h - 2),
        )
        for i, (h, l) in enumerate(prices)
    ]
    swings = detect_confirmed_swings(candles, left_bars=3, right_bars=3)
    fib = calculate_swing_fibonacci_retracement(swings)
    assert fib is not None
    assert fib.direction == "bullish"
    assert fib.anchor_low.price == 100.0
    assert fib.anchor_high.price == 200.0
    assert fib.levels["0.382"] == pytest.approx(200.0 - 0.382 * 100.0)
    assert fib.levels["0.500"] == pytest.approx(150.0)
    assert fib.levels["0.618"] == pytest.approx(200.0 - 0.618 * 100.0)
    assert fib.levels["0.786"] == pytest.approx(200.0 - 0.786 * 100.0)
    assert fib.levels["1.000"] == pytest.approx(100.0)

    # Bearish impulse: confirmed swing high at bar 3 (200.0) then swing low at bar 8 (100.0)
    bear_prices = [
        (185, 170), (188, 175), (192, 180), (200, 185),
        (190, 178), (182, 170), (165, 150), (145, 130),
        (125, 100), (130, 115), (135, 120), (140, 125),
    ]
    bear_candles = [
        _make_candle(
            "ETHUSD",
            "1h",
            t0 + timedelta(hours=i),
            o=float(h - 2),
            h=float(h),
            l=float(l),
            c=float(l + 2),
        )
        for i, (h, l) in enumerate(bear_prices)
    ]
    bear_swings = detect_confirmed_swings(bear_candles, left_bars=3, right_bars=3)
    bear_fib = calculate_swing_fibonacci_retracement(bear_swings)
    assert bear_fib is not None
    assert bear_fib.direction == "bearish"
    assert bear_fib.anchor_high.price == 200.0
    assert bear_fib.anchor_low.price == 100.0
    assert bear_fib.levels["0.382"] == pytest.approx(100.0 + 0.382 * 100.0)
    assert bear_fib.levels["0.500"] == pytest.approx(150.0)
    assert bear_fib.levels["0.618"] == pytest.approx(100.0 + 0.618 * 100.0)
    assert bear_fib.levels["0.786"] == pytest.approx(100.0 + 0.786 * 100.0)
    assert bear_fib.levels["1.000"] == pytest.approx(200.0)


def test_valid_long_and_short_trade_setups_and_no_lookahead() -> None:
    eval_time = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prev_day = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    curr_day = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)

    # --- BULLISH / LONG SCENARIO ---
    # Previous day: H=112, L=90, C=101 -> PP=101, R=22, S1=101 - 0.382*22 = 92.596, R3=123
    daily_bull = [
        _make_daily("BTCUSD", prev_day, 95.0, 112.0, 90.0, 101.0, is_complete=True),
        _make_daily("BTCUSD", curr_day, 101.0, 118.0, 91.0, 115.0, is_complete=False),
    ]

    # Build 40 bars on 4h, 1h, 5m in clear bullish uptrend
    series_bull: dict[SupportedResolution, NormalizedCandleSeries] = {
        "4h": _make_series(
            "BTCUSD", "4h", _build_trend_candles("BTCUSD", "4h", eval_time, 35, start_price=80.0, step_delta=1.0)
        ),
        "1h": _make_series(
            "BTCUSD", "1h", _build_trend_candles("BTCUSD", "1h", eval_time, 35, start_price=85.0, step_delta=0.8)
        ),
        "5m": _make_series(
            "BTCUSD", "5m", _build_trend_candles("BTCUSD", "5m", eval_time, 35, start_price=92.0, step_delta=0.5)
        ),
    }

    # Build 15m candles (32 bars) with a confirmed swing low near S1 (~92.60) at bar 18,
    # confirmed by bars 19..21, then swept at bar 25 (low=92.0, close=93.2) and rising to 108!
    step_15m = timedelta(minutes=15)
    first_15m = eval_time - (step_15m * 32)
    candles_15m: list[NormalizedCandle] = []
    for i in range(32):
        dt = first_15m + (step_15m * i)
        if i < 15:
            o, h, l, c = 94.0 + i * 0.2, 97.5 + i * 0.2, 93.5 + i * 0.2, 94.2 + i * 0.2
        elif i in (15, 16, 17):
            o, h, l, c = 96.0, 96.5, 93.8 - (i - 15) * 0.3, 94.0
        elif i == 18:
            # Swing low at 92.60 (matches S1=92.596!)
            o, h, l, c = 94.0, 94.5, 92.60, 93.4
        elif i in (19, 20, 21):
            # 3 bars confirming bar 18 (confirmed_at = bar 21 close_time)
            o, h, l, c = 93.5 + (i - 19) * 0.4, 95.5 + (i - 19) * 0.5, 93.1, 94.2 + (i - 19) * 0.5
        elif i == 22:
            # Swing high at 99.0
            o, h, l, c = 95.5, 99.0, 95.0, 96.0
        elif i in (23, 24):
            o, h, l, c = 96.0, 97.0, 93.2, 93.6
        elif i == 25:
            # Bullish sweep of bar 18's 92.60 (low=92.10, close=93.10 > 92.60)
            o, h, l, c = 93.4, 94.0, 92.10, 93.10
        else:
            # Strong continuation above rising EMA 9
            base = 93.5 + (i - 25) * 1.4
            o, h, l, c = base, base + 0.8, base - 0.3, base + 0.6
        candles_15m.append(_make_candle("BTCUSD", "15m", dt, o, h, l, c))

    series_bull["15m"] = _make_series("BTCUSD", "15m", candles_15m)

    setup_long = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=series_bull,
        daily_candles=daily_bull,
        evaluation_time=eval_time,
        trigger_timeframe="15m",
    )
    assert setup_long.direction == "LONG"
    assert setup_long.is_underlying_only is True
    assert setup_long.entry_zone is not None
    assert setup_long.entry_zone.low == pytest.approx(92.60)
    assert setup_long.entry_zone.high == pytest.approx(93.10)
    assert setup_long.stop_loss == pytest.approx(92.10 * (1.0 - 0.001))
    assert setup_long.risk_reward is not None and setup_long.risk_reward >= 1.5
    assert len(setup_long.targets) >= 1
    assert setup_long.evidence is not None and "pivot_s1" in setup_long.evidence.matched_levels

    # Look-ahead invariance: appending future/incomplete candles AFTER eval_time MUST NOT alter setup
    future_15m = list(candles_15m) + [
        _make_candle(
            "BTCUSD", "15m", eval_time, 102.0, 120.0, 50.0, 55.0, is_complete=False
        ),
        _make_candle(
            "BTCUSD", "15m", eval_time + timedelta(minutes=15), 55.0, 60.0, 40.0, 42.0, is_complete=True, is_future=True
        ),
    ]
    series_with_future = dict(series_bull)
    series_with_future["15m"] = _make_series("BTCUSD", "15m", future_15m)
    setup_future = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=series_with_future,
        daily_candles=daily_bull,
        evaluation_time=eval_time,
        trigger_timeframe="15m",
    )
    assert setup_future == setup_long

    # --- BEARISH / SHORT SCENARIO ---
    # Previous day: H=110, L=90, C=100 -> PP=100, R=20, R1=107.64
    daily_bear = [_make_daily("BTCUSD", prev_day, 105.0, 110.0, 90.0, 100.0, is_complete=True)]
    series_bear: dict[SupportedResolution, NormalizedCandleSeries] = {
        "4h": _make_series(
            "BTCUSD", "4h", _build_trend_candles("BTCUSD", "4h", eval_time, 35, start_price=140.0, step_delta=-1.0)
        ),
        "1h": _make_series(
            "BTCUSD", "1h", _build_trend_candles("BTCUSD", "1h", eval_time, 35, start_price=135.0, step_delta=-0.8)
        ),
        "5m": _make_series(
            "BTCUSD", "5m", _build_trend_candles("BTCUSD", "5m", eval_time, 35, start_price=120.0, step_delta=-0.5)
        ),
    }
    candles_15m_bear: list[NormalizedCandle] = []
    for i in range(32):
        dt = first_15m + (step_15m * i)
        if i < 15:
            o, h, l, c = 112.0 - i * 0.2, 112.5 - i * 0.2, 105.0, 111.5 - i * 0.2
        elif i in (15, 16, 17):
            o, h, l, c = 106.0, 106.5 + (i - 15) * 0.3, 105.0, 106.2
        elif i == 18:
            # Swing high at 107.65 (matches R1=107.64!)
            o, h, l, c = 106.5, 107.65, 105.8, 106.8
        elif i in (19, 20, 21):
            o, h, l, c = 106.6 - (i - 19) * 0.4, 107.0, 104.5 - (i - 19) * 0.4, 105.5 - (i - 19) * 0.4
        elif i == 22:
            # Swing low at 101.0
            o, h, l, c = 104.0, 104.5, 101.0, 103.5
        elif i in (23, 24):
            o, h, l, c = 103.5, 107.0, 103.0, 106.6
        elif i == 25:
            # Bearish sweep of 107.65 (high=108.20, close=107.20 < 107.65)
            o, h, l, c = 106.8, 108.20, 106.5, 107.20
        else:
            base = 106.5 - (i - 25) * 1.4
            o, h, l, c = base, base + 0.3, base - 0.8, base - 0.6
        candles_15m_bear.append(_make_candle("BTCUSD", "15m", dt, o, h, l, c))

    series_bear["15m"] = _make_series("BTCUSD", "15m", candles_15m_bear)
    setup_short = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=series_bear,
        daily_candles=daily_bear,
        evaluation_time=eval_time,
        trigger_timeframe="15m",
    )
    assert setup_short.direction == "SHORT"
    assert setup_short.stop_loss == pytest.approx(108.20 * (1.0 + 0.001))
    assert setup_short.risk_reward is not None and setup_short.risk_reward >= 1.5
    assert setup_short.evidence is not None and "pivot_r1" in setup_short.evidence.matched_levels


def test_mtf_ema_alignment_mixed_and_conflicting_evidence_returns_no_trade() -> None:
    eval_time = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prev_day = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    daily = [_make_daily("BTCUSD", prev_day, 95.0, 112.0, 90.0, 101.0, is_complete=True)]

    # 4h, 1h, 15m bullish; 5m bearish -> mixed MTF alignment
    series: dict[SupportedResolution, NormalizedCandleSeries] = {
        "4h": _make_series(
            "BTCUSD", "4h", _build_trend_candles("BTCUSD", "4h", eval_time, 30, start_price=80.0, step_delta=1.0)
        ),
        "1h": _make_series(
            "BTCUSD", "1h", _build_trend_candles("BTCUSD", "1h", eval_time, 30, start_price=85.0, step_delta=0.8)
        ),
        "15m": _make_series(
            "BTCUSD", "15m", _build_trend_candles("BTCUSD", "15m", eval_time, 30, start_price=90.0, step_delta=0.6)
        ),
        "5m": _make_series(
            "BTCUSD", "5m", _build_trend_candles("BTCUSD", "5m", eval_time, 30, start_price=120.0, step_delta=-0.6)
        ),
    }

    cleaned = {res: s.candles for res, s in series.items()}
    mtf = evaluate_mtf_ema_alignment(cleaned, config=StrategyConfig())
    assert mtf.alignment == "mixed"

    setup = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert setup.direction == "NO_TRADE"
    assert setup.evidence is not None and setup.evidence.condition == "conflicting"
    assert any("mixed" in r.lower() for r in setup.rejection_reasons)


def test_rejects_missing_stale_incomplete_insufficient_options_and_low_rr() -> None:
    eval_time = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    prev_day = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    daily = [_make_daily("BTCUSD", prev_day, 95.0, 112.0, 90.0, 101.0, is_complete=True)]

    base_series: dict[SupportedResolution, NormalizedCandleSeries] = {
        res: _make_series(
            "BTCUSD", res, _build_trend_candles("BTCUSD", res, eval_time, 30, start_price=90.0, step_delta=0.5)
        )
        for res in ("4h", "1h", "15m", "5m")
    }

    # 1. Options contract must NOT reuse underlying signal
    opt_setup = evaluate_trade_setup(
        instrument="C-BTC-100000-261225",
        market_type=InstrumentKind.CALL_OPTION,
        series_by_resolution=base_series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert opt_setup.direction == "NO_TRADE"
    assert opt_setup.is_underlying_only is False
    assert any("Option" in r for r in opt_setup.rejection_reasons)

    # 2. Missing candle gap in 5m series -> NO_TRADE
    gapped_5m = list(base_series["5m"].candles)
    del gapped_5m[10]
    bad_gap_series = dict(base_series)
    bad_gap_series["5m"] = _make_series("BTCUSD", "5m", gapped_5m)
    gap_setup = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=bad_gap_series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert gap_setup.direction == "NO_TRADE"
    assert gap_setup.data_quality.is_valid is False
    assert any("Missing candle gap" in r for r in gap_setup.rejection_reasons)

    # 3. Stale 5m data (ended 20 minutes before eval_time > 2*5m=10m) -> NO_TRADE
    stale_series = dict(base_series)
    stale_series["5m"] = _make_series(
        "BTCUSD",
        "5m",
        _build_trend_candles(
            "BTCUSD",
            "5m",
            eval_time - timedelta(minutes=20),
            30,
            start_price=90.0,
            step_delta=0.5,
        ),
    )
    stale_setup = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=stale_series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert stale_setup.direction == "NO_TRADE"
    assert any("Stale 5m" in r for r in stale_setup.rejection_reasons)

    # 4. Incomplete candle before eval_time -> NO_TRADE
    inc_candles = list(base_series["15m"].candles)
    last_15m = inc_candles[-1]
    inc_candles[-1] = _make_candle(
        "BTCUSD",
        "15m",
        last_15m.timestamp,
        last_15m.open,
        last_15m.high,
        last_15m.low,
        last_15m.close,
        is_complete=False,
    )
    inc_series = dict(base_series)
    inc_series["15m"] = _make_series("BTCUSD", "15m", inc_candles)
    inc_setup = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=inc_series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert inc_setup.direction == "NO_TRADE"
    assert any("Incomplete" in r for r in inc_setup.rejection_reasons)

    # 5. Insufficient warm-up bars -> NO_TRADE
    short_series = dict(base_series)
    short_series["1h"] = _make_series("BTCUSD", "1h", base_series["1h"].candles[-10:])
    short_setup = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=short_series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert short_setup.direction == "NO_TRADE"
    assert any("Insufficient completed candles" in r for r in short_setup.rejection_reasons)

    # 6. Only forming current daily candle available (missing previous completed day) -> NO_TRADE
    forming_only = [
        _make_daily(
            "BTCUSD",
            datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc),
            101.0,
            115.0,
            95.0,
            110.0,
            is_complete=False,
        )
    ]
    no_prev_day = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=base_series,
        daily_candles=forming_only,
        evaluation_time=eval_time,
    )
    assert no_prev_day.direction == "NO_TRADE"
    assert any("Previous completed UTC daily session" in r for r in no_prev_day.rejection_reasons)

    # 7. Naive evaluation_time rejected
    with pytest.raises(ValueError, match="timezone-aware"):
        evaluate_trade_setup(
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            series_by_resolution=base_series,
            daily_candles=daily,
            evaluation_time=datetime(2026, 12, 15, 12, 0),
        )

    # 8. Unachievable minimum risk/reward rejected -> NO_TRADE
    step_15m = timedelta(minutes=15)
    first_15m = eval_time - (step_15m * 32)
    candles_15m_long: list[NormalizedCandle] = []
    for i in range(32):
        dt = first_15m + (step_15m * i)
        if i < 15:
            o, h, l, c = 94.0 + i * 0.2, 97.5 + i * 0.2, 93.5 + i * 0.2, 94.2 + i * 0.2
        elif i in (15, 16, 17):
            o, h, l, c = 96.0, 96.5, 93.8 - (i - 15) * 0.3, 94.0
        elif i == 18:
            o, h, l, c = 94.0, 94.5, 92.60, 93.4
        elif i in (19, 20, 21):
            o, h, l, c = 93.5 + (i - 19) * 0.4, 95.5 + (i - 19) * 0.5, 93.1, 94.2 + (i - 19) * 0.5
        elif i == 22:
            o, h, l, c = 95.5, 99.0, 95.0, 96.0
        elif i in (23, 24):
            o, h, l, c = 96.0, 97.0, 93.2, 93.6
        elif i == 25:
            o, h, l, c = 93.4, 94.0, 92.10, 93.10
        else:
            base = 93.5 + (i - 25) * 1.4
            o, h, l, c = base, base + 0.8, base - 0.3, base + 0.6
        candles_15m_long.append(_make_candle("BTCUSD", "15m", dt, o, h, l, c))

    low_rr_series = dict(base_series)
    low_rr_series["15m"] = _make_series("BTCUSD", "15m", candles_15m_long)
    low_rr_setup = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=low_rr_series,
        daily_candles=daily,
        evaluation_time=eval_time,
        trigger_timeframe="15m",
        config=StrategyConfig(min_risk_reward=10.0, stop_buffer_pct=0.05),
    )
    assert low_rr_setup.direction == "NO_TRADE"
    assert any("risk/reward" in r.lower() for r in low_rr_setup.rejection_reasons)

    # 9. Malformed OHLCV candle (high < low constructed unchecked) rejected -> NO_TRADE
    malformed_candles = list(base_series["5m"].candles)
    bad_last = malformed_candles[-1]
    malformed_candles[-1] = NormalizedCandle.model_construct(
        symbol=bad_last.symbol,
        resolution=bad_last.resolution,
        timestamp=bad_last.timestamp,
        close_time=bad_last.close_time,
        open=100.0,
        high=90.0,
        low=95.0,
        close=96.0,
        volume=10.0,
        is_complete=True,
        is_future=False,
    )
    malformed_series = dict(base_series)
    malformed_series["5m"] = _make_series("BTCUSD", "5m", malformed_candles)
    malformed_setup = evaluate_trade_setup(
        instrument="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=malformed_series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert malformed_setup.direction == "NO_TRADE"
    assert any("Malformed OHLCV" in r for r in malformed_setup.rejection_reasons)

    # 10. Symbol mismatch between requested instrument and series rejected -> NO_TRADE
    mismatch_setup = evaluate_trade_setup(
        instrument="ETHUSD",
        market_type=InstrumentKind.PERPETUAL,
        series_by_resolution=base_series,
        daily_candles=daily,
        evaluation_time=eval_time,
    )
    assert mismatch_setup.direction == "NO_TRADE"
    assert any("does not match instrument" in r for r in mismatch_setup.rejection_reasons)
