"""Typed schemas for virtual paper-trading accounts, orders, positions, fills, and performance."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.exchange.schemas import InstrumentKind
from app.risk.schemas import RiskConfig, RiskDecision


class PaperTradingConfig(BaseModel):
    """Configurable virtual paper-trading simulation parameters."""

    model_config = ConfigDict(frozen=True)

    starting_balance: Decimal = Field(default=Decimal("10000"), gt=Decimal("0"))
    fee_rate: Decimal = Field(default=Decimal("0.0005"), ge=Decimal("0"), le=Decimal("0.05"))
    slippage_bps: Decimal = Field(default=Decimal("5"), ge=Decimal("0"), le=Decimal("500"))
    partial_exit_ratio: Decimal = Field(default=Decimal("0.5"), gt=Decimal("0"), le=Decimal("1"))
    move_stop_to_breakeven_after_tp1: bool = True
    auto_execute_signals: bool = False
    is_trading_paused: bool = False


class PaperAccountSummary(BaseModel):
    """Virtual account balance, equity, daily loss, and lockout state."""

    id: str
    account_key: str
    paper_only: Literal[True] = True
    starting_balance: Decimal
    cash_balance: Decimal
    equity: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    total_funding_pnl: Decimal = Decimal("0")
    total_fees_paid: Decimal
    total_slippage_paid: Decimal
    daily_realized_pnl: Decimal
    daily_utc_date: str
    open_positions_count: int
    last_trade_at: datetime | None = None
    last_loss_at: datetime | None = None
    lockout_until: datetime | None = None
    is_trading_paused: bool
    updated_at: datetime


class PaperTargetItem(BaseModel):
    """Target slice on a paper position."""

    label: str
    price: Decimal
    risk_reward: Decimal | None = None
    hit: bool = False


class PaperPositionItem(BaseModel):
    """Virtual open or closed paper-trading position."""

    id: str
    idempotency_key: str
    symbol: str
    underlying_symbol: str
    instrument_kind: str
    side: Literal["LONG", "SHORT"]
    status: Literal["OPEN", "CLOSED"]
    initial_quantity: Decimal
    remaining_quantity: Decimal
    contract_value: Decimal
    tick_size: Decimal
    entry_price: Decimal
    mark_price: Decimal
    stop_loss: Decimal
    targets: list[PaperTargetItem] = Field(default_factory=list)
    next_target_index: int = 0
    initial_risk_amount: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    funding_pnl: Decimal = Decimal("0")
    net_pnl: Decimal
    realized_r: Decimal | None = None
    fees_paid: Decimal
    slippage_paid: Decimal
    funding_interval_seconds: int = 28800
    last_funding_at: datetime | None = None
    exit_reason: str | None = None
    opened_at: datetime
    closed_at: datetime | None = None


class PaperOrderItem(BaseModel):
    """Audit record of a virtual paper order."""

    id: str
    idempotency_key: str
    position_id: str | None = None
    evaluation_id: str | None = None
    symbol: str
    side: Literal["LONG", "SHORT", "BUY", "SELL"]
    order_type: str
    role: str
    requested_quantity: Decimal
    filled_quantity: Decimal
    limit_price: Decimal | None = None
    avg_fill_price: Decimal | None = None
    stop_loss: Decimal | None = None
    status: str
    rejection_reason: str | None = None
    created_at: datetime


class PaperFillItem(BaseModel):
    """Individual simulated fill belonging to a paper order and position."""

    id: str
    order_id: str
    position_id: str
    fill_role: str
    side: str
    base_price: Decimal
    fill_price: Decimal
    quantity: Decimal
    fee_amount: Decimal
    slippage_amount: Decimal
    realized_pnl: Decimal
    reason: str | None = None
    fill_timestamp: datetime


class ManualPaperOrderRequest(BaseModel):
    """Paper-only manual simulation order request (never routed to exchange)."""

    symbol: str = Field(min_length=1, max_length=64)
    direction: Literal["LONG", "SHORT"]
    entry_price: Annotated[Decimal, Field(gt=Decimal("0"), allow_inf_nan=False)]
    stop_loss: Annotated[Decimal, Field(gt=Decimal("0"), allow_inf_nan=False)]
    targets: list[Annotated[Decimal, Field(gt=Decimal("0"), allow_inf_nan=False)]] = Field(
        min_length=1, max_length=5
    )
    requested_quantity: Annotated[Decimal | None, Field(default=None, gt=Decimal("0"), allow_inf_nan=False)]
    idempotency_key: str | None = Field(default=None, max_length=128)
    instrument_kind: InstrumentKind | None = None

    @field_validator("symbol")
    @classmethod
    def _validate_non_blank_symbol(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("symbol must be non-empty")
        return clean

    @field_validator("entry_price", "stop_loss", "requested_quantity")
    @classmethod
    def _validate_finite_decimal(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("numeric field must be finite")
        return value

    @field_validator("targets")
    @classmethod
    def _validate_targets(cls, values: list[Decimal]) -> list[Decimal]:
        for v in values:
            if not math.isfinite(v) or v <= Decimal("0"):
                raise ValueError("all target prices must be positive finite numbers")
        return values


class PaperExecutionOutcome(BaseModel):
    """Result of evaluating risk and executing (or rejecting) a paper order."""

    executed: bool
    idempotent_replay: bool = False
    risk_decision: RiskDecision
    order: PaperOrderItem | None = None
    position: PaperPositionItem | None = None
    fills: list[PaperFillItem] = Field(default_factory=list)
    message: str


class RiskEventItem(BaseModel):
    """Persisted risk-control evaluation or lockout event."""

    id: str
    event_type: str
    severity: str
    symbol: str
    evaluation_id: str | None = None
    approved: bool
    reason: str
    details: dict[str, Any] | None = None
    created_at: datetime


class PerformanceBreakdownItem(BaseModel):
    """Grouped performance metrics by strategy, instrument, or execution mode."""

    key: str
    trades: int
    wins: int
    losses: int
    breakevens: int
    win_rate: Decimal | None = None
    gross_pnl: Decimal
    net_pnl: Decimal
    total_funding_pnl: Decimal = Decimal("0")
    total_fees: Decimal
    total_slippage: Decimal
    profit_factor: Decimal | None = None
    average_r: Decimal | None = None


class DailyPerformancePoint(BaseModel):
    """Daily and cumulative realized P&L point."""

    utc_date: str
    trades: int
    net_pnl: Decimal
    cumulative_net_pnl: Decimal


class PerformanceSummaryResponse(BaseModel):
    """Aggregate paper & backtest performance telemetry derived from stored journal entries."""

    execution_mode_filter: str
    total_journal_entries: int
    accepted_signals: int
    rejected_signals: int
    executed_trades: int
    winning_trades: int
    losing_trades: int
    breakeven_trades: int
    win_rate: Decimal | None = None
    gross_pnl: Decimal
    net_pnl: Decimal
    total_funding_pnl: Decimal = Decimal("0")
    total_fees: Decimal
    total_slippage: Decimal
    profit_factor: Decimal | None = None
    average_realized_r: Decimal | None = None
    expectancy: Decimal | None = None
    by_instrument: list[PerformanceBreakdownItem] = Field(default_factory=list)
    by_strategy: list[PerformanceBreakdownItem] = Field(default_factory=list)
    daily_series: list[DailyPerformancePoint] = Field(default_factory=list)
    disclaimer: str = (
        "Paper trading and historical backtest results do not represent real-money execution "
        "and do not guarantee future performance."
    )
