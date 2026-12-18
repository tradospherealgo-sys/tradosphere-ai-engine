"""Multi-timeframe EMA 9 alignment analysis across 4H, 1H, 15M, and 5M."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from app.market_data.normalizer import NormalizedCandle, SupportedResolution
from app.strategy.indicators import calculate_ema_state
from app.strategy.schemas import (
    MultiTimeframeEmaAlignment,
    REQUIRED_EMA_TIMEFRAMES,
    StrategyConfig,
    TimeframeEmaState,
)


def evaluate_mtf_ema_alignment(
    candles_by_resolution: Mapping[SupportedResolution, Sequence[NormalizedCandle]],
    *,
    config: StrategyConfig,
) -> MultiTimeframeEmaAlignment:
    """Evaluate EMA alignment across 4H, 1H, 15M, and 5M completed candles."""
    states: dict[SupportedResolution, TimeframeEmaState] = {}
    notes: list[str] = []

    for res in REQUIRED_EMA_TIMEFRAMES:
        candles = candles_by_resolution.get(res)
        if not candles or len(candles) < config.ema_min_warmup_bars:
            count = len(candles) if candles else 0
            notes.append(
                f"Insufficient completed candles on {res}: {count} < {config.ema_min_warmup_bars}"
            )
            continue
        try:
            states[res] = calculate_ema_state(
                candles,
                res,
                period=config.ema_period,
                min_warmup_bars=config.ema_min_warmup_bars,
                slope_lookback=config.ema_slope_lookback,
            )
        except ValueError as exc:
            notes.append(f"EMA calculation failed on {res}: {exc}")

    if len(states) != len(REQUIRED_EMA_TIMEFRAMES):
        return MultiTimeframeEmaAlignment(
            alignment="insufficient",
            timeframes=states,
            notes=notes,
        )

    biases = {res: state.bias for res, state in states.items()}
    if all(b == "bullish" for b in biases.values()):
        alignment = "bullish"
    elif all(b == "bearish" for b in biases.values()):
        alignment = "bearish"
    else:
        alignment = "mixed"
        notes.append(
            "Mixed EMA biases: " + ", ".join(f"{r}={b}" for r, b in biases.items())
        )

    return MultiTimeframeEmaAlignment(
        alignment=alignment,
        timeframes=states,
        notes=notes,
    )
