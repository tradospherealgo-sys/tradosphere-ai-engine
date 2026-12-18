"""Historical market-data retrieval via Delta REST and strict integrity validation."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from app.backtesting.schemas import (
    HistoricalDataValidationReport,
    HistoricalDataset,
)
from app.exchange.delta_rest import DeltaRestClient
from app.exchange.schemas import InstrumentKind, RawCandle
from app.market_data.daily import DAILY_SECONDS, normalize_daily_candles
from app.market_data.normalizer import (
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
    SupportedResolution,
    normalize_rest_candles,
)
from app.strategy.data_quality import coerce_utc_datetime
from app.strategy.schemas import DailyCandle, REQUIRED_EMA_TIMEFRAMES

_DAILY_SECONDS = DAILY_SECONDS


async def _fetch_chunked_raw_candles(
    rest_client: DeltaRestClient,
    *,
    symbol: str,
    resolution: str,
    interval_seconds: int,
    start: datetime,
    end: datetime,
    max_candles_per_request: int,
) -> list[RawCandle]:
    start_s = int(start.timestamp())
    end_s = int(end.timestamp())
    aligned_start_s = ((start_s + interval_seconds - 1) // interval_seconds) * interval_seconds
    aligned_end_s = (end_s // interval_seconds) * interval_seconds
    if aligned_start_s > aligned_end_s:
        return []

    by_ts: dict[int, RawCandle] = {}
    chunk_start_s = aligned_start_s
    while chunk_start_s <= aligned_end_s:
        chunk_end_s = min(
            aligned_end_s,
            chunk_start_s + (max_candles_per_request - 1) * interval_seconds,
        )
        batch = await rest_client.get_historical_candles(
            symbol=symbol,
            resolution=resolution,
            start=chunk_start_s,
            end=chunk_end_s,
        )
        for item in batch:
            by_ts[item.time] = item
        chunk_start_s = chunk_end_s + interval_seconds
    return [by_ts[ts] for ts in sorted(by_ts)]


async def fetch_historical_dataset(
    rest_client: DeltaRestClient,
    *,
    symbol: str,
    start: datetime,
    end: datetime,
    market_type: InstrumentKind = InstrumentKind.PERPETUAL,
    resolutions: Sequence[SupportedResolution] = REQUIRED_EMA_TIMEFRAMES,
    include_daily: bool = True,
    as_of: datetime | None = None,
    max_candles_per_request: int = 1500,
    daily_lookback_days: int = 1,
) -> HistoricalDataset:
    """Fetch and normalize historical multi-timeframe + daily candles via Delta REST."""
    clean_symbol = symbol.strip()
    if not clean_symbol:
        raise ValueError("symbol must be non-empty")
    if not 1 <= max_candles_per_request <= 2000:
        raise ValueError("max_candles_per_request must be between 1 and 2000")
    if daily_lookback_days < 0:
        raise ValueError("daily_lookback_days must be >= 0")

    start_utc = coerce_utc_datetime(start)
    end_utc = coerce_utc_datetime(end)
    if start_utc >= end_utc:
        raise ValueError("start must be strictly before end")
    as_of_utc = end_utc if as_of is None else coerce_utc_datetime(as_of)

    series_by_resolution: dict[SupportedResolution, NormalizedCandleSeries] = {}
    for res in resolutions:
        interval_s = RESOLUTION_SECONDS[res]
        raw = await _fetch_chunked_raw_candles(
            rest_client,
            symbol=clean_symbol,
            resolution=res,
            interval_seconds=interval_s,
            start=start_utc,
            end=end_utc,
            max_candles_per_request=max_candles_per_request,
        )
        series_by_resolution[res] = normalize_rest_candles(
            raw,
            symbol=clean_symbol,
            resolution=res,
            as_of=as_of_utc,
            expected_start=start_utc,
            expected_end=end_utc,
        )

    daily_candles: list[DailyCandle] = []
    missing_daily: list[datetime] = []
    if include_daily:
        daily_start_day = start_utc.replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - timedelta(days=daily_lookback_days)
        daily_end_day = end_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        raw_daily = await _fetch_chunked_raw_candles(
            rest_client,
            symbol=clean_symbol,
            resolution="1d",
            interval_seconds=_DAILY_SECONDS,
            start=daily_start_day,
            end=daily_end_day,
            max_candles_per_request=max_candles_per_request,
        )
        daily_candles, missing_daily = normalize_daily_candles(
            raw_daily,
            symbol=clean_symbol,
            as_of=as_of_utc,
            expected_start=daily_start_day,
            expected_end=daily_end_day,
        )

    return HistoricalDataset(
        symbol=clean_symbol,
        market_type=market_type,
        start_time=start_utc,
        end_time=end_utc,
        series_by_resolution=series_by_resolution,
        daily_candles=daily_candles,
        missing_daily_timestamps=missing_daily,
    )


def validate_historical_dataset(
    dataset: HistoricalDataset,
    *,
    required_resolutions: Sequence[SupportedResolution] = REQUIRED_EMA_TIMEFRAMES,
) -> HistoricalDataValidationReport:
    """Validate symbol consistency, alignment, completeness, and gaps in a dataset."""
    issues: list[str] = []
    timeframe_counts: dict[str, int] = {}
    missing_by_tf: dict[str, list[datetime]] = {}

    for res in required_resolutions:
        series = dataset.series_by_resolution.get(res)
        if series is None:
            issues.append(f"Missing required {res} historical series")
            timeframe_counts[res] = 0
            missing_by_tf[res] = []
            continue

        timeframe_counts[res] = len(series.candles)
        if series.symbol != dataset.symbol:
            issues.append(
                f"Series {res} symbol {series.symbol!r} does not match dataset symbol {dataset.symbol!r}"
            )
        if series.resolution != res:
            issues.append(
                f"Series resolution {series.resolution!r} does not match {res!r}"
            )

        interval_s = RESOLUTION_SECONDS[res]
        interval_delta = timedelta(seconds=interval_s)
        detected_missing = {
            ts for ts in series.missing_timestamps if ts + interval_delta <= dataset.end_time
        }

        prev_ts: datetime | None = None
        for candle in series.candles:
            if candle.symbol != dataset.symbol:
                issues.append(
                    f"Candle symbol {candle.symbol!r} does not match {dataset.symbol!r} in {res}"
                )
                break
            if candle.timestamp.tzinfo != timezone.utc or candle.close_time.tzinfo != timezone.utc:
                issues.append(f"Non-UTC timestamp in {res} at {candle.timestamp.isoformat()}")
                break
            if int(candle.timestamp.timestamp()) % interval_s != 0:
                issues.append(
                    f"Unaligned timestamp {candle.timestamp.isoformat()} for {res}"
                )
                break
            if candle.close_time != candle.timestamp + interval_delta:
                issues.append(
                    f"Invalid close_time at {candle.timestamp.isoformat()} for {res}"
                )
                break
            if prev_ts is not None:
                if candle.timestamp <= prev_ts:
                    issues.append(
                        f"Non-ascending or duplicate timestamp at {candle.timestamp.isoformat()} in {res}"
                    )
                    break
                gap_ts = prev_ts + interval_delta
                while gap_ts < candle.timestamp:
                    detected_missing.add(gap_ts)
                    gap_ts += interval_delta
            prev_ts = candle.timestamp

        sorted_missing = sorted(detected_missing)
        missing_by_tf[res] = sorted_missing
        if sorted_missing:
            issues.append(
                f"Missing {len(sorted_missing)} candle(s) in {res} (first: {sorted_missing[0].isoformat()})"
            )

    timeframe_counts["1d"] = len(dataset.daily_candles)
    daily_missing = {
        d for d in dataset.missing_daily_timestamps if d + timedelta(days=1) <= dataset.end_time
    }
    prev_day: datetime | None = None
    for d in dataset.daily_candles:
        if d.symbol != dataset.symbol:
            issues.append(
                f"Daily candle symbol {d.symbol!r} does not match {dataset.symbol!r}"
            )
            break
        if (d.close_time - d.timestamp) != timedelta(days=1):
            issues.append(f"Daily candle {d.timestamp.isoformat()} is not 24h")
            break
        if prev_day is not None:
            if d.timestamp <= prev_day:
                issues.append(
                    f"Non-ascending or duplicate daily candle at {d.timestamp.isoformat()}"
                )
                break
            gap_day = prev_day + timedelta(days=1)
            while gap_day < d.timestamp:
                daily_missing.add(gap_day)
                gap_day += timedelta(days=1)
        prev_day = d.timestamp

    sorted_daily_missing = sorted(daily_missing)
    missing_by_tf["1d"] = sorted_daily_missing
    if sorted_daily_missing:
        issues.append(
            f"Missing {len(sorted_daily_missing)} daily candle(s) (first: {sorted_daily_missing[0].isoformat()})"
        )

    return HistoricalDataValidationReport(
        is_valid=not issues,
        symbol=dataset.symbol,
        timeframe_counts=timeframe_counts,
        missing_candles_by_timeframe=missing_by_tf,
        issues=issues,
    )
