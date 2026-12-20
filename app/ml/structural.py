"""Point-in-time causal adapter from the existing SMC / market-structure
engines to bar-indexed ML features (Task 26D).

Design
------
The spec forbids re-running a full detection scan per bar (O(n²)) and
forbids copying the current state backward.  The existing Milestone-1
engines already stamp every event with the timestamp at which it became
knowable:

* ``SwingPoint.confirmed_at``        — right-boundary close.
* ``StructureEvent.break_candle_close_time`` — BOS / CHoCH confirmation.
* ``FairValueGap.confirmed_at``      — third bar's close (B4 fix).
* ``OrderBlock`` — knowable only when its BREAK event closes
  (``StructureEvent.break_candle_close_time`` looked up via
  ``break_event_id``).  ``origin_close_time`` is the close of an EARLIER
  candle and must NOT be used: the block is only identified by the later
  break (26D audit defect D3).
* ``LiquiditySweep.sweep_candle_close_time``.
* Every zone also records an optional ``mitigated_at`` / ``invalidated_at``.
  Those engine timestamps are candle OPEN times of the mitigating candle;
  the event is only knowable at that candle's CLOSE, so the adapter adds
  one bar step (26D audit defect D4).

The adapter runs **one** full-series detection scan per (symbol, TF),
then produces, for each bar whose close is ``ct``, a snapshot derived
only from events whose availability timestamp is ``<= ct`` and whose
mitigation / invalidation timestamp (if any) is ``> ct``.  Historical
states therefore cannot be rewritten by future mitigations.

Zone-selection policy (documented)
----------------------------------
When multiple unmitigated OBs / FVGs are active at ``ct``, the nearest-
to-price one (by midpoint) is exposed.  Ties broken by most-recent
``confirmed_at``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

from app.intelligence.smc import build_smc_report
from app.intelligence.schemas import (
    FairValueGap,
    LiquiditySweep,
    OrderBlock,
    SMCReport,
    StructureEvent,
    SwingPoint,
)
from app.market_data.normalizer import NormalizedCandle, SupportedResolution


# ---------------------------------------------------------------------------
# Feature contract
# ---------------------------------------------------------------------------


STRUCTURAL_FEATURE_COLUMNS: list[str] = [
    # Market structure
    "last_swing_high_price",
    "last_swing_low_price",
    "dist_to_last_swing_high_pct",
    "dist_to_last_swing_low_pct",
    "bars_since_last_bos",
    "bars_since_last_choch",
    "structural_trend",          # +1 last structure break (BOS or CHoCH) bullish, -1 bearish, 0 none
    # Order blocks
    "active_bull_ob_count",
    "active_bear_ob_count",
    "nearest_bull_ob_dist_pct",
    "nearest_bear_ob_dist_pct",
    "nearest_bull_ob_mid_price",
    "nearest_bear_ob_mid_price",
    # FVGs
    "active_bull_fvg_count",
    "active_bear_fvg_count",
    "nearest_bull_fvg_dist_pct",
    "nearest_bear_fvg_dist_pct",
    "nearest_bull_fvg_size_pct",
    "nearest_bear_fvg_size_pct",
    # Liquidity
    "bars_since_last_liquidity_sweep",
    "last_liquidity_sweep_direction",  # +1 up-sweep (bearish reclaim), -1 down-sweep, 0 none
]


STRUCTURAL_FEATURE_VERSION = "26d.1.0"


@dataclass(frozen=True)
class StructuralFeatureDefinition:
    name: str
    group: str  # market_structure | order_block | fair_value_gap | liquidity
    description: str
    required_inputs: tuple[str, ...]
    lookback_bars: int | None
    lookback_description: str
    available_at_rule: str
    causality_constraint: str
    missing_policy: str
    missing_semantics: str
    feature_version: str = STRUCTURAL_FEATURE_VERSION


STRUCTURAL_FEATURE_DEFINITIONS: dict[str, StructuralFeatureDefinition] = {
    "last_swing_high_price": StructuralFeatureDefinition(
        name="last_swing_high_price",
        group="market_structure",
        description="Price of the most recently confirmed fractal swing high (left_bars=3, right_bars=3).",
        required_inputs=("high", "time"),
        lookback_bars=7,
        lookback_description="minimum 7 bars (3 left + center + 3 right) to confirm first swing",
        available_at_rule="swing.confirmed_at <= bar.available_at (close of center + 3 bar)",
        causality_constraint="strictly confirmed swings only; unconfirmed trailing bars never emitted",
        missing_policy="nan_until_first_event",
        missing_semantics="NaN only in initial prefix prior to first confirmed swing high; not zero.",
    ),
    "last_swing_low_price": StructuralFeatureDefinition(
        name="last_swing_low_price",
        group="market_structure",
        description="Price of the most recently confirmed fractal swing low (left_bars=3, right_bars=3).",
        required_inputs=("low", "time"),
        lookback_bars=7,
        lookback_description="minimum 7 bars (3 left + center + 3 right) to confirm first swing",
        available_at_rule="swing.confirmed_at <= bar.available_at (close of center + 3 bar)",
        causality_constraint="strictly confirmed swings only; unconfirmed trailing bars never emitted",
        missing_policy="nan_until_first_event",
        missing_semantics="NaN only in initial prefix prior to first confirmed swing low; not zero.",
    ),
    "dist_to_last_swing_high_pct": StructuralFeatureDefinition(
        name="dist_to_last_swing_high_pct",
        group="market_structure",
        description="(last_swing_high_price - close_t) / close_t.",
        required_inputs=("high", "close", "time"),
        lookback_bars=7,
        lookback_description="minimum 7 bars for first confirmed swing high",
        available_at_rule="swing.confirmed_at <= bar.available_at",
        causality_constraint="uses only confirmed swing highs and bar close at available_at",
        missing_policy="nan_until_first_event",
        missing_semantics="NaN only prior to first confirmed swing high; 0.0 means close equals swing high.",
    ),
    "dist_to_last_swing_low_pct": StructuralFeatureDefinition(
        name="dist_to_last_swing_low_pct",
        group="market_structure",
        description="(last_swing_low_price - close_t) / close_t.",
        required_inputs=("low", "close", "time"),
        lookback_bars=7,
        lookback_description="minimum 7 bars for first confirmed swing low",
        available_at_rule="swing.confirmed_at <= bar.available_at",
        causality_constraint="uses only confirmed swing lows and bar close at available_at",
        missing_policy="nan_until_first_event",
        missing_semantics="NaN only prior to first confirmed swing low; 0.0 means close equals swing low.",
    ),
    "bars_since_last_bos": StructuralFeatureDefinition(
        name="bars_since_last_bos",
        group="market_structure",
        description="(available_at - last_bos.break_candle_close_time) / step_seconds.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="requires at least one confirmed swing followed by a closing break (min >= 8 bars)",
        available_at_rule="event.break_candle_close_time <= bar.available_at",
        causality_constraint="BOS checks confirmed swings only (confirmed_at <= break candle open); oldest unbroken swing first",
        missing_policy="nan_until_first_event",
        missing_semantics="NaN only prior to first BOS; 0.0 means BOS closed on current bar.",
    ),
    "bars_since_last_choch": StructuralFeatureDefinition(
        name="bars_since_last_choch",
        group="market_structure",
        description="(available_at - last_choch.break_candle_close_time) / step_seconds.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="requires at least two opposite-direction structural breaks (every-flip convention)",
        available_at_rule="event.break_candle_close_time <= bar.available_at",
        causality_constraint="CHoCH flips only after a prior confirmed BOS/CHoCH in opposite direction",
        missing_policy="nan_until_first_event",
        missing_semantics="NaN only prior to first CHoCH; 0.0 means CHoCH closed on current bar.",
    ),
    "structural_trend": StructuralFeatureDefinition(
        name="structural_trend",
        group="market_structure",
        description="Direction of most recent confirmed structure break (BOS or CHoCH): +1 bullish, -1 bearish, 0 none.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="event-driven; 0.0 until first BOS/CHoCH confirms",
        available_at_rule="event.break_candle_close_time <= bar.available_at",
        causality_constraint="flips immediately on confirmed BOS or CHoCH close; no future breaks visible",
        missing_policy="zero_before_first_event",
        missing_semantics="0.0 explicitly encodes no confirmed structure break yet; never NaN.",
    ),
    "active_bull_ob_count": StructuralFeatureDefinition(
        name="active_bull_ob_count",
        group="order_block",
        description="Count of active unmitigated and uninvalidated bullish order blocks (last bearish candle within 10 bars before bullish break).",
        required_inputs=("open", "high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="event-driven (lookback=10 bars before each bullish break); 0.0 when none active",
        available_at_rule="break.break_candle_close_time <= ct < min(mitigated_at, invalidated_at) + step",
        causality_constraint="OB exposed at BREAK close (not origin close); mitigation/invalidation shifted +step to close time",
        missing_policy="zero_when_no_active_zone",
        missing_semantics="0.0 means zero active bullish order blocks exist at bar close; never NaN.",
    ),
    "active_bear_ob_count": StructuralFeatureDefinition(
        name="active_bear_ob_count",
        group="order_block",
        description="Count of active unmitigated and uninvalidated bearish order blocks (last bullish candle within 10 bars before bearish break).",
        required_inputs=("open", "high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="event-driven (lookback=10 bars before each bearish break); 0.0 when none active",
        available_at_rule="break.break_candle_close_time <= ct < min(mitigated_at, invalidated_at) + step",
        causality_constraint="OB exposed at BREAK close (not origin close); mitigation/invalidation shifted +step to close time",
        missing_policy="zero_when_no_active_zone",
        missing_semantics="0.0 means zero active bearish order blocks exist at bar close; never NaN.",
    ),
    "nearest_bull_ob_dist_pct": StructuralFeatureDefinition(
        name="nearest_bull_ob_dist_pct",
        group="order_block",
        description="(nearest_active_bull_ob_mid - close_t) / close_t; nearest selected by |mid - close|, tie by newest confirmation.",
        required_inputs=("open", "high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="requires active_bull_ob_count >= 1",
        available_at_rule="break.break_candle_close_time <= ct < min(mitigated_at, invalidated_at) + step",
        causality_constraint="derived strictly from active causal bullish OBs and close_t",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bull_ob_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "nearest_bear_ob_dist_pct": StructuralFeatureDefinition(
        name="nearest_bear_ob_dist_pct",
        group="order_block",
        description="(nearest_active_bear_ob_mid - close_t) / close_t; nearest selected by |mid - close|, tie by newest confirmation.",
        required_inputs=("open", "high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="requires active_bear_ob_count >= 1",
        available_at_rule="break.break_candle_close_time <= ct < min(mitigated_at, invalidated_at) + step",
        causality_constraint="derived strictly from active causal bearish OBs and close_t",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bear_ob_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "nearest_bull_ob_mid_price": StructuralFeatureDefinition(
        name="nearest_bull_ob_mid_price",
        group="order_block",
        description="Midpoint (zone_low + zone_high) / 2 of the nearest active bullish order block.",
        required_inputs=("open", "high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="requires active_bull_ob_count >= 1",
        available_at_rule="break.break_candle_close_time <= ct < min(mitigated_at, invalidated_at) + step",
        causality_constraint="derived strictly from active causal bullish OBs (raw price level; non-stationary)",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bull_ob_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "nearest_bear_ob_mid_price": StructuralFeatureDefinition(
        name="nearest_bear_ob_mid_price",
        group="order_block",
        description="Midpoint (zone_low + zone_high) / 2 of the nearest active bearish order block.",
        required_inputs=("open", "high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="requires active_bear_ob_count >= 1",
        available_at_rule="break.break_candle_close_time <= ct < min(mitigated_at, invalidated_at) + step",
        causality_constraint="derived strictly from active causal bearish OBs (raw price level; non-stationary)",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bear_ob_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "active_bull_fvg_count": StructuralFeatureDefinition(
        name="active_bull_fvg_count",
        group="fair_value_gap",
        description="Count of active unmitigated bullish 3-bar fair value gaps (candle[i+1].low > candle[i-1].high).",
        required_inputs=("high", "low", "time"),
        lookback_bars=3,
        lookback_description="3 bars to confirm each FVG; 0.0 when none active",
        available_at_rule="fvg.confirmed_at <= ct < fvg.mitigated_at + step",
        causality_constraint="confirmed at 3rd bar close; mitigation shifted +step to close time",
        missing_policy="zero_when_no_active_zone",
        missing_semantics="0.0 means zero active bullish FVGs exist at bar close; never NaN.",
    ),
    "active_bear_fvg_count": StructuralFeatureDefinition(
        name="active_bear_fvg_count",
        group="fair_value_gap",
        description="Count of active unmitigated bearish 3-bar fair value gaps (candle[i+1].high < candle[i-1].low).",
        required_inputs=("high", "low", "time"),
        lookback_bars=3,
        lookback_description="3 bars to confirm each FVG; 0.0 when none active",
        available_at_rule="fvg.confirmed_at <= ct < fvg.mitigated_at + step",
        causality_constraint="confirmed at 3rd bar close; mitigation shifted +step to close time",
        missing_policy="zero_when_no_active_zone",
        missing_semantics="0.0 means zero active bearish FVGs exist at bar close; never NaN.",
    ),
    "nearest_bull_fvg_dist_pct": StructuralFeatureDefinition(
        name="nearest_bull_fvg_dist_pct",
        group="fair_value_gap",
        description="(nearest_active_bull_fvg_mid - close_t) / close_t; nearest by |mid - close|, tie by newest confirmation.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=3,
        lookback_description="requires active_bull_fvg_count >= 1",
        available_at_rule="fvg.confirmed_at <= ct < fvg.mitigated_at + step",
        causality_constraint="derived strictly from active causal bullish FVGs and close_t",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bull_fvg_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "nearest_bear_fvg_dist_pct": StructuralFeatureDefinition(
        name="nearest_bear_fvg_dist_pct",
        group="fair_value_gap",
        description="(nearest_active_bear_fvg_mid - close_t) / close_t; nearest by |mid - close|, tie by newest confirmation.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=3,
        lookback_description="requires active_bear_fvg_count >= 1",
        available_at_rule="fvg.confirmed_at <= ct < fvg.mitigated_at + step",
        causality_constraint="derived strictly from active causal bearish FVGs and close_t",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bear_fvg_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "nearest_bull_fvg_size_pct": StructuralFeatureDefinition(
        name="nearest_bull_fvg_size_pct",
        group="fair_value_gap",
        description="(zone_high - zone_low) / close_t for the nearest active bullish FVG.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=3,
        lookback_description="requires active_bull_fvg_count >= 1",
        available_at_rule="fvg.confirmed_at <= ct < fvg.mitigated_at + step",
        causality_constraint="derived strictly from active causal bullish FVGs and close_t",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bull_fvg_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "nearest_bear_fvg_size_pct": StructuralFeatureDefinition(
        name="nearest_bear_fvg_size_pct",
        group="fair_value_gap",
        description="(zone_high - zone_low) / close_t for the nearest active bearish FVG.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=3,
        lookback_description="requires active_bear_fvg_count >= 1",
        available_at_rule="fvg.confirmed_at <= ct < fvg.mitigated_at + step",
        causality_constraint="derived strictly from active causal bearish FVGs and close_t",
        missing_policy="nan_when_no_active_zone",
        missing_semantics="NaN iff active_bear_fvg_count == 0 (no active zone). Do NOT fill with 0.0.",
    ),
    "bars_since_last_liquidity_sweep": StructuralFeatureDefinition(
        name="bars_since_last_liquidity_sweep",
        group="liquidity",
        description="(available_at - last_sweep.sweep_candle_close_time) / step_seconds (full-series scan, sweep_lookback_bars=None).",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="requires at least one confirmed swing followed by penetration + reclaim candle",
        available_at_rule="sweep.sweep_candle_close_time <= bar.available_at",
        causality_constraint="uses sweep_lookback_bars=None (prefix-stable); swing confirmed_at <= sweep open",
        missing_policy="nan_until_first_event",
        missing_semantics="NaN only prior to first liquidity sweep; 0.0 means sweep closed on current bar.",
    ),
    "last_liquidity_sweep_direction": StructuralFeatureDefinition(
        name="last_liquidity_sweep_direction",
        group="liquidity",
        description="Side of most recent sweep: +1 up-sweep (swing high swept, bearish reclaim), -1 down-sweep (swing low swept, bullish reclaim), 0 none.",
        required_inputs=("high", "low", "close", "time"),
        lookback_bars=None,
        lookback_description="event-driven (sweep_lookback_bars=None); 0.0 until first sweep",
        available_at_rule="sweep.sweep_candle_close_time <= bar.available_at",
        causality_constraint="uses sweep_lookback_bars=None (prefix-stable); deterministic tie-break on same-bar opposite sweeps",
        missing_policy="zero_before_first_event",
        missing_semantics="0.0 explicitly encodes no confirmed sweep yet; never NaN. Sign is sweep side, opposite reclaim direction.",
    ),
}


# ---------------------------------------------------------------------------
# NormalizedCandle adapter from parquet
# ---------------------------------------------------------------------------


def _candles_from_df(
    df: pd.DataFrame, *, symbol: str, resolution: SupportedResolution
) -> list[NormalizedCandle]:
    step = _STEP[resolution]
    out: list[NormalizedCandle] = []
    for t, o, h, l, c, v in zip(
        df["time"].astype(int),
        df["open"].astype(float),
        df["high"].astype(float),
        df["low"].astype(float),
        df["close"].astype(float),
        df["volume"].astype(float),
        strict=True,
    ):
        ts = datetime.fromtimestamp(int(t), tz=timezone.utc)
        out.append(
            NormalizedCandle(
                symbol=symbol,
                resolution=resolution,
                timestamp=ts,
                close_time=datetime.fromtimestamp(int(t) + step, tz=timezone.utc),
                open=o,
                high=h,
                low=l,
                close=c,
                volume=v,
                is_complete=True,
            )
        )
    return out


_STEP: dict[str, int] = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}


# ---------------------------------------------------------------------------
# Per-bar snapshot
# ---------------------------------------------------------------------------


@dataclass
class _ActiveZone:
    """Minimal state for an unmitigated OB or FVG."""
    mid: float
    low: float
    high: float
    confirmed_at: float          # unix seconds — when it became knowable
    mitigated_at: float          # unix seconds, inf if not mitigated
    invalidated_at: float        # unix seconds, inf if not invalidated

    @property
    def closed_at(self) -> float:
        return min(self.mitigated_at, self.invalidated_at)


def _pack_obs(
    obs: Iterable[OrderBlock],
    direction: str,
    events_by_id: dict[str, StructureEvent],
    step: int,
) -> list[_ActiveZone]:
    out = []
    for z in obs:
        if z.direction != direction:
            continue
        brk = events_by_id.get(z.break_event_id)
        if brk is None:  # cannot establish availability -> never expose
            continue
        out.append(
            _ActiveZone(
                mid=(z.zone_low + z.zone_high) / 2.0,
                low=z.zone_low,
                high=z.zone_high,
                # Knowable only once the structure break has CLOSED.
                confirmed_at=brk.break_candle_close_time.timestamp(),
                # Engine stamps are candle OPEN times; known at candle close.
                mitigated_at=(z.mitigated_at.timestamp() + step) if z.mitigated_at is not None else float("inf"),
                invalidated_at=(z.invalidated_at.timestamp() + step) if z.invalidated_at is not None else float("inf"),
            )
        )
    return out


def _pack_fvgs(fvgs: Iterable[FairValueGap], direction: str, step: int) -> list[_ActiveZone]:
    out = []
    for z in fvgs:
        if z.direction != direction:
            continue
        out.append(
            _ActiveZone(
                mid=(z.zone_low + z.zone_high) / 2.0,
                low=z.zone_low,
                high=z.zone_high,
                confirmed_at=z.confirmed_at.timestamp(),
                mitigated_at=(z.mitigated_at.timestamp() + step) if z.mitigated_at is not None else float("inf"),
                invalidated_at=float("inf"),
            )
        )
    return out


def _sweep_bars_pass(
    close_times: np.ndarray,
    prices: np.ndarray,
    zones: list[_ActiveZone],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """For each bar (sorted ascending ``close_times``), return
    ``(active_count, nearest_mid, nearest_dist_pct, nearest_size_pct)``
    using only zones whose ``confirmed_at <= ct`` and whose ``closed_at > ct``.
    """
    n = close_times.size
    count = np.zeros(n, dtype=np.float64)
    nearest_mid = np.full(n, np.nan)
    nearest_dist = np.full(n, np.nan)
    nearest_size = np.full(n, np.nan)
    if not zones:
        return count, nearest_mid, nearest_dist, nearest_size

    by_conf = sorted(zones, key=lambda z: z.confirmed_at)
    active: list[_ActiveZone] = []
    ci = 0
    for i in range(n):
        ct = close_times[i]
        while ci < len(by_conf) and by_conf[ci].confirmed_at <= ct:
            active.append(by_conf[ci])
            ci += 1
        if active:
            active = [z for z in active if z.closed_at > ct]
        if not active:
            continue
        count[i] = len(active)
        price = prices[i]
        best = None
        best_key = (float("inf"), float("inf"))
        for z in active:
            # nearest by midpoint; tie -> most recent confirmation
            key = (abs(z.mid - price), -z.confirmed_at)
            if key < best_key:
                best_key = key
                best = z
        if best is not None:
            nearest_mid[i] = best.mid
            nearest_dist[i] = (best.mid - price) / price
            nearest_size[i] = (best.high - best.low) / price
    return count, nearest_mid, nearest_dist, nearest_size


def _swing_pass(
    close_times: np.ndarray,
    prices: np.ndarray,
    swings: list[SwingPoint],
    kind: str,
) -> tuple[np.ndarray, np.ndarray]:
    n = close_times.size
    price_out = np.full(n, np.nan)
    dist_out = np.full(n, np.nan)
    pool = sorted(
        (s for s in swings if s.kind == kind),
        key=lambda s: s.confirmed_at.timestamp(),
    )
    j = 0
    last_price: float | None = None
    for i in range(n):
        ct = close_times[i]
        while j < len(pool) and pool[j].confirmed_at.timestamp() <= ct:
            last_price = pool[j].price
            j += 1
        if last_price is not None:
            price_out[i] = last_price
            dist_out[i] = (last_price - prices[i]) / prices[i]
    return price_out, dist_out


def _event_bars_since(
    close_times: np.ndarray,
    events_ts: list[float],
    step: int,
) -> np.ndarray:
    """Whole BARS elapsed between the bar's close and the latest event whose
    availability time is <= that close (0 = event became known on this very
    bar).  Calendar seconds are divided by the TF step so the unit is
    comparable across timeframes (26D audit defect D5)."""
    n = close_times.size
    out = np.full(n, np.nan)
    pool = sorted(events_ts)
    j = 0
    last_ts: float | None = None
    for i in range(n):
        ct = close_times[i]
        while j < len(pool) and pool[j] <= ct:
            last_ts = pool[j]
            j += 1
        if last_ts is not None:
            out[i] = (ct - last_ts) / step
    return out


def _directional_last(
    close_times: np.ndarray,
    events: list[tuple[float, int]],
) -> np.ndarray:
    """events: sorted list of (ts, direction_sign)."""
    n = close_times.size
    out = np.zeros(n, dtype=np.float64)
    pool = sorted(events, key=lambda e: e[0])
    j = 0
    last_sign = 0
    for i in range(n):
        ct = close_times[i]
        while j < len(pool) and pool[j][0] <= ct:
            last_sign = pool[j][1]
            j += 1
        out[i] = float(last_sign)
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def build_structural_features(
    candles_df: pd.DataFrame,
    *,
    symbol: str,
    resolution: SupportedResolution,
) -> pd.DataFrame:
    """Return a bar-indexed DataFrame of causal structural features.

    The engine is invoked **once** on the full series.  Each bar's
    snapshot is then derived from the stamped confirmation timestamps,
    so historical rows are stable under future candles (proven by
    :mod:`tests.test_ml_structural`).
    """
    if resolution not in _STEP:
        raise ValueError(f"unsupported resolution: {resolution!r}")
    if candles_df.empty:
        return pd.DataFrame(
            columns=["event_time", "available_at", "close_time", *STRUCTURAL_FEATURE_COLUMNS]
        )

    req = ["time", "open", "high", "low", "close", "volume"]
    missing = [c for c in req if c not in candles_df.columns]
    if missing:
        raise ValueError(f"missing required columns: {missing}")
    candles_df = candles_df[req].copy()
    if not np.isfinite(candles_df.to_numpy(dtype=float)).all():
        raise ValueError("non-finite (NaN/inf) value detected in input")
    candles_df = candles_df.sort_values("time").reset_index(drop=True)
    if candles_df["time"].duplicated().any():
        raise ValueError("input contains duplicate 'time' values")

    step = _STEP[resolution]
    candles = _candles_from_df(candles_df, symbol=symbol, resolution=resolution)
    # sweep_lookback_bars=None: scan the WHOLE series (prefix-stable). The
    # default end-anchored 50-bar window would silently drop all history.
    report: SMCReport = build_smc_report(
        candles, timeframe=resolution, sweep_lookback_bars=None
    )

    event_time = candles_df["time"].astype("int64").to_numpy()
    available_at = event_time + step
    close_times = available_at.astype(np.float64)
    prices = candles_df["close"].astype(float).to_numpy()

    out = pd.DataFrame(
        {
            "event_time": event_time,
            "available_at": available_at,
            "close_time": pd.to_datetime(available_at, unit="s", utc=True),
        }
    )
    # swings
    sh_price, sh_dist = _swing_pass(close_times, prices, report.swings, "high")
    sl_price, sl_dist = _swing_pass(close_times, prices, report.swings, "low")
    out["last_swing_high_price"] = sh_price
    out["last_swing_low_price"] = sl_price
    out["dist_to_last_swing_high_pct"] = sh_dist
    out["dist_to_last_swing_low_pct"] = sl_dist
    # BOS / CHoCH  (directions in the engine are "bullish" / "bearish")
    bos_ts = [e.break_candle_close_time.timestamp() for e in report.structure_events if e.kind == "BOS"]
    ch_ts = [e.break_candle_close_time.timestamp() for e in report.structure_events if e.kind == "CHoCH"]
    out["bars_since_last_bos"] = _event_bars_since(close_times, bos_ts, step)
    out["bars_since_last_choch"] = _event_bars_since(close_times, ch_ts, step)
    # Trend = direction of the most recent structure break of ANY kind: a
    # CHoCH is by definition a flip, so it must flip the trend immediately.
    break_signed = [
        (e.break_candle_close_time.timestamp(), 1 if e.direction == "bullish" else -1)
        for e in report.structure_events
    ]
    out["structural_trend"] = _directional_last(close_times, break_signed)
    # Order blocks
    events_by_id = {e.event_id: e for e in report.structure_events}
    for direction, col_count, col_dist, col_mid in (
        ("bullish", "active_bull_ob_count", "nearest_bull_ob_dist_pct", "nearest_bull_ob_mid_price"),
        ("bearish", "active_bear_ob_count", "nearest_bear_ob_dist_pct", "nearest_bear_ob_mid_price"),
    ):
        cnt, mid, dist, _size = _sweep_bars_pass(
            close_times, prices, _pack_obs(report.order_blocks, direction, events_by_id, step)
        )
        out[col_count] = cnt
        out[col_mid] = mid
        out[col_dist] = dist
    # FVGs
    for direction, col_count, col_dist, col_size in (
        ("bullish", "active_bull_fvg_count", "nearest_bull_fvg_dist_pct", "nearest_bull_fvg_size_pct"),
        ("bearish", "active_bear_fvg_count", "nearest_bear_fvg_dist_pct", "nearest_bear_fvg_size_pct"),
    ):
        cnt, _mid, dist, size = _sweep_bars_pass(
            close_times, prices, _pack_fvgs(report.fair_value_gaps, direction, step)
        )
        out[col_count] = cnt
        out[col_dist] = dist
        out[col_size] = size
    # Liquidity sweeps. Engine direction "bearish" = a swing HIGH was swept
    # (up-sweep, +1); "bullish" = a swing LOW was swept (down-sweep, -1).
    sweep_ts = [sw.sweep_candle_close_time.timestamp() for sw in report.liquidity_sweeps]
    out["bars_since_last_liquidity_sweep"] = _event_bars_since(close_times, sweep_ts, step)
    sweep_signed = [
        (sw.sweep_candle_close_time.timestamp(), 1 if sw.direction == "bearish" else -1)
        for sw in report.liquidity_sweeps
    ]
    out["last_liquidity_sweep_direction"] = _directional_last(close_times, sweep_signed)
    # Deterministic, declared column order (the dataset contract).
    return out[["event_time", "available_at", "close_time", *STRUCTURAL_FEATURE_COLUMNS]]
