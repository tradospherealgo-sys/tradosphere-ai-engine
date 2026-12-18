"""Normalization and integrity checks for Delta REST OHLCV candles."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from app.exchange.schemas import RawCandle, RawWsCandle

SupportedResolution = Literal["5m", "15m", "1h", "4h"]

RESOLUTION_SECONDS: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
}

# Reject millisecond (>= 1e11), microsecond (>= 1e14), and far-future (> 2100-01-01)
# timestamps explicitly so non-second units never overflow or produce bogus dates.
_MILLISECOND_EPOCH_THRESHOLD = 100_000_000_000
_MICROSECOND_EPOCH_THRESHOLD = 100_000_000_000_000
_MAX_EPOCH_SECONDS = 4_102_444_800  # 2100-01-01T00:00:00Z


class CandleNormalizationError(ValueError):
    """Base error raised when candle data fails validation."""


class MalformedCandleError(CandleNormalizationError):
    """Raised when a candle has missing, non-numeric, unaligned, or inconsistent OHLCV fields."""


class FutureCandleError(MalformedCandleError):
    """Raised when a candle's open timestamp is in the future relative to as_of."""


class DuplicateCandleError(CandleNormalizationError):
    """Raised when multiple candles share the same bucket timestamp."""


class MissingCandlesError(CandleNormalizationError):
    """Raised when raise_on_missing=True and timestamp gaps are detected."""


class NormalizedCandle(BaseModel):
    """UTC-normalized OHLCV candle with explicit completion and future flags.

    Note: Prices and volume are stored as IEEE-754 float for downstream
    compatibility rather than Decimal; binary float rounding applies.
    REST /v2/history/candles uses Unix epoch seconds; WebSocket candlestick_*
    streams use Unix epoch microseconds (`cst`, `ts`).
    """

    model_config = ConfigDict(frozen=True)

    symbol: str
    resolution: SupportedResolution
    timestamp: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    is_complete: bool
    is_future: bool = False


class NormalizedWsCandle(BaseModel):
    """Provisional UTC-normalized candle update derived from a WebSocket frame.

    WebSocket candles are always provisional (`is_complete=False`) and must be
    independently confirmed (e.g. via REST `/v2/history/candles`) before being
    treated as finalized bars.
    """

    model_config = ConfigDict(frozen=True)

    symbol: str
    resolution: SupportedResolution
    timestamp: datetime
    close_time: datetime
    update_timestamp: datetime
    candle_start_us: int
    update_timestamp_us: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    is_complete: Literal[False] = False


class NormalizedCandleSeries(BaseModel):
    """Oldest-first normalized candle series with gap diagnostics.

    Limitation: If the exchange omits zero-volume intervals completely instead of
    returning flat volume=0 candles, omitted intervals appear in missing_timestamps
    because they cannot be distinguished from data gaps using REST OHLCV alone.
    """

    symbol: str
    resolution: SupportedResolution
    candles: list[NormalizedCandle]
    missing_timestamps: list[datetime]

    @property
    def completed_candles(self) -> list[NormalizedCandle]:
        """Return only finalized candles whose interval has elapsed."""
        return [c for c in self.candles if c.is_complete]

    @property
    def incomplete_candles(self) -> list[NormalizedCandle]:
        """Return all active non-future candles whose interval has not closed."""
        return [c for c in self.candles if not c.is_complete and not c.is_future]

    @property
    def future_candles(self) -> list[NormalizedCandle]:
        """Return all candles whose open timestamp is strictly after as_of."""
        return [c for c in self.candles if c.is_future]

    @property
    def incomplete_candle(self) -> NormalizedCandle | None:
        """Return the latest active incomplete non-future candle if present."""
        active = self.incomplete_candles
        return active[-1] if active else None


