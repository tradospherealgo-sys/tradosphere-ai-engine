"""Smart Money Concepts engine.

Deterministic OHLCV detectors. Each detection carries the evidence used to
produce it and distinguishes confirmed events from provisional candidates.

Methodology (Task 24B corrections applied):
    - Swings are reused from app.strategy.swings (fractal confirmation).
    - BOS = a candle CLOSES beyond the most recent confirmed opposite swing
      extreme, in the direction of the prevailing structure, AND the
      displacement `|close - swing.price| / swing.price` is at least
      `min_displacement_pct` (H1). Default 0.0 = off.
    - CHoCH convention (documented): EVERY direction flip from the prior
      BOS/CHoCH direction is labelled CHoCH. Subsequent same-direction breaks
      remain BOS. This is the "every-flip" convention, distinct from the
      "first-countertrend-only" convention.
    - Order block = last opposing candle within `lookback` bars preceding
      the impulsive break. Zone = that candle's [low, high].
    - FVG = three-bar imbalance. Each FVG carries `confirmed_at =
      candles[i+1].close_time`; downstream BACKTESTS MUST key off that field
      and not `middle_bar_timestamp` (B4).
    - Equal levels = anchor-dependent price clustering within tol pct.
    - Liquidity pools = buy/sell-side liquidity above equal highs / below
      equal lows; `swept` state is populated when a liquidity sweep touches
      the pool price.
    - Mitigation: price trades BACK INTO the zone after the break candle.
    - Invalidation: a candle CLOSES fully beyond the opposite edge.
"""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
from typing import Literal

from app.intelligence.schemas import (
    EqualLevels,
    FairValueGap,
    LiquidityPool,
    OrderBlock,
    SMCReport,
    StructureEvent,
)
from app.market_data.normalizer import NormalizedCandle, SupportedResolution
from app.strategy.schemas import LiquiditySweep, SwingPoint
from app.strategy.swings import detect_confirmed_swings, detect_liquidity_sweeps


def _event_id(prefix: str, *parts: object) -> str:
    raw = "|".join(str(p) for p in parts)
    return f"{prefix}_{hashlib.sha1(raw.encode()).hexdigest()[:12]}"


def detect_bos_and_choch(
    candles: Sequence[NormalizedCandle],
    swings: Sequence[SwingPoint],
    *,
    min_displacement_pct: float = 0.0,
) -> list[StructureEvent]:
    """Detect BOS and CHoCH events in chronological order.

    Rules:
        - Candle k produces a BOS when candle[k].close breaks (closes
          beyond) the most recent confirmed opposite-side swing extreme that
          is intact and confirmed (`swing.confirmed_at <= candle[k].timestamp`)
          and has not already been broken.
        - The displacement `|close - swing.price| / swing.price` must be
          >= `min_displacement_pct` (H1).
        - At most ONE structural break is emitted per candle (the first
          encountered in time-sorted swing order; audit §4 single-break rule).
        - The first event is BOS; a subsequent event whose direction differs
          from the prior one is CHoCH.
    """
    if min_displacement_pct < 0:
        raise ValueError("min_displacement_pct must be >= 0")
    if not candles or not swings:
        return []

    sorted_swings = sorted(swings, key=lambda s: s.bar_index)
    events: list[StructureEvent] = []
    broken_swing_bars: set[int] = set()
    prev_direction: Literal["bullish", "bearish"] | None = None

    for k, candle in enumerate(candles):
        for swing in sorted_swings:
            if swing.bar_index >= k:
                continue
            if swing.bar_index in broken_swing_bars:
                continue
            if swing.confirmed_at > candle.timestamp:
                continue
            direction: Literal["bullish", "bearish"] | None = None
            if swing.kind == "high" and candle.close > swing.price:
                direction = "bullish"
            elif swing.kind == "low" and candle.close < swing.price:
                direction = "bearish"
            if direction is None:
                continue
            disp = abs(candle.close - swing.price) / max(abs(swing.price), 1e-12)
            if disp < min_displacement_pct:
                continue

            kind: Literal["BOS", "CHoCH"] = "BOS"
            if prev_direction is not None and direction != prev_direction:
                kind = "CHoCH"

            events.append(
                StructureEvent(
                    event_id=_event_id("evt", k, swing.bar_index, direction, kind),
                    kind=kind,
                    direction=direction,
                    broken_swing=swing,
                    break_candle_timestamp=candle.timestamp,
                    break_candle_close_time=candle.close_time,
                    break_price=candle.close,
                    displacement_pct=disp,
                )
            )
            broken_swing_bars.add(swing.bar_index)
            prev_direction = direction
            break

    return events


