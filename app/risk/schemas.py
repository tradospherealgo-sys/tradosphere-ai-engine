"""Deterministic risk management configuration, request, and decision schemas."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.exchange.schemas import InstrumentKind


class RiskConfig(BaseModel):
    """Configurable deterministic risk limits (strict Decimal financial controls)."""

    model_config = ConfigDict(frozen=True)

    risk_per_trade_pct: Decimal = Field(default=Decimal("0.01"), gt=Decimal("0"), le=Decimal("0.10"))
    max_daily_loss_pct: Decimal = Field(default=Decimal("0.03"), gt=Decimal("0"), le=Decimal("0.50"))
    max_daily_loss_abs: Decimal | None = Field(default=None, gt=Decimal("0"))
    max_open_positions: int = Field(default=3, ge=1, le=50)
    max_total_exposure_pct: Decimal = Field(default=Decimal("1.0"), gt=Decimal("0"), le=Decimal("5.0"))
    max_exposure_per_instrument_pct: Decimal = Field(default=Decimal("0.40"), gt=Decimal("0"), le=Decimal("3.0"))
    max_exposure_per_underlying_pct: Decimal = Field(default=Decimal("0.50"), gt=Decimal("0"), le=Decimal("3.0"))
    min_stop_distance_pct: Decimal = Field(default=Decimal("0.001"), gt=Decimal("0"), le=Decimal("0.25"))
    max_stop_distance_pct: Decimal = Field(default=Decimal("0.15"), gt=Decimal("0"), le=Decimal("0.80"))
    min_risk_reward: Decimal = Field(default=Decimal("1.5"), ge=Decimal("1.0"), le=Decimal("20.0"))
    cooldown_minutes_after_loss: int = Field(default=15, ge=0, le=1440)
    cooldown_minutes_between_trades: int = Field(default=5, ge=0, le=1440)
    daily_loss_lockout_enabled: bool = True

    # Options-specific risk controls
    options_max_premium_risk_pct: Decimal = Field(default=Decimal("0.015"), gt=Decimal("0"), le=Decimal("0.25"))
    options_min_expiry_hours: Decimal = Field(default=Decimal("4.0"), ge=Decimal("0"), le=Decimal("720"))
    options_max_spread_pct: Decimal = Field(default=Decimal("0.08"), gt=Decimal("0"), le=Decimal("0.50"))
    options_min_oi_contracts: Decimal = Field(default=Decimal("10"), ge=Decimal("0"))
    options_max_quote_age_seconds: int = Field(default=120, ge=5, le=3600)

    @model_validator(mode="after")
    def _validate_bounds(self) -> RiskConfig:
        if self.min_stop_distance_pct >= self.max_stop_distance_pct:
            raise ValueError("min_stop_distance_pct must be < max_stop_distance_pct")
        if self.max_exposure_per_instrument_pct > self.max_total_exposure_pct:
            raise ValueError(
                "max_exposure_per_instrument_pct cannot exceed max_total_exposure_pct"
            )
        if self.max_exposure_per_underlying_pct > self.max_total_exposure_pct:
            raise ValueError(
                "max_exposure_per_underlying_pct cannot exceed max_total_exposure_pct"
            )
        return self


class ContractSpec(BaseModel):
    """Exchange contract specification required for quantity and tick validation."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    underlying_symbol: str
    instrument_kind: InstrumentKind
    tick_size: Decimal | None = None
    contract_value: Decimal | None = None
    min_quantity: Decimal = Field(default=Decimal("0.001"), gt=Decimal("0"))
    quantity_step: Decimal = Field(default=Decimal("0.001"), gt=Decimal("0"))
    is_tradable: bool = True
    reduce_only: bool = False
    settlement_time: datetime | None = None


class OpenPositionExposure(BaseModel):
    """Snapshot of an existing open position for portfolio exposure checks."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    underlying_symbol: str
    instrument_kind: InstrumentKind
    notional_exposure: Decimal = Field(ge=Decimal("0"))


class RiskAccountSnapshot(BaseModel):
    """Current paper account state used for fail-closed risk validation."""

    model_config = ConfigDict(frozen=True)

    equity: Decimal
    available_cash: Decimal
    daily_realized_pnl: Decimal = Decimal("0")
    open_positions: list[OpenPositionExposure] = Field(default_factory=list)
    last_trade_at: datetime | None = None
    last_loss_at: datetime | None = None
    lockout_until: datetime | None = None
    utc_date: str | None = None


class OptionQuoteSnapshot(BaseModel):
    """Fresh option quote metrics required before sizing an option paper trade."""

    model_config = ConfigDict(frozen=True)

    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    mark_price: Decimal | None = None
    oi_contracts: Decimal | None = None
    quote_timestamp: datetime | None = None
    is_tradable: bool = True
    reduce_only: bool = False


class RiskCheckItem(BaseModel):
    """Audit outcome of a single deterministic risk check."""

    model_config = ConfigDict(frozen=True)

    check_name: str
    passed: bool
    detail: str


class RiskTradeProposal(BaseModel):
    """Proposed trade parameters submitted to the deterministic risk engine."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    underlying_symbol: str
    direction: Literal["LONG", "SHORT"]
    entry_price: Decimal | None = None
    stop_loss: Decimal | None = None
    target_price: Decimal | None = None
    evaluation_time: datetime
    contract_spec: ContractSpec | None = None
    option_quote: OptionQuoteSnapshot | None = None
    requested_quantity: Decimal | None = None


class RiskDecision(BaseModel):
    """Complete auditable risk gate result."""

    model_config = ConfigDict(frozen=True)

    approved: bool
    symbol: str
    direction: Literal["LONG", "SHORT"]
    computed_quantity: Decimal = Decimal("0")
    effective_entry_price: Decimal | None = None
    effective_stop_loss: Decimal | None = None
    stop_distance_pct: Decimal | None = None
    planned_risk_reward: Decimal | None = None
    risk_amount: Decimal = Decimal("0")
    notional_exposure: Decimal = Decimal("0")
    checks: list[RiskCheckItem] = Field(default_factory=list)
    rejection_reasons: list[str] = Field(default_factory=list)
    trigger_lockout: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