def _validate_epoch_seconds(value: int, *, label: str) -> int:
    if value <= 0:
        raise MalformedCandleError(f"{label}: timestamp must be positive")
    if value >= _MICROSECOND_EPOCH_THRESHOLD:
        raise MalformedCandleError(
            f"{label}: timestamp {value} appears to be in microseconds or nanoseconds; expected Unix seconds"
        )
    if value >= _MILLISECOND_EPOCH_THRESHOLD:
        raise MalformedCandleError(
            f"{label}: timestamp {value} appears to be in milliseconds; expected Unix seconds"
        )
    if value > _MAX_EPOCH_SECONDS:
        raise MalformedCandleError(
            f"{label}: timestamp {value} exceeds maximum supported Unix seconds ({_MAX_EPOCH_SECONDS})"
        )
    return value


def _coerce_as_of_utc(as_of: datetime | int | None) -> datetime:
    if as_of is None:
        return datetime.now(timezone.utc)
    if isinstance(as_of, bool) or isinstance(as_of, float):
        raise ValueError("as_of must be an integer Unix epoch (seconds) or datetime")
    if isinstance(as_of, int):
        ts = _validate_epoch_seconds(as_of, label="as_of")
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if as_of.tzinfo is None:
        return as_of.replace(tzinfo=timezone.utc)
    return as_of.astimezone(timezone.utc)


def _coerce_boundary_seconds(value: datetime | int, *, name: str) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{name} must be an integer Unix epoch (seconds) or datetime")
    if isinstance(value, int):
        return _validate_epoch_seconds(value, label=name)
    dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    ts = int(dt.astimezone(timezone.utc).timestamp())
    return _validate_epoch_seconds(ts, label=name)


