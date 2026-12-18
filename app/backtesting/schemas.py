"""Typed schemas for historical datasets, simulation config, journal, and analytics."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.exchange.schemas import InstrumentKind
from app.market_data.normalizer import NormalizedCandleSeries, SupportedResolution
from app.strategy.schemas import (
    ConfluenceEvidence,
    DailyCandle,
    EntryZone,
    StrategyConfig,
    TargetLevel,
)


class BacktestConfig(BaseModel):
    """Reproducible configuration for chronological strategy backtesting."""

    model_config = ConfigDict(frozen=True)

    strategy_config: StrategyConfig = Field(default_factory=StrategyConfig)
    trigger_timeframe: SupportedResolution = "15m"
    initial_capital: Annotated[float, Field(default=10000.0, gt=0.0, allow_inf_nan=False)] = 10000.0
    position_notional: Annotated[float, Field(default=1000.0, gt=0.0, allow_inf_nan=False)] = 1000.0
    fee_rate: Annotated[float, Field(default=0.0005, ge=0.0, le=0.05, allow_inf_nan=False)] = 0.0005
    slippage_bps: Annotated[float, Field(default=5.0, ge=0.0, le=500.0, allow_inf_nan=False)] = 5.0
    contract_value: Annotated[float, Field(default=1.0, gt=0.0, allow_inf_nan=False)] = 1.0
    tick_size: Annotated[float | None, Field(default=None, gt=0.0, allow_inf_nan=False)] = None
    quantity_step: Annotated[float | None, Field(default=None, gt=0.0, allow_inf_nan=False)] = None
    entry_price_mode: Literal["midpoint", "near_edge"] = "midpoint"
    entry_expiry_bars: int = Field(default=4, ge=1, le=200)
    max_holding_bars: int = Field(default=96, ge=1, le=5000)
    target_index: int = Field(default=0, ge=0, le=10)
    allow_overlapping_positions: bool = False
    allow_same_bar_entry_and_tp: bool = False
    expire_if_target_touched_before_fill: bool = True
    apply_slippage_to_targets: bool = False
    apply_funding: bool = True
    funding_interval_seconds: int = Field(default=28800, ge=60, le=86400)
    min_reliable_sample_size: int = Field(default=30, ge=1, le=1000)

    @field_validator("initial_capital", "position_notional", "fee_rate", "slippage_bps", "contract_value")
    @classmethod
    def _validate_finite_numeric(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("numeric backtest parameter must be finite")
        return value

    @field_validator("tick_size", "quantity_step")
    @classmethod
    def _validate_optional_finite_positive(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value <= 0.0):
            raise ValueError("optional numeric backtest parameter must be finite and > 0")
        return value


class FundingRatePoint(BaseModel):
    """Historical Delta Exchange perpetual funding snapshot (rate in percentage units, e.g. 0.01 = 0.01%)."""

    model_config = ConfigDict(frozen=True)

    timestamp: datetime
    rate_pct: float
    mark_price: float | None = None

    @field_validator("rate_pct")
    @classmethod
    def _validate_rate_pct(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("funding rate_pct must be finite")
        return value

    @field_validator("mark_price")
    @classmethod
    def _validate_mark_price(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value <= 0.0):
            raise ValueError("mark_price must be finite and positive")
        return value

    @model_validator(mode="after")
    def _validate_utc_ts(self) -> FundingRatePoint:
        if self.timestamp.tzinfo != timezone.utc:
            raise ValueError("FundingRatePoint timestamp must be timezone-aware UTC")
        return self


class HistoricalDataset(BaseModel):
    """Validated multi-timeframe + daily historical candle dataset."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    market_type: InstrumentKind = InstrumentKind.PERPETUAL
    start_time: datetime
    end_time: datetime
    series_by_resolution: dict[SupportedResolution, NormalizedCandleSeries]
    daily_candles: list[DailyCandle] = Field(default_factory=list)
    missing_daily_timestamps: list[datetime] = Field(default_factory=list)
    funding_rates: list[FundingRatePoint] = Field(default_factory=list)

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("symbol must be non-empty")
        return clean

    @model_validator(mode="after")
    def _validate_utc_window(self) -> HistoricalDataset:
        if self.start_time.tzinfo != timezone.utc or self.end_time.tzinfo != timezone.utc:
            raise ValueError("HistoricalDataset start_time and end_time must be timezone-aware UTC")
        if self.start_time >= self.end_time:
            raise ValueError("HistoricalDataset start_time must be strictly before end_time")
        return self


class HistoricalDataValidationReport(BaseModel):
    """Diagnostics for historical dataset alignment, completeness, and gaps."""

    model_config = ConfigDict(frozen=True)

    is_valid: bool
    symbol: str
    timeframe_counts: dict[str, int] = Field(default_factory=dict)
    missing_candles_by_timeframe: dict[str, list[datetime]] = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list)


JournalExecutionStatus = Literal[
    "REJECTED_BY_STRATEGY",
    "EXECUTED",
    "EXPIRED",
    "EXPIRED_TARGET_MISSED",
    "INVALIDATED_BEFORE_FILL",
    "SKIPPED_ACTIVE_TRADE",
    "REJECTED_INVALID_FILL",
]

