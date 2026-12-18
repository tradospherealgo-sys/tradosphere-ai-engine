"""Pydantic schemas for Delta Exchange India public REST responses."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class InstrumentKind(StrEnum):
    """Normalized instrument classification."""

    PERPETUAL = "perpetual"
    DATED_FUTURE = "dated_future"
    CALL_OPTION = "call_option"
    PUT_OPTION = "put_option"
    SPOT = "spot"
    UNKNOWN = "unknown"


_CONTRACT_TYPE_MAP: dict[str, InstrumentKind] = {
    "perpetual_futures": InstrumentKind.PERPETUAL,
    "futures": InstrumentKind.DATED_FUTURE,
    "call_options": InstrumentKind.CALL_OPTION,
    "put_options": InstrumentKind.PUT_OPTION,
    "spot": InstrumentKind.SPOT,
}


class ProductAsset(BaseModel):
    """Asset metadata embedded in Delta product objects."""

    model_config = ConfigDict(extra="allow")

    id: int | None = None
    symbol: str
    name: str | None = None
    precision: int | None = None
    minimum_precision: int | None = None


def _parse_utc_iso_datetime(value: str) -> datetime | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


class DeltaProduct(BaseModel):
    """Delta Exchange product record preserving unknown exchange fields."""

    model_config = ConfigDict(extra="allow")

    id: int
    symbol: str
    contract_type: str
    state: str
    trading_status: str | None = None
    disruption_reason: str | None = None
    settlement_time: str | None = None
    strike_price: str | float | int | None = None
    tick_size: str | float | None = None
    contract_value: str | float | None = None
    product_specs: dict[str, Any] | None = None
    underlying_asset: ProductAsset | None = None
    quoting_asset: ProductAsset | None = None
    settling_asset: ProductAsset | None = None

    @property
    def instrument_kind(self) -> InstrumentKind:
        """Classify contract_type into a normalized InstrumentKind."""
        return _CONTRACT_TYPE_MAP.get(
            self.contract_type.strip().lower(), InstrumentKind.UNKNOWN
        )

    def check_tradable(self, *, as_of: datetime | None = None) -> bool:
        """Conservatively evaluate whether new positions can be opened.

        Requires live state, operational trading_status, no disruption_reason,
        non-reduce-only product_specs, and unexpired settlement_time when applicable.
        """
        if self.instrument_kind == InstrumentKind.UNKNOWN:
            return False
        if self.state.strip().lower() != "live":
            return False
        if self.trading_status is None or self.trading_status.strip().lower() != "operational":
            return False
        if self.disruption_reason is not None and self.disruption_reason.strip() != "":
            return False

        if self.product_specs is not None:
            reduce_only = self.product_specs.get("only_reduce_only_orders_allowed")
            if reduce_only is True or (
                reduce_only is not None and not isinstance(reduce_only, bool)
            ):
                return False

        requires_expiry = self.instrument_kind in {
            InstrumentKind.DATED_FUTURE,
            InstrumentKind.CALL_OPTION,
            InstrumentKind.PUT_OPTION,
        }
        if requires_expiry and self.settlement_time is None:
            return False

        if self.settlement_time is not None:
            settlement_dt = _parse_utc_iso_datetime(self.settlement_time)
            if settlement_dt is None:
                return False
            now_utc = (
                datetime.now(timezone.utc)
                if as_of is None
                else (
                    as_of.replace(tzinfo=timezone.utc)
                    if as_of.tzinfo is None
                    else as_of.astimezone(timezone.utc)
                )
            )
            if settlement_dt <= now_utc:
                return False

        return True

    @property
    def is_tradable(self) -> bool:
        """Conservative tradability check evaluated at the current UTC time."""
        return self.check_tradable()


class PaginationMeta(BaseModel):
    """Cursor pagination metadata returned by /v2/products."""

    model_config = ConfigDict(extra="allow")

    after: str | None = None
    before: str | None = None
    limit: int | None = None
    total_count: int | None = None


class ProductsPage(BaseModel):
    """Single page response from GET /v2/products."""

    model_config = ConfigDict(extra="allow")

    success: bool
    result: list[DeltaProduct]
    meta: PaginationMeta | None = None


def _reject_bool_or_non_numeric(value: Any, *, allow_float: bool) -> Any:
    if isinstance(value, bool):
        raise ValueError("boolean value is not valid numeric market data")
    if isinstance(value, str):
        raise ValueError("string value is not valid numeric market data")
    if allow_float:
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError("expected finite numeric value")
        return float(value)
    if not isinstance(value, int):
        raise ValueError("expected integer timestamp")
    return value


class RawCandle(BaseModel):
    """Raw OHLCV candle object returned by GET /v2/history/candles.

    Note: Prices and volume use IEEE-754 float for downstream compatibility;
    callers performing strict tick-size arithmetic should account for binary
    floating-point rounding.
    """

    model_config = ConfigDict(extra="allow")

    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float

    @field_validator("time", mode="before")
    @classmethod
    def _validate_time(cls, value: Any) -> int:
        return _reject_bool_or_non_numeric(value, allow_float=False)

    @field_validator("open", "high", "low", "close", "volume", mode="before")
    @classmethod
    def _validate_numeric_field(cls, value: Any) -> float:
        return _reject_bool_or_non_numeric(value, allow_float=True)

    @model_validator(mode="after")
    def _validate_ohlcv_invariants(self) -> RawCandle:
        if self.time <= 0:
            raise ValueError("time must be a positive Unix epoch timestamp")
        if self.time >= 100_000_000_000:
            raise ValueError("time must be in Unix epoch seconds, not milliseconds or microseconds")
        if self.time > 4_102_444_800:
            raise ValueError("time exceeds maximum supported Unix epoch seconds")
        if self.open <= 0 or self.high <= 0 or self.low <= 0 or self.close <= 0:
            raise ValueError("OHLC prices must be positive")
        if self.volume < 0:
            raise ValueError("volume cannot be negative")
        if self.high < self.low:
            raise ValueError("high cannot be less than low")
        if self.high < max(self.open, self.close) or self.low > min(
            self.open, self.close
        ):
            raise ValueError("OHLC bounds violated")
        return self


class RawFundingCandle(BaseModel):
    """Historical funding-rate candle returned by GET /v2/history/candles for FUNDING:{symbol}.

    Delta returns periodic funding rates in percentage (e.g. ``0.01`` = ``0.01%``),
    which may be negative, zero, or positive, and ``volume`` is typically ``None``.
    """

    model_config = ConfigDict(extra="allow")

    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None

    @field_validator("time", mode="before")
    @classmethod
    def _validate_time(cls, value: Any) -> int:
        return _reject_bool_or_non_numeric(value, allow_float=False)

    @field_validator("open", "high", "low", "close", mode="before")
    @classmethod
    def _validate_rate_field(cls, value: Any) -> float:
        return _reject_bool_or_non_numeric(value, allow_float=True)

    @field_validator("volume", mode="before")
    @classmethod
    def _validate_opt_volume(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _reject_bool_or_non_numeric(value, allow_float=True)

    @model_validator(mode="after")
    def _validate_funding_candle(self) -> RawFundingCandle:
        if self.time <= 0 or self.time >= 100_000_000_000 or self.time > 4_102_444_800:
            raise ValueError("time must be a valid Unix epoch timestamp in seconds")
        return self


class RateLimitQuota(BaseModel):
    """Response from GET /v2/rate_limits/quota."""

    model_config = ConfigDict(extra="allow")

    current_quota: int
    remaining_time_in_milliseconds: int


_WS_INTERVAL_SECONDS: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
}
_WS_MIN_MICROSECOND_EPOCH = 100_000_000_000_000
_WS_MAX_MICROSECOND_EPOCH = 4_102_444_800_000_000  # 2100-01-01T00:00:00Z


class WsChannelSpec(BaseModel):
    """Channel subscription entry for Delta public WebSocket."""

    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    symbols: list[str] = Field(default_factory=list)


class WsSubscriptionsAck(BaseModel):
    """Server acknowledgement for WebSocket subscribe/unsubscribe requests."""

    model_config = ConfigDict(extra="allow")

    type: Literal["subscriptions"]
    channels: list[WsChannelSpec]


class WsPongMessage(BaseModel):
    """Application-level JSON pong message."""

    model_config = ConfigDict(extra="allow")

    type: Literal["pong"]


class RawWsCandle(BaseModel):
    """Raw abbreviated candlestick frame from Delta public WebSocket.

    Timestamps `cst` (candle start time) and `ts` (update timestamp) are strictly
    Unix epoch microseconds (unlike REST /v2/history/candles which uses seconds).
    Under normal conditions `ts >= cst`; up to 5 seconds (5_000_000 us) of
    negative server clock skew is tolerated, and anything earlier is rejected.
    Prices (`o`, `h`, `l`, `c`) and volume (`v`) use IEEE-754 float.
    """

    model_config = ConfigDict(extra="allow")

    type: str
    sy: str
    res: Literal["5m", "15m", "1h", "4h"]
    cst: int
    ts: int
    o: float
    h: float
    l: float
    c: float
    v: float

    @field_validator("sy", mode="before")
    @classmethod
    def _strip_and_validate_symbol(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("sy must be a string")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("sy must be a non-empty string")
        return cleaned

    @field_validator("cst", "ts", mode="before")
    @classmethod
    def _validate_microsecond_timestamp(cls, value: Any) -> int:
        return _reject_bool_or_non_numeric(value, allow_float=False)

    @field_validator("o", "h", "l", "c", "v", mode="before")
    @classmethod
    def _validate_ohlcv_float(cls, value: Any) -> float:
        return _reject_bool_or_non_numeric(value, allow_float=True)

    @model_validator(mode="after")
    def _validate_ws_candle_invariants(self) -> RawWsCandle:
        expected_type = f"candlestick_{self.res}"
        if self.type != expected_type:
            raise ValueError(
                f"type {self.type!r} does not match resolution {expected_type!r}"
            )
        for name, ts_val in (("cst", self.cst), ("ts", self.ts)):
            if ts_val < _WS_MIN_MICROSECOND_EPOCH or ts_val > _WS_MAX_MICROSECOND_EPOCH:
                raise ValueError(
                    f"{name} ({ts_val}) must be a Unix epoch timestamp in microseconds"
                )
        if self.ts < self.cst - 5_000_000:
            raise ValueError(
                f"ts ({self.ts}) precedes cst ({self.cst}) by more than allowed 5s skew"
            )
        interval_us = _WS_INTERVAL_SECONDS[self.res] * 1_000_000
        if self.cst % interval_us != 0:
            raise ValueError(
                f"cst ({self.cst}) is not aligned to {self.res} microsecond boundary"
            )
        if self.o <= 0 or self.h <= 0 or self.l <= 0 or self.c <= 0:
            raise ValueError("OHLC prices must be positive")
        if self.v < 0:
            raise ValueError("volume cannot be negative")
        if self.h < self.l:
            raise ValueError("h cannot be less than l")
        if self.h < max(self.o, self.c) or self.l > min(self.o, self.c):
            raise ValueError("OHLC bounds violated")
        return self


def _coerce_optional_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid numeric field")
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        num = float(cleaned)
    else:
        raise ValueError(f"Expected numeric value, got {type(value).__name__}")
    if not math.isfinite(num):
        raise ValueError("Numeric field must be finite")
    return num


class OptionTickerQuotes(BaseModel):
    """Best bid/ask and quote-level IV fields returned by Delta /v2/tickers."""

    model_config = ConfigDict(extra="allow")

    best_bid: float | None = None
    best_ask: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    bid_iv: float | None = None
    ask_iv: float | None = None
    mark_iv: float | None = None
    impact_mid_price: float | None = None

    @field_validator(
        "best_bid",
        "best_ask",
        "bid_size",
        "ask_size",
        "bid_iv",
        "ask_iv",
        "mark_iv",
        "impact_mid_price",
        mode="before",
    )
    @classmethod
    def _parse_float(cls, v: object) -> float | None:
        return _coerce_optional_float(v)


class OptionTickerGreeks(BaseModel):
    """Exchange-supplied option Greeks block from Delta /v2/tickers."""

    model_config = ConfigDict(extra="allow")

    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    rho: float | None = None
    spot: float | None = None

    @field_validator("delta", "gamma", "theta", "vega", "rho", "spot", mode="before")
    @classmethod
    def _parse_float(cls, v: object) -> float | None:
        return _coerce_optional_float(v)


class DeltaTicker(BaseModel):
    """Live ticker snapshot from GET /v2/tickers or /v2/tickers/{symbol}."""

    model_config = ConfigDict(extra="allow")

    symbol: str
    product_id: int | None = None
    contract_type: str | None = None
    underlying_asset_symbol: str | None = None
    strike_price: float | None = None
    spot_price: float | None = None
    mark_price: float | None = None
    mark_vol: float | None = None
    funding_rate: float | None = None
    predicted_funding_rate: float | None = None
    next_funding_realization: int | None = None
    rate_exchange_interval: int | None = None
    close: float | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None
    size: float | None = None
    turnover_usd: float | None = None
    oi: float | None = None
    oi_contracts: float | None = None
    oi_value_usd: float | None = None
    contract_value: float | None = None
    tick_size: float | None = None
    product_trading_status: str | None = None
    oi_reduce_only_mode: bool | None = None
    time: str | None = None
    timestamp: int | None = None
    quotes: OptionTickerQuotes | None = None
    greeks: OptionTickerGreeks | None = None

    @field_validator(
        "strike_price",
        "spot_price",
        "mark_price",
        "mark_vol",
        "funding_rate",
        "predicted_funding_rate",
        "close",
        "open",
        "high",
        "low",
        "volume",
        "size",
        "turnover_usd",
        "oi",
        "oi_contracts",
        "oi_value_usd",
        "contract_value",
        "tick_size",
        mode="before",
    )
    @classmethod
    def _parse_float(cls, v: object) -> float | None:
        return _coerce_optional_float(v)