def _require_strict_int(value: Any, field: str, index: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MalformedCandleError(
            f"Candle {index}: '{field}' must be an integer Unix timestamp in seconds"
        )
    return _validate_epoch_seconds(value, label=f"Candle {index} '{field}'")


def _require_strict_float(value: Any, field: str, index: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MalformedCandleError(f"Candle {index}: '{field}' must be numeric")
    num = float(value)
    if not math.isfinite(num):
        raise MalformedCandleError(f"Candle {index}: '{field}' must be finite")
    return num


def _extract_raw_fields(
    item: RawCandle | Mapping[str, Any],
    index: int,
    interval_seconds: int,
) -> tuple[int, float, float, float, float, float]:
    if isinstance(item, RawCandle):
        raw: Mapping[str, Any] = {
            "time": item.time,
            "open": item.open,
            "high": item.high,
            "low": item.low,
            "close": item.close,
            "volume": item.volume,
        }
    elif isinstance(item, Mapping):
        raw = item
    else:
        raise MalformedCandleError(f"Candle {index}: expected mapping or RawCandle")

    required = ("time", "open", "high", "low", "close", "volume")
    for key in required:
        if key not in raw:
            raise MalformedCandleError(f"Candle {index}: missing required field '{key}'")

    ts = _require_strict_int(raw["time"], "time", index)
    if ts % interval_seconds != 0:
        raise MalformedCandleError(
            f"Candle {index}: timestamp {ts} is not aligned to {interval_seconds}s boundary"
        )

    open_p = _require_strict_float(raw["open"], "open", index)
    high_p = _require_strict_float(raw["high"], "high", index)
    low_p = _require_strict_float(raw["low"], "low", index)
    close_p = _require_strict_float(raw["close"], "close", index)
    volume = _require_strict_float(raw["volume"], "volume", index)

    if open_p <= 0 or high_p <= 0 or low_p <= 0 or close_p <= 0:
        raise MalformedCandleError(f"Candle {index}: OHLC prices must be positive")
    if volume < 0:
        raise MalformedCandleError(f"Candle {index}: volume cannot be negative")
    if high_p < low_p:
        raise MalformedCandleError(f"Candle {index}: high ({high_p}) < low ({low_p})")
    if high_p < max(open_p, close_p) or low_p > min(open_p, close_p):
        raise MalformedCandleError(
            f"Candle {index}: OHLC bounds violated (open={open_p}, high={high_p}, low={low_p}, close={close_p})"
        )

    return ts, open_p, high_p, low_p, close_p, volume


def _compute_missing_timestamps(
    seen_epochs: set[int],
    sorted_candles: list[NormalizedCandle],
    interval_seconds: int,
    *,
    expected_start_s: int | None,
    expected_end_s: int | None,
) -> list[datetime]:
    first_ts: int | None = None
    last_ts: int | None = None

    if expected_start_s is not None:
        first_ts = (
            (expected_start_s + interval_seconds - 1) // interval_seconds
        ) * interval_seconds
    elif sorted_candles:
        first_ts = int(sorted_candles[0].timestamp.timestamp())

    if expected_end_s is not None:
        last_ts = (expected_end_s // interval_seconds) * interval_seconds
    elif sorted_candles:
        last_ts = int(sorted_candles[-1].timestamp.timestamp())

    if sorted_candles:
        min_candle_ts = int(sorted_candles[0].timestamp.timestamp())
        max_candle_ts = int(sorted_candles[-1].timestamp.timestamp())
        if first_ts is None or min_candle_ts < first_ts:
            first_ts = min_candle_ts
        if last_ts is None or max_candle_ts > last_ts:
            last_ts = max_candle_ts

    if first_ts is None or last_ts is None or first_ts > last_ts:
        return []

    missing: list[datetime] = []
    for ts in range(first_ts, last_ts + 1, interval_seconds):
        if ts not in seen_epochs:
            missing.append(datetime.fromtimestamp(ts, tz=timezone.utc))
    return missing


def normalize_rest_candles(
    raw_candles: Sequence[RawCandle | Mapping[str, Any]],
    *,
    symbol: str,
    resolution: SupportedResolution,
    as_of: datetime | int | None = None,
    expected_start: datetime | int | None = None,
    expected_end: datetime | int | None = None,
    allow_future_candles: bool = False,
    raise_on_missing: bool = False,
) -> NormalizedCandleSeries:
    """Validate REST candles (Unix seconds), convert to UTC, and sort oldest-first.

    Boundary semantics: `expected_start` and `expected_end` are both **inclusive
    bounds on candle open timestamps** (`expected_start` is aligned up via ceil
    and `expected_end` is aligned down via floor to `resolution` boundaries),
    matching Delta Exchange `/v2/history/candles` `start`/`end` query behavior.

    Valid flat candles with volume == 0 are preserved and never treated as missing.
    Note: If the exchange omits empty zero-trade intervals from /v2/history/candles,
    those intervals will be reported in missing_timestamps.
    """
    clean_symbol = symbol.strip()
    if not clean_symbol:
        raise ValueError("symbol must be non-empty")
    if resolution not in RESOLUTION_SECONDS:
        raise ValueError(
            f"Unsupported resolution {resolution!r}; expected one of {tuple(RESOLUTION_SECONDS)}"
        )

    interval_seconds = RESOLUTION_SECONDS[resolution]
    as_of_utc = _coerce_as_of_utc(as_of)

    start_s = (
        _coerce_boundary_seconds(expected_start, name="expected_start")
        if expected_start is not None
        else None
    )
    end_s = (
        _coerce_boundary_seconds(expected_end, name="expected_end")
        if expected_end is not None
        else None
    )
    if start_s is not None and end_s is not None and start_s > end_s:
        raise ValueError("expected_start must be <= expected_end")

    seen_epochs: set[int] = set()
    normalized: list[NormalizedCandle] = []

    for idx, item in enumerate(raw_candles):
        ts, open_p, high_p, low_p, close_p, volume = _extract_raw_fields(
            item, idx, interval_seconds
        )
        if ts in seen_epochs:
            dup_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            raise DuplicateCandleError(
                f"Duplicate candle timestamp detected: {dup_dt.isoformat()}"
            )
        seen_epochs.add(ts)

        open_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        close_dt = open_dt + timedelta(seconds=interval_seconds)
        is_future = open_dt > as_of_utc
        if is_future and not allow_future_candles:
            raise FutureCandleError(
                f"Candle {idx}: open timestamp {open_dt.isoformat()} is in the future relative to {as_of_utc.isoformat()}"
            )

        normalized.append(
            NormalizedCandle(
                symbol=clean_symbol,
                resolution=resolution,
                timestamp=open_dt,
                close_time=close_dt,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=volume,
                is_complete=(not is_future) and (close_dt <= as_of_utc),
                is_future=is_future,
            )
        )

    normalized.sort(key=lambda candle: candle.timestamp)

    missing_timestamps = _compute_missing_timestamps(
        seen_epochs,
        normalized,
        interval_seconds,
        expected_start_s=start_s,
        expected_end_s=end_s,
    )
    # An interval that has not closed yet (the forming bucket, or a future one) cannot
    # be missing: REST commonly omits it right after a bar boundary.
    as_of_epoch = as_of_utc.timestamp()
    missing_timestamps = [
        ts
        for ts in missing_timestamps
        if ts.timestamp() + interval_seconds <= as_of_epoch
    ]

    if raise_on_missing and missing_timestamps:
        formatted = ", ".join(ts.isoformat() for ts in missing_timestamps)
        raise MissingCandlesError(f"Missing candle timestamps detected: {formatted}")

    return NormalizedCandleSeries(
        symbol=clean_symbol,
        resolution=resolution,
        candles=normalized,
        missing_timestamps=missing_timestamps,
    )


def microseconds_to_utc(epoch_us: int) -> datetime:
    """Convert Unix epoch microseconds into a UTC-aware datetime without float loss."""
    if isinstance(epoch_us, bool) or not isinstance(epoch_us, int):
        raise MalformedCandleError("WebSocket timestamp must be an integer in microseconds")
    if epoch_us < _MICROSECOND_EPOCH_THRESHOLD or epoch_us > _MAX_EPOCH_SECONDS * 1_000_000:
        raise MalformedCandleError(
            f"WebSocket timestamp {epoch_us} is not a valid microsecond Unix epoch"
        )
    seconds, rem_us = divmod(epoch_us, 1_000_000)
    return datetime.fromtimestamp(seconds, tz=timezone.utc) + timedelta(
        microseconds=rem_us
    )


def normalize_ws_candle(
    raw_frame: RawWsCandle | Mapping[str, Any],
) -> NormalizedWsCandle:
    """Validate and normalize a WebSocket candlestick_* frame as a provisional candle.

    WebSocket frames carry microsecond `cst` and `ts` timestamps and abbreviated
    `sy`, `res`, `o`, `h`, `l`, `c`, `v` fields. Returned candles always have
    `is_complete=False` until confirmed independently.
    """
    if isinstance(raw_frame, RawWsCandle):
        parsed = raw_frame
    elif isinstance(raw_frame, Mapping):
        try:
            parsed = RawWsCandle.model_validate(raw_frame)
        except ValidationError as exc:
            raise MalformedCandleError(f"Malformed WebSocket candle payload: {exc}") from exc
    else:
        raise MalformedCandleError("Expected RawWsCandle or mapping payload")

    open_dt = microseconds_to_utc(parsed.cst)
    update_dt = microseconds_to_utc(parsed.ts)
    interval_seconds = RESOLUTION_SECONDS[parsed.res]
    close_dt = open_dt + timedelta(seconds=interval_seconds)

    return NormalizedWsCandle(
        symbol=parsed.sy.strip(),
        resolution=parsed.res,
        timestamp=open_dt,
        close_time=close_dt,
        update_timestamp=update_dt,
        candle_start_us=parsed.cst,
        update_timestamp_us=parsed.ts,
        open=parsed.o,
        high=parsed.h,
        low=parsed.l,
        close=parsed.c,
        volume=parsed.v,
        is_complete=False,
    )
