"""Consolidated UTC 00:00Z daily session candle normalization and helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import math
from typing import Any

from app.exchange.schemas import RawCandle
from app.market_data.normalizer import (
    DuplicateCandleError,
    FutureCandleError,
    MalformedCandleError,
    MissingCandlesError,
)
from app.strategy.data_quality import coerce_utc_datetime
from app.strategy.schemas import DailyCandle

DAILY_SECONDS = 86400
_MILLISECOND_EPOCH_THRESHOLD = 100_000_000_000
_MAX_EPOCH_SECONDS = 4_102_444_800  # 2100-01-01T00:00:00Z


def _validate_epoch_seconds(value: Any, *, field_name: str, index: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float):
            raise MalformedCandleError(
                f"Daily candle {index}: '{field_name}' must be an integer Unix epoch (seconds), not float"
            )
        raise MalformedCandleError(
            f"Daily candle {index}: '{field_name}' must be an integer Unix epoch (seconds)"
        )
    if value < 0:
        raise MalformedCandleError(
            f"Daily candle {index}: '{field_name}' cannot be negative"
        )
    if value >= _MILLISECOND_EPOCH_THRESHOLD:
        raise MalformedCandleError(
            f"Daily candle {index}: '{field_name}' appears to be in milliseconds or microseconds; expected Unix seconds"
        )
    if value > _MAX_EPOCH_SECONDS:
        raise MalformedCandleError(
            f"Daily candle {index}: '{field_name}' exceeds valid UTC range"
        )
    return value


def _coerce_boundary_seconds(value: datetime | int, *, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} cannot be boolean")
    if isinstance(value, float):
        raise ValueError(f"{name} must be integer seconds or datetime, not float")
    if isinstance(value, datetime):
        utc_dt = coerce_utc_datetime(value)
        return int(utc_dt.timestamp())
    return _validate_epoch_seconds(value, field_name=name, index=0)


def normalize_daily_candles(
    raw_candles: Sequence[RawCandle | Mapping[str, Any]],
    *,
    symbol: str,
    as_of: datetime | None = None,
    expected_start: datetime | int | None = None,
    expected_end: datetime | int | None = None,
    allow_future_candles: bool = False,
    raise_on_missing: bool = False,
) -> tuple[list[DailyCandle], list[datetime]]:
    """Validate and normalize REST 1d candles to UTC 00:00Z DailyCandle objects."""
    clean_symbol = symbol.strip()
    if not clean_symbol:
        raise ValueError("symbol must be non-empty")

    as_of_utc = (
        datetime.now(timezone.utc) if as_of is None else coerce_utc_datetime(as_of)
    )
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
    normalized: list[DailyCandle] = []

    for idx, item in enumerate(raw_candles):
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
            raise MalformedCandleError(
                f"Daily candle {idx}: expected mapping or RawCandle"
            )

        for req in ("time", "open", "high", "low", "close", "volume"):
            if req not in raw:
                raise MalformedCandleError(f"Daily candle {idx}: missing field '{req}'")

        ts = _validate_epoch_seconds(raw["time"], field_name="time", index=idx)
        if ts % DAILY_SECONDS != 0:
            raise MalformedCandleError(
                f"Daily candle {idx}: timestamp {ts} is not aligned to UTC 00:00Z boundary"
            )
        if ts in seen_epochs:
            dup_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            raise DuplicateCandleError(
                f"Duplicate daily candle timestamp detected: {dup_dt.isoformat()}"
            )
        seen_epochs.add(ts)

        ohlcv: list[float] = []
        for field in ("open", "high", "low", "close", "volume"):
            val = raw[field]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise MalformedCandleError(
                    f"Daily candle {idx}: '{field}' must be numeric"
                )
            num = float(val)
            if not math.isfinite(num):
                raise MalformedCandleError(
                    f"Daily candle {idx}: '{field}' must be finite"
                )
            ohlcv.append(num)

        open_p, high_p, low_p, close_p, volume = ohlcv
        if open_p <= 0 or high_p <= 0 or low_p <= 0 or close_p <= 0:
            raise MalformedCandleError(
                f"Daily candle {idx}: OHLC prices must be positive"
            )
        if volume < 0:
            raise MalformedCandleError(
                f"Daily candle {idx}: volume cannot be negative"
            )
        if high_p < low_p or high_p < max(open_p, close_p) or low_p > min(open_p, close_p):
            raise MalformedCandleError(f"Daily candle {idx}: invalid OHLC bounds")

        open_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        close_dt = open_dt + timedelta(days=1)
        is_future = open_dt > as_of_utc
        if is_future and not allow_future_candles:
            raise FutureCandleError(
                f"Daily candle {idx}: {open_dt.isoformat()} is in the future relative to {as_of_utc.isoformat()}"
            )

        normalized.append(
            DailyCandle(
                symbol=clean_symbol,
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

    normalized.sort(key=lambda c: c.timestamp)

    first_ts = (
        ((start_s + DAILY_SECONDS - 1) // DAILY_SECONDS) * DAILY_SECONDS
        if start_s is not None
        else (int(normalized[0].timestamp.timestamp()) if normalized else None)
    )
    last_ts = (
        (end_s // DAILY_SECONDS) * DAILY_SECONDS
        if end_s is not None
        else (int(normalized[-1].timestamp.timestamp()) if normalized else None)
    )
    if normalized:
        min_ts = int(normalized[0].timestamp.timestamp())
        max_ts = int(normalized[-1].timestamp.timestamp())
        first_ts = min_ts if first_ts is None or min_ts < first_ts else first_ts
        last_ts = max_ts if last_ts is None or max_ts > last_ts else last_ts

    missing_days: list[datetime] = []
    if first_ts is not None and last_ts is not None and first_ts <= last_ts:
        for ts in range(first_ts, last_ts + 1, DAILY_SECONDS):
            if ts not in seen_epochs:
                missing_days.append(datetime.fromtimestamp(ts, tz=timezone.utc))

    if raise_on_missing and missing_days:
        formatted = ", ".join(d.isoformat() for d in missing_days)
        raise MissingCandlesError(f"Missing daily candle timestamps detected: {formatted}")

    return normalized, missing_days


def previous_completed_utc_day_start(as_of: datetime) -> datetime:
    """Return the 00:00:00Z timestamp of the immediately preceding completed UTC day."""
    eval_utc = coerce_utc_datetime(as_of)
    current_day_start = eval_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    return current_day_start - timedelta(days=1)


def select_completed_daily_candles(
    candles: Sequence[DailyCandle],
    *,
    as_of: datetime,
) -> list[DailyCandle]:
    """Keep strictly completed non-future UTC daily candles closed by as_of."""
    eval_utc = coerce_utc_datetime(as_of)
    completed = [
        c
        for c in candles
        if c.is_complete and not c.is_future and c.close_time <= eval_utc
    ]
    completed.sort(key=lambda c: c.timestamp)
    return completed
