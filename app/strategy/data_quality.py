"""Strict market-data quality validation and anti-look-ahead filtering."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import math

from app.market_data.normalizer import (
    NormalizedCandle,
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
    SupportedResolution,
)
from app.strategy.schemas import (
    DailyCandle,
    DataQualityReport,
    REQUIRED_EMA_TIMEFRAMES,
    StrategyConfig,
    TimeframeQualityStatus,
)


def coerce_utc_datetime(value: datetime) -> datetime:
    """Normalize a datetime to UTC-aware, rejecting naive ambiguity if needed."""
    if value.tzinfo is None:
        raise ValueError("evaluation_time must be timezone-aware (UTC)")
    return value.astimezone(timezone.utc)


def derive_strategy_warmup_bars(
    config: StrategyConfig | None = None,
    *,
    include_swing_buffer: bool = True,
) -> int:
    """Derive required completed candles per timeframe from strategy indicator rules.

    Ensures enough completed bars for:
    - EMA9 + slope lookback (`max(ema_min_warmup_bars, ema_period + ema_slope_lookback)`),
    - Confirmed swing detection + sweep lookback (`left + right + 1 + sweep_lookback_bars`),
    - An optional confirmed-swing buffer (`2 * (left + right + 1)`) so multi-swing
      retracements and intact swept swings are present immediately after warmup.
    """
    cfg = config or StrategyConfig()
    ema_bars = max(cfg.ema_min_warmup_bars, cfg.ema_period + cfg.ema_slope_lookback)
    swing_span = cfg.swing_left_bars + cfg.swing_right_bars + 1
    sweep_bars = swing_span + cfg.sweep_lookback_bars
    base_required = max(ema_bars, sweep_bars)
    if not include_swing_buffer:
        return base_required
    return base_required + (2 * swing_span)


def _is_candle_ohlcv_valid(candle: NormalizedCandle | DailyCandle) -> bool:
    values = (candle.open, candle.high, candle.low, candle.close, candle.volume)
    if any(not math.isfinite(v) for v in values):
        return False
    if candle.open <= 0 or candle.high <= 0 or candle.low <= 0 or candle.close <= 0:
        return False
    if candle.volume < 0:
        return False
    if candle.high < candle.low:
        return False
    if candle.high < max(candle.open, candle.close) or candle.low > min(
        candle.open, candle.close
    ):
        return False
    return True


def filter_completed_candles_as_of(
    candles: Sequence[NormalizedCandle],
    evaluation_time: datetime,
) -> list[NormalizedCandle]:
    """Return sorted completed candles with close_time <= evaluation_time (no look-ahead)."""
    eval_utc = coerce_utc_datetime(evaluation_time)
    eligible = [
        c
        for c in candles
        if c.is_complete
        and not c.is_future
        and c.close_time <= eval_utc
        and c.timestamp < c.close_time
    ]
    eligible.sort(key=lambda c: c.timestamp)
    return eligible


def validate_timeframe_series(
    series: NormalizedCandleSeries | None,
    *,
    resolution: SupportedResolution,
    evaluation_time: datetime,
    config: StrategyConfig,
    min_bars: int,
    instrument: str | None = None,
) -> tuple[list[NormalizedCandle], TimeframeQualityStatus]:
    """Validate completeness, ordering, gaps, staleness, and warm-up for one timeframe."""
    eval_utc = coerce_utc_datetime(evaluation_time)
    issues: list[str] = []

    if series is None:
        issues.append(f"Missing required {resolution} series")
        return [], TimeframeQualityStatus(
            timeframe=resolution, is_valid=False, candle_count=0, issues=issues
        )

    if series.resolution != resolution:
        issues.append(
            f"Series resolution {series.resolution!r} does not match expected {resolution!r}"
        )
    if instrument is not None and series.symbol != instrument:
        issues.append(
            f"Series symbol {series.symbol!r} does not match instrument {instrument!r} in {resolution}"
        )

    # Reject if incomplete/future candles exist BEFORE evaluation_time (e.g., an active
    # bar isn't an error if close_time > eval_utc, but an unconfirmed/incomplete bar
    # whose close_time <= eval_utc means missing confirmation).
    for c in series.candles:
        if instrument is not None and c.symbol != instrument:
            issues.append(
                f"Candle symbol {c.symbol!r} does not match instrument {instrument!r} in {resolution}"
            )
            break
        if not _is_candle_ohlcv_valid(c):
            issues.append(f"Malformed OHLCV values at {c.timestamp.isoformat()}")
            break
        if c.timestamp.tzinfo != timezone.utc or c.close_time.tzinfo != timezone.utc:
            issues.append(f"Non-UTC timestamp at {c.timestamp.isoformat()}")
            break
        expected_close = c.timestamp + timedelta(seconds=RESOLUTION_SECONDS[resolution])
        if c.close_time != expected_close:
            issues.append(
                f"Inconsistent candle close_time at {c.timestamp.isoformat()} for {resolution}"
            )
            break
        if c.close_time <= eval_utc and not c.is_complete:
            issues.append(
                f"Incomplete/unconfirmed candle at {c.timestamp.isoformat()} for {resolution}"
            )
            break

    completed = filter_completed_candles_as_of(series.candles, eval_utc)

    # Check duplicate timestamps and missing internal gaps among completed candles
    seen_ts: set[datetime] = set()
    for c in completed:
        if c.timestamp in seen_ts:
            issues.append(f"Duplicate candle timestamp {c.timestamp.isoformat()} in {resolution}")
            break
        seen_ts.add(c.timestamp)

    interval_delta = timedelta(seconds=RESOLUTION_SECONDS[resolution])
    for prev, curr in zip(completed, completed[1:]):
        if curr.timestamp - prev.timestamp > interval_delta:
            issues.append(
                f"Missing candle gap in {resolution} between {prev.timestamp.isoformat()} and {curr.timestamp.isoformat()}"
            )
            break

    # Also honor explicit missing_timestamps recorded up to eval_utc
    for missing_ts in series.missing_timestamps:
        if missing_ts + interval_delta <= eval_utc:
            issues.append(
                f"Missing candle reported at {missing_ts.isoformat()} in {resolution}"
            )
            break

    if len(completed) < min_bars:
        issues.append(
            f"Insufficient completed candles for {resolution}: {len(completed)} < {min_bars}"
        )

    latest_close = completed[-1].close_time if completed else None
    if latest_close is not None:
        max_stale_s = RESOLUTION_SECONDS[resolution] * config.max_staleness_multiplier
        age_s = (eval_utc - latest_close).total_seconds()
        if age_s > max_stale_s:
            issues.append(
                f"Stale {resolution} data: latest closed candle ended {age_s:.0f}s before evaluation_time (limit {max_stale_s:.0f}s)"
            )

    status = TimeframeQualityStatus(
        timeframe=resolution,
        is_valid=not issues,
        candle_count=len(completed),
        latest_close_time=latest_close,
        issues=issues,
    )
    return completed, status


def validate_daily_session_candles(
    daily_candles: Sequence[DailyCandle] | None,
    *,
    evaluation_time: datetime,
    config: StrategyConfig,
    instrument: str | None = None,
) -> tuple[DailyCandle | None, TimeframeQualityStatus]:
    """Validate and select the previous completed UTC daily session candle."""
    eval_utc = coerce_utc_datetime(evaluation_time)
    current_day_start = eval_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    expected_prev_start = current_day_start - timedelta(days=1)
    issues: list[str] = []

    if not daily_candles:
        issues.append("Missing daily candle history for previous-day Fibonacci pivots")
        return None, TimeframeQualityStatus(
            timeframe="1d", is_valid=False, candle_count=0, issues=issues
        )

    valid_completed: list[DailyCandle] = []
    for c in daily_candles:
        if instrument is not None and c.symbol != instrument:
            issues.append(
                f"Daily candle symbol {c.symbol!r} does not match instrument {instrument!r}"
            )
            continue
        if not _is_candle_ohlcv_valid(c):
            issues.append(f"Malformed daily OHLCV at {c.timestamp.isoformat()}")
            continue
        if c.close_time > eval_utc or not c.is_complete or c.is_future:
            # Never use the currently forming or future daily candle
            continue
        if (c.close_time - c.timestamp) != timedelta(days=1):
            issues.append(f"Daily candle at {c.timestamp.isoformat()} is not 24h")
            continue
        if (
            c.timestamp.hour != 0
            or c.timestamp.minute != 0
            or c.timestamp.second != 0
            or c.timestamp.microsecond != 0
        ):
            issues.append(f"Daily candle at {c.timestamp.isoformat()} is not aligned to 00:00Z")
            continue
        valid_completed.append(c)

    valid_completed.sort(key=lambda c: c.timestamp)

    prev_day_candle: DailyCandle | None = None
    for c in reversed(valid_completed):
        if c.timestamp == expected_prev_start and c.close_time == current_day_start:
            prev_day_candle = c
            break

    if prev_day_candle is None:
        # Check if an incomplete daily candle exists for expected_prev_start
        for c in daily_candles:
            if c.timestamp == expected_prev_start and not c.is_complete:
                issues.append(
                    f"Previous daily session {expected_prev_start.date().isoformat()} is incomplete"
                )
                break
        else:
            issues.append(
                f"Previous completed UTC daily session {expected_prev_start.date().isoformat()} is missing"
            )

    if prev_day_candle is not None:
        age_days = (current_day_start - prev_day_candle.timestamp).days
        if age_days > config.max_daily_age_days:
            issues.append(f"Daily session is older than {config.max_daily_age_days} days")

    status = TimeframeQualityStatus(
        timeframe="1d",
        is_valid=prev_day_candle is not None and not issues,
        candle_count=len(valid_completed),
        latest_close_time=prev_day_candle.close_time if prev_day_candle else None,
        issues=issues,
    )
    return (prev_day_candle if status.is_valid else None), status


def validate_strategy_inputs(
    *,
    series_by_resolution: Mapping[SupportedResolution, NormalizedCandleSeries],
    daily_candles: Sequence[DailyCandle] | None,
    trigger_timeframe: SupportedResolution,
    evaluation_time: datetime,
    config: StrategyConfig,
    instrument: str | None = None,
) -> tuple[dict[SupportedResolution, list[NormalizedCandle]], DailyCandle | None, DataQualityReport]:
    """Validate all required timeframes and daily session data before evaluation."""
    eval_utc = coerce_utc_datetime(evaluation_time)
    cleaned: dict[SupportedResolution, list[NormalizedCandle]] = {}
    tf_statuses: dict[str, TimeframeQualityStatus] = {}
    rejection_reasons: list[str] = []

    min_trigger_bars = max(
        config.ema_min_warmup_bars,
        config.swing_left_bars + config.swing_right_bars + 2,
    )

    for res in REQUIRED_EMA_TIMEFRAMES:
        required_bars = (
            min_trigger_bars if res == trigger_timeframe else config.ema_min_warmup_bars
        )
        candles, status = validate_timeframe_series(
            series_by_resolution.get(res),
            resolution=res,
            evaluation_time=eval_utc,
            config=config,
            min_bars=required_bars,
            instrument=instrument,
        )
        cleaned[res] = candles
        tf_statuses[res] = status
        if not status.is_valid:
            rejection_reasons.extend(status.issues)

    # Check cross-timeframe timestamp skew among latest closed candles
    close_times = [
        tf_statuses[res].latest_close_time
        for res in REQUIRED_EMA_TIMEFRAMES
        if tf_statuses[res].latest_close_time is not None
    ]
    if len(close_times) == len(REQUIRED_EMA_TIMEFRAMES):
        skew_s = (max(close_times) - min(close_times)).total_seconds()
        if skew_s > config.max_timeframe_skew_seconds:
            rejection_reasons.append(
                f"Cross-timeframe close_time skew ({skew_s:.0f}s) exceeds max_timeframe_skew_seconds ({config.max_timeframe_skew_seconds}s)"
            )

    prev_daily, daily_status = validate_daily_session_candles(
        daily_candles, evaluation_time=eval_utc, config=config, instrument=instrument
    )
    tf_statuses["1d"] = daily_status
    if not daily_status.is_valid:
        rejection_reasons.extend(daily_status.issues)

    report = DataQualityReport(
        is_valid=not rejection_reasons,
        evaluation_time=eval_utc,
        timeframes=tf_statuses,
        rejection_reasons=rejection_reasons,
    )
    return cleaned, prev_daily, report
