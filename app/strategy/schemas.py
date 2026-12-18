"""Typed configuration and output schemas for the Tradosphere deterministic strategy engine."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.exchange.schemas import InstrumentKind
from app.market_data.normalizer import SupportedResolution

REQUIRED_EMA_TIMEFRAMES: tuple[SupportedResolution, ...] = ("4h", "1h", "15m", "5m")


class StrategyConfig(BaseModel):
    """Configurable, deterministic parameters for technical evaluation."""

    model_config = ConfigDict(frozen=True)

    swing_left_bars: int = Field(default=3, ge=1, le=20)
    swing_right_bars: int = Field(default=3, ge=1, le=20)
    sweep_lookback_bars: int = Field(default=20, ge=1, le=200)
    min_sweep_penetration_pct: float = Field(default=0.0, ge=0.0, le=0.1)
    reclaim_tolerance_pct: float = Field(default=0.0, ge=0.0, le=0.05)

    ema_period: int = Field(default=9, ge=2, le=100)
    ema_min_warmup_bars: int = Field(default=27, ge=2, le=500)
    ema_slope_lookback: int = Field(default=1, ge=1, le=10)

    confluence_price_tolerance_pct: float = Field(default=0.005, gt=0.0, le=0.05)
    min_risk_reward: float = Field(default=1.5, gt=0.0, le=20.0)
    stop_buffer_pct: float = Field(default=0.001, ge=0.0, le=0.05)

    max_staleness_multiplier: float = Field(default=2.0, ge=1.0, le=24.0)
    max_daily_age_days: int = Field(default=1, ge=1, le=7)
    max_timeframe_skew_seconds: int = Field(default=14400, ge=0, le=86400)

    @model_validator(mode="after")
    def _validate_consistency(self) -> StrategyConfig:
        if self.ema_min_warmup_bars < self.ema_period + self.ema_slope_lookback:
            raise ValueError(
                "ema_min_warmup_bars must be >= ema_period + ema_slope_lookback"
            )
        return self


class TimeframeQualityStatus(BaseModel):
    """Data-quality diagnostics for a single timeframe."""

    model_config = ConfigDict(frozen=True)

    timeframe: str
    is_valid: bool
    candle_count: int
    latest_close_time: datetime | None = None
    issues: list[str] = Field(default_factory=list)


class DataQualityReport(BaseModel):
    """Aggregate market-data quality check before strategy evaluation."""

    model_config = ConfigDict(frozen=True)

    is_valid: bool
    evaluation_time: datetime
    timeframes: dict[str, TimeframeQualityStatus] = Field(default_factory=dict)
    rejection_reasons: list[str] = Field(default_factory=list)


class SwingPoint(BaseModel):
    """Confirmed structural swing high or swing low."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["high", "low"]
    price: float
    timestamp: datetime
    confirmed_at: datetime
    bar_index: int


class LiquiditySweep(BaseModel):
    """Confirmed penetration and reclaim of a previously confirmed swing."""

    model_config = ConfigDict(frozen=True)

    direction: Literal["bullish", "bearish"]
    timeframe: SupportedResolution
    swept_swing: SwingPoint
    sweep_candle_timestamp: datetime
    sweep_candle_close_time: datetime
    sweep_extreme_price: float
    reclaim_close_price: float
    penetration_pct: float


class DailyCandle(BaseModel):
    """Completed or forming UTC daily session candle (00:00Z to next 00:00Z)."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    timestamp: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    is_complete: bool
    is_future: bool = False


class DailyPivotLevels(BaseModel):
    """Previous completed UTC daily session Fibonacci pivot levels."""

    model_config = ConfigDict(frozen=True)

    session_date: date
    session_start: datetime
    session_end: datetime
    prev_high: float
    prev_low: float
    prev_close: float
    pp: float
    r1: float
    r2: float
    r3: float
    s1: float
    s2: float
    s3: float


class FibonacciRetracement(BaseModel):
    """Swing-anchored Fibonacci retracement levels."""

    model_config = ConfigDict(frozen=True)

    direction: Literal["bullish", "bearish"]
    anchor_low: SwingPoint
    anchor_high: SwingPoint
    levels: dict[str, float]


class TimeframeEmaState(BaseModel):
    """EMA 9 state on completed candles for a single timeframe."""

    model_config = ConfigDict(frozen=True)

    resolution: SupportedResolution
    period: int
    ema_value: float
    previous_ema_value: float
    latest_close: float
    latest_timestamp: datetime
    latest_close_time: datetime
    bias: Literal["bullish", "bearish", "neutral"]
    bar_count: int


class MultiTimeframeEmaAlignment(BaseModel):
    """EMA 9 alignment across 4H, 1H, 15M, and 5M."""

    model_config = ConfigDict(frozen=True)

    alignment: Literal["bullish", "bearish", "mixed", "insufficient"]
    timeframes: dict[SupportedResolution, TimeframeEmaState] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class ConfluenceEvidence(BaseModel):
    """Independent indicator evidence and confluence verdict (not a probability)."""

    model_config = ConfigDict(frozen=True)

    condition: Literal["bullish", "bearish", "conflicting", "insufficient"]
    liquidity_sweeps: list[LiquiditySweep] = Field(default_factory=list)
    daily_pivots: DailyPivotLevels | None = None
    swing_retracement: FibonacciRetracement | None = None
    ema_alignment: MultiTimeframeEmaAlignment
    matched_levels: list[str] = Field(default_factory=list)
    bullish_factors: list[str] = Field(default_factory=list)
    bearish_factors: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)


class EntryZone(BaseModel):
    """Price entry band anchored to observed sweep/reclaim structure."""

    model_config = ConfigDict(frozen=True)

    low: float
    high: float

    @property
    def midpoint(self) -> float:
        return (self.low + self.high) / 2.0


class TargetLevel(BaseModel):
    """Structural target derived from Fibonacci pivots or swing anchors."""

    model_config = ConfigDict(frozen=True)

    label: str
    price: float
    risk_reward: float


class TradeSetup(BaseModel):
    """Manual trading decision-support output (LONG, SHORT, or NO_TRADE)."""

    model_config = ConfigDict(frozen=True)

    instrument: str
    market_type: InstrumentKind
    is_underlying_only: bool
    direction: Literal["LONG", "SHORT", "NO_TRADE"]
    entry_zone: EntryZone | None = None
    stop_loss: float | None = None
    targets: list[TargetLevel] = Field(default_factory=list)
    risk_reward: float | None = None
    relevant_timeframe: SupportedResolution | None = None
    setup_timestamp: datetime
    evidence: ConfluenceEvidence | None = None
    data_quality: DataQualityReport
    rejection_reasons: list[str] = Field(default_factory=list)