TradeOutcome = Literal[
    "WIN",
    "LOSS",
    "BREAKEVEN",
    "NO_FILL",
    "NO_TRADE",
]


class TradeJournalEntry(BaseModel):
    """Complete chronological record of either an evaluated NO_TRADE or a signal lifecycle."""

    model_config = ConfigDict(frozen=True)

    journal_id: str
    instrument: str
    market_type: InstrumentKind
    timeframe: SupportedResolution
    signal_timestamp: datetime
    direction: Literal["LONG", "SHORT", "NO_TRADE"]
    execution_status: JournalExecutionStatus
    outcome: TradeOutcome

    entry_zone: EntryZone | None = None
    planned_entry_price: float | None = None
    stop_loss: float | None = None
    targets: list[TargetLevel] = Field(default_factory=list)
    selected_target_label: str | None = None
    selected_target_price: float | None = None
    planned_risk_reward: float | None = None

    entry_fill_timestamp: datetime | None = None
    entry_fill_price: float | None = None
    exit_timestamp: datetime | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    both_sl_tp_touched: bool = False
    bars_held: int = 0

    quantity: float = 0.0
    fees: float = 0.0
    slippage_cost: float = 0.0
    entry_fee: float = 0.0
    exit_fee: float = 0.0
    entry_slippage_cost: float = 0.0
    exit_slippage_cost: float = 0.0
    exit_base_price: float | None = None
    gross_pnl: float = 0.0
    funding_pnl: float = 0.0
    net_pnl: float = 0.0
    realized_r: float | None = None

    evidence: ConfluenceEvidence | None = None
    rejection_reasons: list[str] = Field(default_factory=list)


class BreakdownMetrics(BaseModel):
    """Subset performance summary grouped by instrument, direction, or timeframe."""

    model_config = ConfigDict(frozen=True)

    key: str
    total_signals: int
    executed_trades: int
    unfilled_signals: int
    winning_trades: int
    losing_trades: int
    breakeven_trades: int
    win_rate: float | None = None
    gross_pnl: float
    net_pnl: float
    total_funding_pnl: float = 0.0
    total_fees: float
    total_slippage: float
    profit_factor: float | None = None
    average_win: float | None = None
    average_loss: float | None = None
    expectancy: float | None = None
    average_realized_r: float | None = None


class EquityPoint(BaseModel):
    """Equity state after a closed simulated trade."""

    model_config = ConfigDict(frozen=True)

    timestamp: datetime
    equity: float
    drawdown: float
    drawdown_pct: float


class BacktestMetrics(BaseModel):
    """Aggregate performance statistics across evaluated bars and simulated trades."""

    model_config = ConfigDict(frozen=True)

    total_evaluations: int
    total_signals: int
    executed_trades: int
    unfilled_signals: int
    rejected_evaluations: int

    winning_trades: int
    losing_trades: int
    breakeven_trades: int
    win_rate: float | None = None

    gross_pnl: float
    net_pnl: float
    total_funding_pnl: float = 0.0
    total_fees: float
    total_slippage: float
    profit_factor: float | None = None
    average_win: float | None = None
    average_loss: float | None = None
    expectancy: float | None = None
    average_realized_r: float | None = None

    initial_capital: float
    final_equity: float
    max_drawdown: float
    max_drawdown_pct: float
    equity_curve: list[EquityPoint] = Field(default_factory=list)

    by_instrument: dict[str, BreakdownMetrics] = Field(default_factory=dict)
    by_direction: dict[str, BreakdownMetrics] = Field(default_factory=dict)
    by_timeframe: dict[str, BreakdownMetrics] = Field(default_factory=dict)

    sample_size_warning: str | None = None


class BacktestResult(BaseModel):
    """Complete reproducible output of a historical backtest run."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    market_type: InstrumentKind
    evaluation_start: datetime
    evaluation_end: datetime
    config: BacktestConfig
    config_hash: str
    data_validation: HistoricalDataValidationReport
    journal: list[TradeJournalEntry] = Field(default_factory=list)
    metrics: BacktestMetrics
    assumptions: list[str] = Field(default_factory=list)


class TrainTestSplitInfo(BaseModel):
    """Metadata describing strict chronological train/test separation."""

    model_config = ConfigDict(frozen=True)

    split_timestamp: datetime
    train_ratio: float
    train_evaluation_start: datetime
    train_evaluation_end: datetime
    test_evaluation_start: datetime
    test_evaluation_end: datetime


class OverfittingDiagnostics(BaseModel):
    """Diagnostics highlighting out-of-sample degradation and overfitting risks."""

    model_config = ConfigDict(frozen=True)

    in_sample_executed_trades: int
    out_of_sample_executed_trades: int
    win_rate_delta: float | None = None
    average_r_delta: float | None = None
    profit_factor_ratio: float | None = None
    risk_warnings: list[str] = Field(default_factory=list)


class TrainTestBacktestResult(BaseModel):
    """Reproducible in-sample vs out-of-sample backtest evaluation."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    config_hash: str
    split_info: TrainTestSplitInfo
    in_sample: BacktestResult
    out_of_sample: BacktestResult
    diagnostics: OverfittingDiagnostics
