"""Typed, frozen schemas for Tradosphere Core Intelligence outputs."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.market_data.normalizer import SupportedResolution
from app.strategy.schemas import LiquiditySweep, SwingPoint

Direction = Literal["bullish", "bearish"]
Regime = Literal["bullish", "bearish", "ranging", "undetermined"]
Bias = Literal["bullish", "bearish", "mixed", "undetermined"]


class StructureEvent(BaseModel):
    """BOS or CHoCH event anchored to a confirmed swing break."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    kind: Literal["BOS", "CHoCH"]
    direction: Direction
    broken_swing: SwingPoint
    break_candle_timestamp: datetime
    break_candle_close_time: datetime
    break_price: float
    displacement_pct: float


class OrderBlock(BaseModel):
    """Order-block candidate: last opposing candle before an impulse break.

    Methodology (documented, not folklore):
      - For a bullish break (close above a confirmed swing high): the order
        block is the last *bearish* candle (close < open) preceding the break
        candle, within `lookback` bars. Low/high define the zone.
      - Symmetric for bearish.
      - The break candle must satisfy a displacement requirement (H1).
      - This is a candidate; institutional attribution is NOT claimed.
    """

    model_config = ConfigDict(frozen=True)

    block_id: str
    direction: Direction
    zone_low: float
    zone_high: float
    origin_timestamp: datetime
    origin_close_time: datetime
    break_event_id: str
    break_displacement_pct: float
    mitigated: bool = False
    mitigated_at: datetime | None = None
    invalidated: bool = False
    invalidated_at: datetime | None = None


class FairValueGap(BaseModel):
    """Three-bar imbalance between wick extremes.

    Causality (B4):
      - The gap is defined by bars i-1 and i+1 and is only CONFIRMABLE after
        bar i+1 closes. `confirmed_at = candles[i+1].close_time`.
      - `middle_bar_timestamp` is kept purely for chart-positioning; consumers
        running a backtest MUST key off `confirmed_at`.
    """

    model_config = ConfigDict(frozen=True)

    fvg_id: str
    direction: Direction
    zone_low: float
    zone_high: float
    middle_bar_timestamp: datetime
    confirmed_at: datetime
    mitigated: bool = False
    mitigated_at: datetime | None = None


