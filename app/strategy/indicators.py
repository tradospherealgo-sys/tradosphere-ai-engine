"""Deterministic technical indicator calculations."""

from __future__ import annotations

from collections.abc import Sequence
import math

from app.market_data.normalizer import NormalizedCandle, SupportedResolution
from app.strategy.schemas import TimeframeEmaState


def calculate_ema_series(closes: Sequence[float], period: int) -> list[float]:
    """Compute an Exponential Moving Average (EMA) seeded by the initial SMA.

    Formulas:
      - alpha = 2 / (period + 1)
      - EMA[0] = sum(closes[:period]) / period  (corresponding to closes[period - 1])
      - EMA[t] = alpha * closes[period - 1 + t] + (1 - alpha) * EMA[t - 1]
    """
    if period < 2:
        raise ValueError("EMA period must be >= 2")
    if len(closes) < period:
        raise ValueError(
            f"Insufficient closes ({len(closes)}) for EMA period {period}"
        )
    for idx, price in enumerate(closes):
        if not math.isfinite(price) or price <= 0:
            raise ValueError(f"Invalid close price at index {idx}: {price!r}")

    alpha = 2.0 / (period + 1)
    sma_seed = sum(closes[:period]) / period
    ema_values: list[float] = [sma_seed]

    prev_ema = sma_seed
    for close in closes[period:]:
        curr_ema = (alpha * close) + ((1.0 - alpha) * prev_ema)
        ema_values.append(curr_ema)
        prev_ema = curr_ema

    return ema_values


def calculate_ema_state(
    candles: Sequence[NormalizedCandle],
    resolution: SupportedResolution,
    *,
    period: int = 9,
    min_warmup_bars: int = 27,
    slope_lookback: int = 1,
) -> TimeframeEmaState:
    """Calculate EMA state using completed candles only."""
    if min_warmup_bars < period + slope_lookback:
        raise ValueError("min_warmup_bars must be >= period + slope_lookback")
    if len(candles) < min_warmup_bars:
        raise ValueError(
            f"Insufficient completed candles for {resolution}: {len(candles)} < {min_warmup_bars}"
        )

    for prev, curr in zip(candles, candles[1:]):
        if curr.timestamp <= prev.timestamp:
            raise ValueError(
                f"Candles for {resolution} must be strictly ascending by timestamp"
            )
    for c in candles:
        if not c.is_complete or c.is_future:
            raise ValueError(
                f"Cannot compute EMA on incomplete or future candle at {c.timestamp.isoformat()}"
            )

    closes = [c.close for c in candles]
    ema_series = calculate_ema_series(closes, period)
    latest_ema = ema_series[-1]
    prev_ema = ema_series[-1 - slope_lookback]
    latest_candle = candles[-1]

    if latest_candle.close > latest_ema and latest_ema > prev_ema:
        bias = "bullish"
    elif latest_candle.close < latest_ema and latest_ema < prev_ema:
        bias = "bearish"
    else:
        bias = "neutral"

    return TimeframeEmaState(
        resolution=resolution,
        period=period,
        ema_value=latest_ema,
        previous_ema_value=prev_ema,
        latest_close=latest_candle.close,
        latest_timestamp=latest_candle.timestamp,
        latest_close_time=latest_candle.close_time,
        bias=bias,
        bar_count=len(candles),
    )
