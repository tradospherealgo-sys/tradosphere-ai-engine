"""Deterministic confluence evaluation combining sweeps, pivots, Fib, and EMA 9."""

from __future__ import annotations

from collections.abc import Sequence

from app.strategy.schemas import (
    ConfluenceEvidence,
    DailyPivotLevels,
    FibonacciRetracement,
    LiquiditySweep,
    MultiTimeframeEmaAlignment,
    StrategyConfig,
)


def _within_tolerance(price: float, level: float, tolerance_pct: float) -> bool:
    if level <= 0:
        return False
    return abs(price - level) / level <= tolerance_pct


def _collect_matching_levels(
    *,
    sweep: LiquiditySweep,
    direction: str,
    daily_pivots: DailyPivotLevels,
    swing_retracement: FibonacciRetracement | None,
    tolerance_pct: float,
) -> list[str]:
    reference_prices = (sweep.swept_swing.price, sweep.reclaim_close_price)
    matched: list[str] = []

    if direction == "bullish":
        pivot_candidates = (
            ("pivot_pp", daily_pivots.pp),
            ("pivot_s1", daily_pivots.s1),
            ("pivot_s2", daily_pivots.s2),
            ("pivot_s3", daily_pivots.s3),
            ("pivot_prev_low", daily_pivots.prev_low),
        )
    else:
        pivot_candidates = (
            ("pivot_pp", daily_pivots.pp),
            ("pivot_r1", daily_pivots.r1),
            ("pivot_r2", daily_pivots.r2),
            ("pivot_r3", daily_pivots.r3),
            ("pivot_prev_high", daily_pivots.prev_high),
        )

    for label, level_price in pivot_candidates:
        if any(_within_tolerance(ref, level_price, tolerance_pct) for ref in reference_prices):
            matched.append(label)

    if swing_retracement is not None and swing_retracement.direction == direction:
        for ratio_label, level_price in swing_retracement.levels.items():
            if any(_within_tolerance(ref, level_price, tolerance_pct) for ref in reference_prices):
                matched.append(f"swing_fib_{ratio_label}")

    return matched


def evaluate_confluence(
    *,
    sweeps: Sequence[LiquiditySweep],
    daily_pivots: DailyPivotLevels | None,
    swing_retracement: FibonacciRetracement | None,
    ema_alignment: MultiTimeframeEmaAlignment,
    config: StrategyConfig,
) -> ConfluenceEvidence:
    """Evaluate bullish, bearish, conflicting, or insufficient technical confluence."""
    bullish_sweeps = [s for s in sweeps if s.direction == "bullish"]
    bearish_sweeps = [s for s in sweeps if s.direction == "bearish"]

    bullish_factors: list[str] = []
    bearish_factors: list[str] = []
    conflicts: list[str] = []

    if ema_alignment.alignment == "bullish":
        bullish_factors.append("EMA 9 bullish across 4h, 1h, 15m, 5m")
    elif ema_alignment.alignment == "bearish":
        bearish_factors.append("EMA 9 bearish across 4h, 1h, 15m, 5m")
    elif ema_alignment.alignment == "mixed":
        conflicts.append(
            "EMA 9 multi-timeframe alignment is mixed across 4h, 1h, 15m, 5m"
        )

    if bullish_sweeps:
        bullish_factors.append(f"Detected {len(bullish_sweeps)} bullish liquidity sweep(s)")
    if bearish_sweeps:
        bearish_factors.append(f"Detected {len(bearish_sweeps)} bearish liquidity sweep(s)")

    if bullish_sweeps and bearish_sweeps:
        conflicts.append(
            "Conflicting bullish and bearish liquidity sweeps within lookback window"
        )
    if ema_alignment.alignment == "bullish" and bearish_sweeps and not bullish_sweeps:
        conflicts.append("Bearish liquidity sweep conflicts with bullish MTF EMA alignment")
    if ema_alignment.alignment == "bearish" and bullish_sweeps and not bearish_sweeps:
        conflicts.append("Bullish liquidity sweep conflicts with bearish MTF EMA alignment")

    if ema_alignment.alignment == "insufficient" or daily_pivots is None:
        return ConfluenceEvidence(
            condition="insufficient",
            liquidity_sweeps=list(sweeps),
            daily_pivots=daily_pivots,
            swing_retracement=swing_retracement,
            ema_alignment=ema_alignment,
            bullish_factors=bullish_factors,
            bearish_factors=bearish_factors,
            conflicts=conflicts,
        )

    if conflicts:
        return ConfluenceEvidence(
            condition="conflicting",
            liquidity_sweeps=list(sweeps),
            daily_pivots=daily_pivots,
            swing_retracement=swing_retracement,
            ema_alignment=ema_alignment,
            bullish_factors=bullish_factors,
            bearish_factors=bearish_factors,
            conflicts=conflicts,
        )

    matched_levels: list[str] = []
    if ema_alignment.alignment == "bullish" and bullish_sweeps:
        matched_levels = _collect_matching_levels(
            sweep=bullish_sweeps[-1],
            direction="bullish",
            daily_pivots=daily_pivots,
            swing_retracement=swing_retracement,
            tolerance_pct=config.confluence_price_tolerance_pct,
        )
        if matched_levels:
            bullish_factors.append(
                f"Fibonacci level confluence: {', '.join(matched_levels)}"
            )
            return ConfluenceEvidence(
                condition="bullish",
                liquidity_sweeps=list(sweeps),
                daily_pivots=daily_pivots,
                swing_retracement=swing_retracement,
                ema_alignment=ema_alignment,
                matched_levels=matched_levels,
                bullish_factors=bullish_factors,
                bearish_factors=bearish_factors,
                conflicts=conflicts,
            )

    if ema_alignment.alignment == "bearish" and bearish_sweeps:
        matched_levels = _collect_matching_levels(
            sweep=bearish_sweeps[-1],
            direction="bearish",
            daily_pivots=daily_pivots,
            swing_retracement=swing_retracement,
            tolerance_pct=config.confluence_price_tolerance_pct,
        )
        if matched_levels:
            bearish_factors.append(
                f"Fibonacci level confluence: {', '.join(matched_levels)}"
            )
            return ConfluenceEvidence(
                condition="bearish",
                liquidity_sweeps=list(sweeps),
                daily_pivots=daily_pivots,
                swing_retracement=swing_retracement,
                ema_alignment=ema_alignment,
                matched_levels=matched_levels,
                bullish_factors=bullish_factors,
                bearish_factors=bearish_factors,
                conflicts=conflicts,
            )

    return ConfluenceEvidence(
        condition="insufficient",
        liquidity_sweeps=list(sweeps),
        daily_pivots=daily_pivots,
        swing_retracement=swing_retracement,
        ema_alignment=ema_alignment,
        matched_levels=matched_levels,
        bullish_factors=bullish_factors,
        bearish_factors=bearish_factors,
        conflicts=conflicts,
    )