def detect_order_blocks(
    candles: Sequence[NormalizedCandle],
    events: Sequence[StructureEvent],
    *,
    lookback: int = 10,
) -> list[OrderBlock]:
    """For each BOS/CHoCH, find the last opposing candle inside `lookback`."""
    if lookback < 1:
        raise ValueError("lookback must be >= 1")
    if not candles or not events:
        return []

    ts_index = {c.timestamp: i for i, c in enumerate(candles)}
    blocks: list[OrderBlock] = []
    for ev in events:
        break_idx = ts_index.get(ev.break_candle_timestamp)
        if break_idx is None or break_idx == 0:
            continue
        start = max(0, break_idx - lookback)
        chosen_idx: int | None = None
        for j in range(break_idx - 1, start - 1, -1):
            c = candles[j]
            if ev.direction == "bullish" and c.close < c.open:
                chosen_idx = j
                break
            if ev.direction == "bearish" and c.close > c.open:
                chosen_idx = j
                break
        if chosen_idx is None:
            continue
        origin = candles[chosen_idx]
        block = OrderBlock(
            block_id=_event_id("ob", ev.event_id, chosen_idx),
            direction=ev.direction,
            zone_low=origin.low,
            zone_high=origin.high,
            origin_timestamp=origin.timestamp,
            origin_close_time=origin.close_time,
            break_event_id=ev.event_id,
            break_displacement_pct=ev.displacement_pct,
        )
        block = _apply_block_lifecycle(block, candles[break_idx + 1 :])
        blocks.append(block)
    return blocks


def _apply_block_lifecycle(
    block: OrderBlock,
    future: Sequence[NormalizedCandle],
) -> OrderBlock:
    """Set mitigated/invalidated flags from post-break candles only."""
    mitigated_at = None
    invalidated_at = None
    for c in future:
        if not mitigated_at:
            if c.low <= block.zone_high and c.high >= block.zone_low:
                mitigated_at = c.timestamp
        if block.direction == "bullish" and c.close < block.zone_low:
            invalidated_at = c.timestamp
            break
        if block.direction == "bearish" and c.close > block.zone_high:
            invalidated_at = c.timestamp
            break
    return block.model_copy(
        update={
            "mitigated": mitigated_at is not None,
            "mitigated_at": mitigated_at,
            "invalidated": invalidated_at is not None,
            "invalidated_at": invalidated_at,
        }
    )


def detect_fair_value_gaps(
    candles: Sequence[NormalizedCandle],
) -> list[FairValueGap]:
    """Three-bar imbalance detection with correct confirmation timestamp (B4)."""
    if len(candles) < 3:
        return []
    gaps: list[FairValueGap] = []
    for i in range(1, len(candles) - 1):
        a = candles[i - 1]
        mid = candles[i]
        c = candles[i + 1]
        if c.low > a.high:
            gap = FairValueGap(
                fvg_id=_event_id("fvg", i, "bull"),
                direction="bullish",
                zone_low=a.high,
                zone_high=c.low,
                middle_bar_timestamp=mid.timestamp,
                confirmed_at=c.close_time,
            )
            gaps.append(_apply_fvg_lifecycle(gap, candles[i + 2 :]))
        elif c.high < a.low:
            gap = FairValueGap(
                fvg_id=_event_id("fvg", i, "bear"),
                direction="bearish",
                zone_low=c.high,
                zone_high=a.low,
                middle_bar_timestamp=mid.timestamp,
                confirmed_at=c.close_time,
            )
            gaps.append(_apply_fvg_lifecycle(gap, candles[i + 2 :]))
    return gaps


def _apply_fvg_lifecycle(
    gap: FairValueGap, future: Sequence[NormalizedCandle]
) -> FairValueGap:
    for c in future:
        if c.low <= gap.zone_high and c.high >= gap.zone_low:
            return gap.model_copy(update={"mitigated": True, "mitigated_at": c.timestamp})
    return gap


