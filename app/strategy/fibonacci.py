"""Previous-day Fibonacci pivot and swing-based Fibonacci retracement calculations."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from app.strategy.schemas import (
    DailyCandle,
    DailyPivotLevels,
    FibonacciRetracement,
    SwingPoint,
)

FIBONACCI_RETRACEMENT_RATIOS: tuple[tuple[str, float], ...] = (
    ("0.382", 0.382),
    ("0.500", 0.500),
    ("0.618", 0.618),
    ("0.786", 0.786),
    ("1.000", 1.000),
)


def calculate_previous_day_pivots(prev_day_candle: DailyCandle) -> DailyPivotLevels:
    """Calculate Fibonacci pivot points strictly from a completed daily session.

    Formulas (H = prev_high, L = prev_low, C = prev_close, R = H - L):
      - PP = (H + L + C) / 3
      - R1 = PP + 0.382 * R,  S1 = PP - 0.382 * R
      - R2 = PP + 0.618 * R,  S2 = PP - 0.618 * R
      - R3 = PP + 1.000 * R,  S3 = PP - 1.000 * R
    """
    if not prev_day_candle.is_complete or prev_day_candle.is_future:
        raise ValueError("Daily candle must be completed and non-future for pivots")

    h = prev_day_candle.high
    l = prev_day_candle.low
    c = prev_day_candle.close
    if h < l or h <= 0 or l <= 0 or c <= 0:
        raise ValueError("Invalid OHLC values on previous daily candle")

    day_range = h - l
    pp = (h + l + c) / 3.0

    return DailyPivotLevels(
        session_date=prev_day_candle.timestamp.date(),
        session_start=prev_day_candle.timestamp,
        session_end=prev_day_candle.close_time,
        prev_high=h,
        prev_low=l,
        prev_close=c,
        pp=pp,
        r1=pp + 0.382 * day_range,
        r2=pp + 0.618 * day_range,
        r3=pp + 1.000 * day_range,
        s1=pp - 0.382 * day_range,
        s2=pp - 0.618 * day_range,
        s3=pp - 1.000 * day_range,
    )


def select_swing_retracement_anchors(
    swings: Sequence[SwingPoint],
) -> tuple[SwingPoint, SwingPoint, Literal["bullish", "bearish"]] | None:
    """Select the most recent confirmed swing high/low impulse pair.

    Returns (anchor_low, anchor_high, direction) where anchor_low.price < anchor_high.price:
      - If the latest swing high occurred after the latest swing low -> 'bullish' impulse.
      - If the latest swing low occurred after the latest swing high -> 'bearish' impulse.
    """
    highs = sorted((s for s in swings if s.kind == "high"), key=lambda s: s.timestamp)
    lows = sorted((s for s in swings if s.kind == "low"), key=lambda s: s.timestamp)
    if not highs or not lows:
        return None

    latest_high = highs[-1]
    latest_low = lows[-1]

    if latest_high.timestamp > latest_low.timestamp:
        # Bullish impulse: find the latest swing low prior to latest_high with low < high
        for candidate_low in reversed(lows):
            if candidate_low.timestamp < latest_high.timestamp and candidate_low.price < latest_high.price:
                return candidate_low, latest_high, "bullish"
    elif latest_low.timestamp > latest_high.timestamp:
        # Bearish impulse: find the latest swing high prior to latest_low with low < high
        for candidate_high in reversed(highs):
            if candidate_high.timestamp < latest_low.timestamp and latest_low.price < candidate_high.price:
                return latest_low, candidate_high, "bearish"

    # Fallback: most recent valid pair with low.price < high.price and distinct timestamps
    for candidate_high in reversed(highs):
        for candidate_low in reversed(lows):
            if candidate_low.price < candidate_high.price and candidate_low.timestamp != candidate_high.timestamp:
                direction: Literal["bullish", "bearish"] = (
                    "bullish"
                    if candidate_high.timestamp > candidate_low.timestamp
                    else "bearish"
                )
                return candidate_low, candidate_high, direction
    return None


def calculate_swing_fibonacci_retracement(
    swings: Sequence[SwingPoint],
) -> FibonacciRetracement | None:
    """Compute swing-based Fibonacci retracement levels from confirmed swing anchors.

    Formulas (L = anchor_low.price, H = anchor_high.price, D = H - L):
      - Bullish retracement (pullback from H toward L): level(r) = H - r * D
      - Bearish retracement (pullback from L toward H): level(r) = L + r * D
    """
    selection = select_swing_retracement_anchors(swings)
    if selection is None:
        return None

    anchor_low, anchor_high, direction = selection
    span = anchor_high.price - anchor_low.price
    if span <= 0:
        return None

    levels: dict[str, float] = {}
    for label, ratio in FIBONACCI_RETRACEMENT_RATIOS:
        if direction == "bullish":
            levels[label] = anchor_high.price - (ratio * span)
        else:
            levels[label] = anchor_low.price + (ratio * span)

    return FibonacciRetracement(
        direction=direction,
        anchor_low=anchor_low,
        anchor_high=anchor_high,
        levels=levels,
    )
