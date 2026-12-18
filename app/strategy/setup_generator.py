"""Deterministic manual trade-setup generation (LONG, SHORT, NO_TRADE)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal

from app.exchange.schemas import InstrumentKind
from app.market_data.normalizer import NormalizedCandle, NormalizedCandleSeries, SupportedResolution
from app.strategy.confluence import evaluate_confluence
from app.strategy.data_quality import coerce_utc_datetime, validate_strategy_inputs
from app.strategy.ema_alignment import evaluate_mtf_ema_alignment
from app.strategy.fibonacci import (
    calculate_previous_day_pivots,
    calculate_swing_fibonacci_retracement,
)
from app.strategy.schemas import (
    ConfluenceEvidence,
    DailyCandle,
    DailyPivotLevels,
    DataQualityReport,
    EntryZone,
    FibonacciRetracement,
    LiquiditySweep,
    StrategyConfig,
    TargetLevel,
    TradeSetup,
)
from app.strategy.swings import detect_confirmed_swings, detect_liquidity_sweeps

_OPTION_MARKET_TYPES = frozenset({InstrumentKind.CALL_OPTION, InstrumentKind.PUT_OPTION})
_SUPPORTED_UNDERLYING_TYPES = frozenset(
    {InstrumentKind.PERPETUAL, InstrumentKind.DATED_FUTURE, InstrumentKind.SPOT}
)


def _no_trade(
    *,
    instrument: str,
    market_type: InstrumentKind,
    is_underlying_only: bool,
    relevant_timeframe: SupportedResolution | None,
    setup_timestamp: datetime,
    data_quality: DataQualityReport,
    rejection_reasons: list[str],
    evidence: ConfluenceEvidence | None = None,
) -> TradeSetup:
    return TradeSetup(
        instrument=instrument,
        market_type=market_type,
        is_underlying_only=is_underlying_only,
        direction="NO_TRADE",
        entry_zone=None,
        stop_loss=None,
        targets=[],
        risk_reward=None,
        relevant_timeframe=relevant_timeframe,
        setup_timestamp=setup_timestamp,
        evidence=evidence,
        data_quality=data_quality,
        rejection_reasons=rejection_reasons,
    )


def _find_post_sweep_stop_breach(
    *,
    trigger_candles: Sequence[NormalizedCandle],
    sweep: LiquiditySweep,
    direction: Literal["LONG", "SHORT"],
    stop_loss: float,
    evaluation_time: datetime,
) -> NormalizedCandle | None:
    """Return the first completed candle after the sweep that touches or exceeds stop_loss.

    Semantics:
    - Inspects only completed, non-future trigger candles strictly after the sweep/reclaim
      candle (`candle.timestamp > sweep.sweep_candle_timestamp`, which also enforces
      `candle.timestamp >= sweep.sweep_candle_close_time` on contiguous bars) and with
      `candle.close_time <= evaluation_time` (preserving causal backtesting / zero look-ahead).
    - The sweep/reclaim candle itself is excluded so same-candle wick + reclaim is valid.
    - Stop breach uses inclusive touch semantics matching backtesting execution:
      `candle.low <= stop_loss` for LONG and `candle.high >= stop_loss` for SHORT.
    """
    for candle in trigger_candles:
        if not candle.is_complete or candle.is_future:
            continue
        if candle.timestamp <= sweep.sweep_candle_timestamp:
            continue
        if candle.close_time > evaluation_time:
            continue
        if direction == "LONG" and candle.low <= stop_loss:
            return candle
        if direction == "SHORT" and candle.high >= stop_loss:
            return candle
    return None


def _build_structural_targets(
    *,
    direction: str,
    entry_zone: EntryZone,
    stop_loss: float,
    daily_pivots: DailyPivotLevels,
    swing_retracement: FibonacciRetracement | None,
    min_risk_reward: float,
) -> list[TargetLevel]:
    entry_mid = entry_zone.midpoint
    risk = (
        (entry_mid - stop_loss) if direction == "LONG" else (stop_loss - entry_mid)
    )
    if risk <= 0:
        return []

    raw_levels: list[tuple[str, float]] = [
        ("pivot_pp", daily_pivots.pp),
    ]
    if direction == "LONG":
        raw_levels.extend(
            [
                ("pivot_r1", daily_pivots.r1),
                ("pivot_r2", daily_pivots.r2),
                ("pivot_r3", daily_pivots.r3),
                ("pivot_prev_high", daily_pivots.prev_high),
            ]
        )
        if swing_retracement is not None:
            raw_levels.append(("swing_high", swing_retracement.anchor_high.price))
        filtered = [
            (label, price) for label, price in raw_levels if price > entry_zone.high
        ]
        filtered.sort(key=lambda item: item[1])
    else:
        raw_levels.extend(
            [
                ("pivot_s1", daily_pivots.s1),
                ("pivot_s2", daily_pivots.s2),
                ("pivot_s3", daily_pivots.s3),
                ("pivot_prev_low", daily_pivots.prev_low),
            ]
        )
        if swing_retracement is not None:
            raw_levels.append(("swing_low", swing_retracement.anchor_low.price))
        filtered = [
            (label, price) for label, price in raw_levels if price < entry_zone.low
        ]
        filtered.sort(key=lambda item: item[1], reverse=True)

    targets: list[TargetLevel] = []
    seen_prices: set[float] = set()
    for label, price in filtered:
        rounded = round(price, 12)
        if rounded in seen_prices:
            continue
        reward = abs(price - entry_mid)
        rr = reward / risk
        if rr >= min_risk_reward:
            seen_prices.add(rounded)
            targets.append(TargetLevel(label=label, price=price, risk_reward=rr))
    return targets


def evaluate_trade_setup(
    *,
    instrument: str,
    market_type: InstrumentKind,
    series_by_resolution: Mapping[SupportedResolution, NormalizedCandleSeries],
    daily_candles: Sequence[DailyCandle] | None,
    evaluation_time: datetime,
    trigger_timeframe: SupportedResolution = "15m",
    config: StrategyConfig | None = None,
    is_tradable: bool = True,
) -> TradeSetup:
    """Evaluate market data and produce a deterministic LONG, SHORT, or NO_TRADE setup."""
    clean_instrument = instrument.strip()
    if not clean_instrument:
        raise ValueError("instrument must be non-empty")

    eval_utc = coerce_utc_datetime(evaluation_time)
    cfg = config or StrategyConfig()
    is_underlying = market_type in _SUPPORTED_UNDERLYING_TYPES

    empty_quality = DataQualityReport(
        is_valid=False,
        evaluation_time=eval_utc,
        rejection_reasons=[],
    )

    if not is_tradable:
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=is_underlying,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=empty_quality,
            rejection_reasons=["Instrument is marked non-tradable"],
        )

    if market_type in _OPTION_MARKET_TYPES:
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=False,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=empty_quality,
            rejection_reasons=[
                "Option contracts require dedicated options analytics; underlying signal cannot be applied directly to options"
            ],
        )

    if market_type not in _SUPPORTED_UNDERLYING_TYPES:
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=False,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=empty_quality,
            rejection_reasons=[f"Unsupported instrument market type: {market_type.value}"],
        )

    cleaned, prev_daily, quality_report = validate_strategy_inputs(
        series_by_resolution=series_by_resolution,
        daily_candles=daily_candles,
        trigger_timeframe=trigger_timeframe,
        evaluation_time=eval_utc,
        config=cfg,
        instrument=clean_instrument,
    )
    if not quality_report.is_valid or prev_daily is None:
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=True,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=quality_report,
            rejection_reasons=list(quality_report.rejection_reasons),
        )

    ema_alignment = evaluate_mtf_ema_alignment(cleaned, config=cfg)
    daily_pivots = calculate_previous_day_pivots(prev_daily)
    trigger_candles = cleaned[trigger_timeframe]
    swings = detect_confirmed_swings(
        trigger_candles,
        left_bars=cfg.swing_left_bars,
        right_bars=cfg.swing_right_bars,
    )
    swing_retracement = calculate_swing_fibonacci_retracement(swings)
    sweeps = detect_liquidity_sweeps(
        trigger_candles,
        swings,
        timeframe=trigger_timeframe,
        lookback_bars=cfg.sweep_lookback_bars,
        min_penetration_pct=cfg.min_sweep_penetration_pct,
        reclaim_tolerance_pct=cfg.reclaim_tolerance_pct,
    )

    evidence = evaluate_confluence(
        sweeps=sweeps,
        daily_pivots=daily_pivots,
        swing_retracement=swing_retracement,
        ema_alignment=ema_alignment,
        config=cfg,
    )

    if evidence.condition == "conflicting":
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=True,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=quality_report,
            rejection_reasons=list(evidence.conflicts) or ["Conflicting technical evidence"],
            evidence=evidence,
        )

    if evidence.condition == "insufficient":
        reasons: list[str] = []
        if not sweeps:
            reasons.append("No confirmed liquidity sweep detected in lookback window")
        if not evidence.matched_levels:
            reasons.append("No Fibonacci pivot or swing retracement confluence")
        if ema_alignment.notes:
            reasons.extend(ema_alignment.notes)
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=True,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=quality_report,
            rejection_reasons=reasons or ["Insufficient technical confluence"],
            evidence=evidence,
        )

    direction = "LONG" if evidence.condition == "bullish" else "SHORT"
    sweep: LiquiditySweep = [
        s for s in sweeps if s.direction == evidence.condition
    ][-1]

    entry_zone = EntryZone(
        low=min(sweep.swept_swing.price, sweep.reclaim_close_price),
        high=max(sweep.swept_swing.price, sweep.reclaim_close_price),
    )
    if direction == "LONG":
        stop_loss = sweep.sweep_extreme_price * (1.0 - cfg.stop_buffer_pct)
    else:
        stop_loss = sweep.sweep_extreme_price * (1.0 + cfg.stop_buffer_pct)

    breaching_candle = _find_post_sweep_stop_breach(
        trigger_candles=trigger_candles,
        sweep=sweep,
        direction=direction,
        stop_loss=stop_loss,
        evaluation_time=eval_utc,
    )
    if breaching_candle is not None:
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=True,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=quality_report,
            rejection_reasons=[
                f"Post-sweep stop-loss ({stop_loss:.6f}) breached at "
                f"{breaching_candle.timestamp.isoformat()} prior to evaluation_time"
            ],
            evidence=evidence,
        )

    targets = _build_structural_targets(
        direction=direction,
        entry_zone=entry_zone,
        stop_loss=stop_loss,
        daily_pivots=daily_pivots,
        swing_retracement=swing_retracement,
        min_risk_reward=cfg.min_risk_reward,
    )
    if not targets:
        return _no_trade(
            instrument=clean_instrument,
            market_type=market_type,
            is_underlying_only=True,
            relevant_timeframe=trigger_timeframe,
            setup_timestamp=eval_utc,
            data_quality=quality_report,
            rejection_reasons=[
                f"No structural target achieves minimum risk/reward ({cfg.min_risk_reward})"
            ],
            evidence=evidence,
        )

    return TradeSetup(
        instrument=clean_instrument,
        market_type=market_type,
        is_underlying_only=True,
        direction=direction,
        entry_zone=entry_zone,
        stop_loss=stop_loss,
        targets=targets,
        risk_reward=targets[0].risk_reward,
        relevant_timeframe=trigger_timeframe,
        setup_timestamp=eval_utc,
        evidence=evidence,
        data_quality=quality_report,
        rejection_reasons=[],
    )