def detect_equal_levels(
    swings: Sequence[SwingPoint],
    *,
    tolerance_pct: float = 0.0015,
    min_members: int = 2,
) -> list[EqualLevels]:
    """Cluster swings whose prices differ by at most tolerance_pct.

    Limitation (documented): single-pass price-sorted anchoring. Alternative
    orderings may produce different cluster boundaries in borderline cases.
    """
    if tolerance_pct < 0:
        raise ValueError("tolerance_pct must be >= 0")
    if min_members < 2:
        raise ValueError("min_members must be >= 2")

    out: list[EqualLevels] = []
    for kind in ("high", "low"):
        pool = sorted(
            [s for s in swings if s.kind == kind], key=lambda s: s.price
        )
        used: set[int] = set()
        for i, anchor in enumerate(pool):
            if i in used:
                continue
            cluster = [anchor]
            used_idxs = {i}
            for j in range(i + 1, len(pool)):
                if j in used:
                    continue
                if abs(pool[j].price - anchor.price) / max(abs(anchor.price), 1e-9) <= tolerance_pct:
                    cluster.append(pool[j])
                    used_idxs.add(j)
            if len(cluster) >= min_members:
                used.update(used_idxs)
                avg = sum(s.price for s in cluster) / len(cluster)
                out.append(
                    EqualLevels(
                        kind="equal_highs" if kind == "high" else "equal_lows",
                        price=avg,
                        members=sorted(cluster, key=lambda s: s.timestamp),
                    )
                )
    return out


def derive_liquidity_pools(
    equal_levels: Sequence[EqualLevels],
    sweeps: Sequence[LiquiditySweep] | None = None,
    *,
    match_tolerance_pct: float = 0.002,
) -> list[LiquidityPool]:
    """Materialize liquidity pools and mark `swept` when a sweep touches them."""
    pools: list[LiquidityPool] = []
    sweep_list = list(sweeps or [])
    for lvl in equal_levels:
        swept_at = None
        for sw in sweep_list:
            if lvl.kind == "equal_highs" and sw.direction == "bearish":
                # bearish sweep takes buy-side liquidity above equal highs
                if (
                    abs(sw.sweep_extreme_price - lvl.price) / max(abs(lvl.price), 1e-9)
                    <= match_tolerance_pct
                ):
                    swept_at = sw.sweep_candle_close_time
                    break
            if lvl.kind == "equal_lows" and sw.direction == "bullish":
                if (
                    abs(sw.sweep_extreme_price - lvl.price) / max(abs(lvl.price), 1e-9)
                    <= match_tolerance_pct
                ):
                    swept_at = sw.sweep_candle_close_time
                    break
        side = "buy_side" if lvl.kind == "equal_highs" else "sell_side"
        pools.append(
            LiquidityPool(
                pool_id=_event_id("liq", side, round(lvl.price, 6)),
                side=side,
                price=lvl.price,
                source=lvl,
                swept=swept_at is not None,
                swept_at=swept_at,
            )
        )
    return pools


def build_smc_report(
    candles: Sequence[NormalizedCandle],
    *,
    timeframe: SupportedResolution,
    swing_left_bars: int = 3,
    swing_right_bars: int = 3,
    order_block_lookback: int = 10,
    equal_level_tolerance_pct: float = 0.0015,
    sweep_lookback_bars: int | None = 50,
    min_bos_displacement_pct: float = 0.0,
) -> SMCReport:
    """Produce an SMC report for a single timeframe."""
    notes: list[str] = []
    if len(candles) < swing_left_bars + swing_right_bars + 5:
        notes.append(
            f"insufficient_candles:{len(candles)}<{swing_left_bars + swing_right_bars + 5}"
        )
        return SMCReport(timeframe=timeframe, notes=notes)

    swings = detect_confirmed_swings(
        candles, left_bars=swing_left_bars, right_bars=swing_right_bars
    )
    events = detect_bos_and_choch(
        candles, swings, min_displacement_pct=min_bos_displacement_pct
    )
    blocks = detect_order_blocks(candles, events, lookback=order_block_lookback)
    gaps = detect_fair_value_gaps(candles)
    equals = detect_equal_levels(swings, tolerance_pct=equal_level_tolerance_pct)
    sweeps: list[LiquiditySweep] = detect_liquidity_sweeps(
        candles, swings, timeframe=timeframe, lookback_bars=sweep_lookback_bars
    )
    pools = derive_liquidity_pools(equals, sweeps)

    return SMCReport(
        timeframe=timeframe,
        swings=swings,
        structure_events=events,
        order_blocks=blocks,
        fair_value_gaps=gaps,
        equal_levels=equals,
        liquidity_pools=pools,
        liquidity_sweeps=sweeps,
        notes=notes,
    )
