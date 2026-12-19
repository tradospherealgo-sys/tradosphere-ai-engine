"""Task 26D audit — liquidity-sweep detector causality / prefix stability.

Root cause being guarded: ``detect_liquidity_sweeps`` scans only the last
``lookback_bars`` candles of the series it is given, so its output depends on
where the series ENDS.  Historical feature generation must use the full-scan
mode (``lookback_bars=None``), which is prefix-stable.  The legacy
implementation is embedded below verbatim as a differential oracle.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from app.market_data.normalizer import NormalizedCandle
from app.strategy.schemas import LiquiditySweep, SwingPoint  # noqa: F401
from app.strategy.swings import detect_confirmed_swings, detect_liquidity_sweeps
from collections.abc import Sequence
from app.market_data.normalizer import SupportedResolution

STEP = 300


def _candles(n: int, seed: int, vol: float = 0.006) -> list[NormalizedCandle]:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, vol, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, n)))
    t0 = datetime(2025, 1, 1, tzinfo=timezone.utc)
    out = []
    for i in range(n):
        ts = t0 + timedelta(seconds=STEP * i)
        out.append(NormalizedCandle(
            symbol="X", resolution="5m", timestamp=ts,
            close_time=ts + timedelta(seconds=STEP),
            open=float(open_[i]), high=float(high[i]), low=float(low[i]),
            close=float(close[i]), volume=1.0, is_complete=True))
    return out


def _legacy_detect_liquidity_sweeps(
    candles: Sequence[NormalizedCandle],
    swings: Sequence[SwingPoint],
    *,
    timeframe: SupportedResolution,
    lookback_bars: int = 20,
    min_penetration_pct: float = 0.0,
    reclaim_tolerance_pct: float = 0.0,
) -> list[LiquiditySweep]:
    """Detect bullish and bearish sweeps of previously confirmed intact swings.

    Look-ahead rule: A swing point `s` is eligible to be swept by `candles[k]`
    ONLY if `s.confirmed_at <= candles[k].timestamp` AND no earlier bar in
    `(s.bar_index, k)` already penetrated or closed beyond `s.price`.
    """
    if lookback_bars < 1:
        raise ValueError("lookback_bars must be >= 1")
    if min_penetration_pct < 0.0 or reclaim_tolerance_pct < 0.0:
        raise ValueError("Sweep tolerances cannot be negative")
    if not candles or not swings:
        return []

    start_idx = max(0, len(candles) - lookback_bars)
    sweeps: list[LiquiditySweep] = []

    for swing in swings:
        for k in range(start_idx, len(candles)):
            candle = candles[k]
            if k <= swing.bar_index:
                continue
            # Strict anti-look-ahead: swing must be confirmed before sweep candle opens.
            if swing.confirmed_at > candle.timestamp:
                continue

            if swing.kind == "low":
                # Swing must still be intact prior to candle k
                if any(candles[m].low < swing.price for m in range(swing.bar_index + 1, k)):
                    break
                if candle.low >= swing.price:
                    continue
                penetration_pct = (swing.price - candle.low) / swing.price
                if penetration_pct < min_penetration_pct:
                    continue
                reclaim_ok = (
                    candle.close > swing.price
                    if reclaim_tolerance_pct == 0.0
                    else candle.close >= swing.price * (1.0 - reclaim_tolerance_pct)
                )
                if reclaim_ok:
                    sweeps.append(
                        LiquiditySweep(
                            direction="bullish",
                            timeframe=timeframe,
                            swept_swing=swing,
                            sweep_candle_timestamp=candle.timestamp,
                            sweep_candle_close_time=candle.close_time,
                            sweep_extreme_price=candle.low,
                            reclaim_close_price=candle.close,
                            penetration_pct=penetration_pct,
                        )
                    )
                # Once penetrated, this swing is consumed regardless of reclaim
                break

            else:  # swing.kind == "high"
                if any(candles[m].high > swing.price for m in range(swing.bar_index + 1, k)):
                    break
                if candle.high <= swing.price:
                    continue
                penetration_pct = (candle.high - swing.price) / swing.price
                if penetration_pct < min_penetration_pct:
                    continue
                reclaim_ok = (
                    candle.close < swing.price
                    if reclaim_tolerance_pct == 0.0
                    else candle.close <= swing.price * (1.0 + reclaim_tolerance_pct)
                )
                if reclaim_ok:
                    sweeps.append(
                        LiquiditySweep(
                            direction="bearish",
                            timeframe=timeframe,
                            swept_swing=swing,
                            sweep_candle_timestamp=candle.timestamp,
                            sweep_candle_close_time=candle.close_time,
                            sweep_extreme_price=candle.high,
                            reclaim_close_price=candle.close,
                            penetration_pct=penetration_pct,
                        )
                    )
                break

    sweeps.sort(key=lambda item: item.sweep_candle_timestamp)
    return sweeps


def _key(s: LiquiditySweep):
    return (s.direction, s.swept_swing.bar_index, s.swept_swing.kind,
            s.sweep_candle_timestamp, round(s.sweep_extreme_price, 12))


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("lookback", [1, 5, 20, 50, 400])
@pytest.mark.parametrize("kwargs", [
    {}, {"min_penetration_pct": 0.001}, {"reclaim_tolerance_pct": 0.002},
])
def test_rewrite_matches_legacy_detector_exactly(seed, lookback, kwargs):
    c = _candles(400, seed)
    sw = detect_confirmed_swings(c)
    old = _legacy_detect_liquidity_sweeps(c, sw, timeframe="5m", lookback_bars=lookback, **kwargs)
    new = detect_liquidity_sweeps(c, sw, timeframe="5m", lookback_bars=lookback, **kwargs)
    assert [_key(x) for x in old] == [_key(x) for x in new]


def test_default_windowed_mode_is_end_anchored_and_NOT_prefix_stable():
    """Documents the root cause: a windowed scan reports different history
    depending on where the series ends."""
    c = _candles(600, 1)
    full = detect_liquidity_sweeps(c, detect_confirmed_swings(c), timeframe="5m", lookback_bars=50)
    pre = c[:400]
    part = detect_liquidity_sweeps(pre, detect_confirmed_swings(pre), timeframe="5m", lookback_bars=50)
    cutoff = pre[-1].close_time
    full_before = {_key(x) for x in full if x.sweep_candle_close_time <= cutoff}
    part_all = {_key(x) for x in part}
    assert full_before != part_all  # windowed detector: prefix-UNSTABLE (known)


@pytest.mark.parametrize("seed", range(8))
def test_full_scan_mode_is_prefix_stable(seed):
    c = _candles(700, seed)
    full = detect_liquidity_sweeps(c, detect_confirmed_swings(c), timeframe="5m", lookback_bars=None)
    assert len(full) > 5
    for cut in (150, 300, 450, 600):
        pre = c[:cut]
        part = detect_liquidity_sweeps(pre, detect_confirmed_swings(pre), timeframe="5m", lookback_bars=None)
        cutoff = pre[-1].close_time
        assert {_key(x) for x in part} == {
            _key(x) for x in full if x.sweep_candle_close_time <= cutoff
        }, f"seed={seed} cut={cut}"


@pytest.mark.parametrize("seed", range(4))
def test_full_scan_mode_immune_to_adversarial_future_perturbation(seed):
    c = _candles(700, seed)
    cut = 400
    base = detect_liquidity_sweeps(c, detect_confirmed_swings(c), timeframe="5m", lookback_bars=None)
    pert = list(c[:cut])
    for x in c[cut:]:
        pert.append(x.model_copy(update=dict(
            open=x.open * 5, high=x.high * 9, low=x.low * 0.1, close=x.close * 0.3)))
    perts = detect_liquidity_sweeps(pert, detect_confirmed_swings(pert), timeframe="5m", lookback_bars=None)
    cutoff = c[cut - 1].close_time
    assert {_key(x) for x in base if x.sweep_candle_close_time <= cutoff} == {
        _key(x) for x in perts if x.sweep_candle_close_time <= cutoff}


def test_full_scan_covers_whole_history_not_just_tail():
    c = _candles(1000, 3)
    sw = detect_confirmed_swings(c)
    full = detect_liquidity_sweeps(c, sw, timeframe="5m", lookback_bars=None)
    assert min(x.sweep_candle_timestamp for x in full) < c[500].timestamp
