"""Typed schemas for Delta India option chain discovery and contract analysis."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class OptionGreeksSnapshot(BaseModel):
    """Black-Scholes option valuation and Greeks computed strictly from verified inputs."""

    model_config = ConfigDict(frozen=True)

    theoretical_price: float | None = None
    delta: float | None = None
    gamma: float | None = None
    theta_per_day: float | None = None
    vega_per_1pct: float | None = None
    rho_per_1pct: float | None = None
    spot_used: float | None = None
    iv_used: float | None = None
    risk_free_rate: float | None = None
    time_to_expiry_years: float | None = None
    calculation_status: Literal["computed", "insufficient_inputs"]
    missing_inputs: list[str] = Field(default_factory=list)
    model_name: str = "black_scholes_european"


class OptionContractAnalysis(BaseModel):
    """Comprehensive single-contract options diagnostics and conservative eligibility verdict."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    product_id: int | None = None
    underlying_symbol: str
    option_type: Literal["call", "put"]
    strike_price: float
    settlement_time: datetime | None = None
    time_to_expiry_hours: float | None = None
    contract_value: float | None = None
    tick_size: float | None = None
    spot_price: float | None = None
    mark_price: float | None = None
    best_bid: float | None = None
    best_ask: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    mid_price: float | None = None
    spread_abs: float | None = None
    spread_pct: float | None = None
    mark_iv: float | None = None
    mark_iv_status: Literal["exchange_provided", "invalid", "missing"] = "missing"
    model_derived_iv: float | None = None
    model_iv_status: Literal["solved_from_mid", "unavailable"] = "unavailable"
    iv_source_used_for_greeks: Literal["exchange_mark_iv", "unavailable"] = "unavailable"
    bid_iv: float | None = None
    ask_iv: float | None = None
    volume: float | None = None
    open_interest: float | None = None
    oi_contracts: float | None = None
    oi_value_usd: float | None = None
    quote_timestamp: datetime | None = None
    quote_age_seconds: float | None = None
    exchange_greeks: dict[str, float | None] | None = None
    model_greeks: OptionGreeksSnapshot
    is_tradable: bool
    oi_reduce_only_mode: bool = False
    eligibility_status: Literal["eligible", "rejected"]
    rejection_reasons: list[str] = Field(default_factory=list)
    selection_notes: list[str] = Field(default_factory=list)
    risk_notes: list[str] = Field(default_factory=list)


class UnderlyingOptionsSummary(BaseModel):
    """Available option underlying and its discovered settlement expiries."""

    model_config = ConfigDict(frozen=True)

    underlying_symbol: str
    contract_count: int
    expiries: list[datetime] = Field(default_factory=list)
    spot_price: float | None = None


class OptionsChainResponse(BaseModel):
    """Dynamic Delta India option chain with separate underlying technical context."""

    model_config = ConfigDict(frozen=True)

    underlying_symbol: str
    generated_at: datetime
    selected_expiry: datetime | None = None
    available_expiries: list[datetime] = Field(default_factory=list)
    spot_price: float | None = None
    underlying_strategy_context: dict[str, Any] | None = None
    isolation_notice: str = (
        "Underlying technical setup analysis is strictly separate from option-contract viability. "
        "An underlying signal does not automatically validate any option contract."
    )
    contracts: list[OptionContractAnalysis] = Field(default_factory=list)
    eligible_count: int = 0
    rejected_count: int = 0
    data_source_status: Literal["available", "unavailable", "error"] = "available"
    error_message: str | None = None
