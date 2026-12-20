"""Confirmed swing-point and liquidity-sweep detection without look-ahead bias."""

from __future__ import annotations

from collections.abc import Sequence

from app.market_data.normalizer import NormalizedCandle, SupportedResolution
from app.strategy.schemas import LiquiditySweep, SwingPoint


def detect_confirmed_swings(
    candles: Sequence[NormalizedCandle],
    *,
    left_bars: int = 3,
    right_bars: int = 3,
) -> list[SwingPoint]:
    """Detect fractal swing highs/lows confirmed strictly after right_bars close.

    A bar at index i is a confirmed swing ONLY once candle (i + right_bars) has
    closed; `confirmed_at` is set to `candles[i + right_bars].close_time`.
    Unconfirmed trailing bars are never emitted.
    """
    if left_bars < 1 or right_bars < 1:
        raise ValueError("left_bars and right_bars must be >= 1")
    for c in candles:
        if not c.is_complete or c.is_future:
            raise ValueError(
                f"Swing detection requires completed non-future candles (got {c.timestamp.isoformat()})"
            )

    total = len(candles)
    if total < left_bars + right_bars + 1:
        return []

    swings: list[SwingPoint] = []
    for idx in range(left_bars, total - right_bars):
        center = candles[idx]
        window = [candles[j] for j in range(idx - left_bars, idx + right_bars + 1) if j != idx]
        confirmed_at = candles[idx + right_bars].close_time

        if all(center.high > neighbor.high for neighbor in window):
            swings.append(
                SwingPoint(
                    kind="high",
                    price=center.high,
                    timestamp=center.timestamp,
                    confirmed_at=confirmed_at,
                    bar_index=idx,
                )
            )
        if all(center.low < neighbor.low for neighbor in window):
            swings.append(
                SwingPoint(
                    kind="low",
                    price=center.low,
                    timestamp=center.timestamp,
                    confirmed_at=confirmed_at,
                    bar_index=idx,
                )
            )

    return swings


def detect_liquidity_sweeps(
    candles: Sequence[NormalizedCandle],
    swings: Sequence[SwingPoint],
    *,
    timeframe: SupportedResolution,
    lookback_bars: int | None = 20,
    min_penetration_pct: float = 0.0,
    reclaim_tolerance_pct: float = 0.0,
) -> list[LiquiditySweep]:
    """Detect bullish and bearish sweeps of previously confirmed intact swings.

    Look-ahead rule: A swing point `s` is eligible to be swept by `candles[k]`
    ONLY if `s.confirmed_at <= candles[k].timestamp` AND no earlier bar in
    `(s.bar_index, k)` already penetrated or closed beyond `s.price`.

    ``lookback_bars`` limits which candles may *be the sweep candle*: only the
    last ``lookback_bars`` candles of the supplied series are reported.  This
    window is anchored to the END of the series, so the reported set depends on
    where the series ends (fine for "what swept recently?" live queries, but
    NOT prefix-stable).  Pass ``lookback_bars=None`` to scan the whole series;
    that mode is prefix-stable (a sweep at candle k is reported identically by
    any series that contains candles 0..k) and is what historical / ML feature
    generation must use (Task 26D audit).

    Complexity is O(sum of distance from each swing to its first penetration)
    instead of the previous O(n) scan *per candle* per swing.
    """
    if lookback_bars is not None and lookback_bars < 1:
        raise ValueError("lookback_bars must be >= 1")
    if min_penetration_pct < 0.0 or reclaim_tolerance_pct < 0.0:
        raise ValueError("Sweep tolerances cannot be negative")
    if not candles or not swings:
        return []

    total = len(candles)
    start_idx = 0 if lookback_bars is None else max(0, total - lookback_bars)
    sweeps: list[LiquiditySweep] = []

    for swing in swings:
        for k in range(swing.bar_index + 1, total):
            candle = candles[k]
            if swing.kind == "low":
                if candle.low >= swing.price:
                    continue
            else:
                if candle.high <= swing.price:
                    continue
            # First penetration of this swing: the swing is consumed here,
            # whether or not it yields a reportable sweep.
            if k < start_idx or swing.confirmed_at > candle.timestamp:
                break
            if swing.kind == "low":
                penetration_pct = (swing.price - candle.low) / swing.price
                if penetration_pct < min_penetration_pct:
                    break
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
            else:
                penetration_pct = (candle.high - swing.price) / swing.price
                if penetration_pct < min_penetration_pct:
                    break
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