class EqualLevels(BaseModel):
    """Cluster of equal/near-equal swing highs or lows within tolerance.

    Limitation: clustering is ANCHOR-DEPENDENT (price-sorted single-pass).
    Two different input orderings can yield different cluster boundaries in
    pathological cases. This is acceptable because swing input order is
    deterministic in this pipeline, but centroid-based clustering would be a
    strict improvement.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["equal_highs", "equal_lows"]
    price: float
    members: list[SwingPoint] = Field(default_factory=list)


class LiquidityPool(BaseModel):
    """Candidate pool of resting liquidity above/below an equal-levels cluster."""

    model_config = ConfigDict(frozen=True)

    pool_id: str
    side: Literal["buy_side", "sell_side"]
    price: float
    source: EqualLevels
    swept: bool = False
    swept_at: datetime | None = None


class MarketStructureLabel(BaseModel):
    """HH/HL/LH/LL classification of a confirmed swing relative to its prior peer."""

    model_config = ConfigDict(frozen=True)

    swing: SwingPoint
    label: Literal["HH", "HL", "LH", "LL", "initial"]


class MarketStructureSnapshot(BaseModel):
    """Structural state for a single timeframe."""

    model_config = ConfigDict(frozen=True)

    timeframe: SupportedResolution
    regime: Regime
    labels: list[MarketStructureLabel] = Field(default_factory=list)
    last_bos: StructureEvent | None = None
    last_choch: StructureEvent | None = None
    notes: list[str] = Field(default_factory=list)


class SMCReport(BaseModel):
    """Per-timeframe SMC output."""

    model_config = ConfigDict(frozen=True)

    timeframe: SupportedResolution
    swings: list[SwingPoint] = Field(default_factory=list)
    structure_events: list[StructureEvent] = Field(default_factory=list)
    order_blocks: list[OrderBlock] = Field(default_factory=list)
    fair_value_gaps: list[FairValueGap] = Field(default_factory=list)
    equal_levels: list[EqualLevels] = Field(default_factory=list)
    liquidity_pools: list[LiquidityPool] = Field(default_factory=list)
    liquidity_sweeps: list[LiquiditySweep] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class VolumeNode(BaseModel):
    """A single bin in a volume-at-price profile."""

    model_config = ConfigDict(frozen=True)

    price_low: float
    price_high: float
    volume: float


class VolumeProfile(BaseModel):
    """Session or rolling volume profile.

    Methodology:
      - `ohlcv_uniform`: each candle's volume is distributed UNIFORMLY across
        the bins its [low, high] range covers. This is an approximation and
        is NOT exact traded volume at price. Documented limitation.
      - `trade_level`: produced from tick-level tape when wired through
        `build_profile_from_trades` (not reachable in production today).
    Value area expansion is single-bin outward (higher of left/right
    neighbor); differs slightly from the TPO "pair-expansion" convention.
    HVN/LVN thresholds use mean ± stdev as a distribution-free rule; users
    who want fixed percentile thresholds should swap this helper.
    """

    model_config = ConfigDict(frozen=True)

    method: Literal["ohlcv_uniform", "trade_level"]
    bin_count: int
    nodes: list[VolumeNode] = Field(default_factory=list)
    poc: float | None = None
    vah: float | None = None
    val: float | None = None
    hvn: list[VolumeNode] = Field(default_factory=list)
    lvn: list[VolumeNode] = Field(default_factory=list)
    total_volume: float = 0.0
    value_area_volume: float = 0.0


class VolumeReport(BaseModel):
    """Per-timeframe volume intelligence.

    `volume_expansion` (renamed from `confirmation` in audit H-M6) is
    direction-agnostic: it reports whether traded volume is expanding or
    contracting over the window, NOT whether price and volume agree. Fusion
    reconciles expansion against regime.
    """

    model_config = ConfigDict(frozen=True)

    timeframe: SupportedResolution
    profile: VolumeProfile
    rvol: float | None = None
    rvol_lookback: int = 0
    anomalies: list[datetime] = Field(default_factory=list)
    volume_expansion: Literal["expanding", "contracting", "neutral", "insufficient"] = (
        "insufficient"
    )
    notes: list[str] = Field(default_factory=list)


class OrderFlowAvailability(BaseModel):
    """Which order-flow channels have real data, which are placeholders."""

    model_config = ConfigDict(frozen=True)

    trade_prints: bool = False
    book_l2_snapshot: bool = False
    book_l2_updates: bool = False
    historical_trades: bool = False
    missing_channels: list[str] = Field(default_factory=list)


class OrderFlowReport(BaseModel):
    """Order-flow derived signals. Fields are None when data is unavailable.

    CVD is a RUNNING SUM seeded from `cvd_seed`. Session rollover is the
    CALLER's responsibility: the adapter does not know session boundaries and
    will never clear or reset CVD implicitly.
    """

    model_config = ConfigDict(frozen=True)

    timeframe: SupportedResolution
    availability: OrderFlowAvailability
    buy_volume: float | None = None
    sell_volume: float | None = None
    delta: float | None = None
    cvd: float | None = None
    book_imbalance: float | None = None
    absorption_candidates: list[datetime] = Field(default_factory=list)
    aggressive_pressure: Literal["buy", "sell", "balanced", "unknown"] = "unknown"
    duplicates_dropped: int = 0
    out_of_order_dropped: int = 0
    notes: list[str] = Field(default_factory=list)


class SetupCandidate(BaseModel):
    """A structured, non-executable setup candidate surfaced by fusion."""

    model_config = ConfigDict(frozen=True)

    direction: Direction
    rationale: list[str] = Field(default_factory=list)
    entry_hint_low: float | None = None
    entry_hint_high: float | None = None
    invalidation_price: float | None = None
    anchor_event_id: str | None = None


class IntelligenceScores(BaseModel):
    """Audit H2: replace single uncalibrated 'confidence' with three measures.

    - directional_score in [-1, 1]: signed evidence tilt. +1 = all evidence
      bullish, -1 = all bearish, 0 = balanced or no evidence.
      Formula: (bullish - bearish) / max(bullish + bearish, 1).
    - evidence_strength in [0, 1]: how much evidence exists, bounded by a
      saturation constant K. Formula: min(1, (bullish + bearish) / K).
    - conflict_ratio in [0, 1]: conflicts relative to total raw evidence.
      Formula: conflicts / max(bullish + bearish + conflicts, 1).
    NONE of these is a calibrated probability. Treating them as win-rates
    without out-of-sample calibration would be malpractice.
    """

    model_config = ConfigDict(frozen=True)

    directional_score: float
    evidence_strength: float
    conflict_ratio: float
    methodology: str


class IntelligenceReport(BaseModel):
    """Top-level fusion output. See fusion.build_intelligence."""

    model_config = ConfigDict(frozen=True)

    instrument: str
    primary_timeframe: SupportedResolution
    generated_at: datetime
    regime: Regime
    directional_bias: Bias
    structure: dict[SupportedResolution, MarketStructureSnapshot] = Field(default_factory=dict)
    smc: dict[SupportedResolution, SMCReport] = Field(default_factory=dict)
    volume: dict[SupportedResolution, VolumeReport] = Field(default_factory=dict)
    order_flow: dict[SupportedResolution, OrderFlowReport] = Field(default_factory=dict)
    bullish_evidence: list[str] = Field(default_factory=list)
    bearish_evidence: list[str] = Field(default_factory=list)
    conflicting_evidence: list[str] = Field(default_factory=list)
    signal_freshness_seconds: float | None = None
    per_timeframe_freshness_seconds: dict[SupportedResolution, float] = Field(
        default_factory=dict
    )
    data_quality_ok: bool
    data_quality_issues: list[str] = Field(default_factory=list)
    setup_candidates: list[SetupCandidate] = Field(default_factory=list)
    invalidation_conditions: list[str] = Field(default_factory=list)
    no_trade_reasons: list[str] = Field(default_factory=list)
    scores: IntelligenceScores
