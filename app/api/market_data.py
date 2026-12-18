"""FastAPI router for separated market-data health and buffered candle inspection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from app.database.repositories import MarketDataRepository, StrategyRepository
from app.market_data.normalizer import (
    NormalizedCandle,
    RESOLUTION_SECONDS,
    SupportedResolution,
)
from app.services.market_data_service import (
    ApiLivenessStatus,
    CandleIntegrityStatus,
    ExchangeConnectivityStatus,
    MarketDataHealthStatus,
    MarketDataService,
    WebSocketTransportStatus,
)
from app.strategy.data_quality import (
    filter_completed_candles_as_of,
    validate_daily_session_candles,
)
from app.strategy.fibonacci import (
    calculate_previous_day_pivots,
    calculate_swing_fibonacci_retracement,
)
from app.strategy.indicators import calculate_ema_series
from app.strategy.schemas import (
    DailyCandle,
    DailyPivotLevels,
    FibonacciRetracement,
    LiquiditySweep,
    StrategyConfig,
    SwingPoint,
)
from app.strategy.swings import detect_confirmed_swings, detect_liquidity_sweeps

logger = logging.getLogger(__name__)
router = APIRouter(tags=["market-data"])


class MarketDataCandlesResponse(BaseModel):
    """Read-only snapshot of buffered candles separating confirmed vs provisional bars."""

    symbol: str
    resolution: SupportedResolution
    confirmed_candles: list[NormalizedCandle]
    provisional_candles: list[NormalizedCandle]
    pending_confirmation: list[datetime]
    missing_timestamps: list[datetime]


class DailyPivotsResponse(BaseModel):
    """Previous completed UTC daily session OHLC and derived Fibonacci pivots."""

    symbol: str
    status: Literal["available", "missing", "unavailable", "disabled"]
    reason: str | None = None
    daily_candle: DailyCandle | None = None
    pivots: DailyPivotLevels | None = None


class ChartEmaPoint(BaseModel):
    """Single deterministic EMA 9 timestamp/value pair aligned to candle open_time."""

    timestamp: datetime
    value: float


class ChartSetupSummary(BaseModel):
    """Persisted strategy setup summary overlaid strictly as read-only record."""

    id: str
    symbol: str
    trigger_timeframe: str
    evaluation_time: datetime
    direction: Literal["LONG", "SHORT", "NO_TRADE"]
    is_underlying_only: bool
    entry_zone_low: float | None = None
    entry_zone_high: float | None = None
    stop_loss: float | None = None
    planned_risk_reward: float | None = None
    targets: list[dict[str, Any]] = []
    rejection_reasons: list[str] = []


class ChartAnalysisResponse(BaseModel):
    """Consolidated chart dataset, deterministic overlays, and integrity metadata."""

    symbol: str
    resolution: SupportedResolution
    evaluation_time: datetime
    is_stale: bool = False
    is_quiet: bool = False
    confirmed_candles: list[NormalizedCandle] = []
    provisional_candles: list[NormalizedCandle] = []
    pending_confirmation: list[datetime] = []
    missing_timestamps: list[datetime] = []

    ema_period: int = 9
    ema_warmup_required: int = 27
    ema_ready: bool = False
    ema_reason: str | None = None
    ema_points: list[ChartEmaPoint] = []

    swings: list[SwingPoint] = []
    sweeps: list[LiquiditySweep] = []
    swing_retracement: FibonacciRetracement | None = None
    latest_setup: ChartSetupSummary | None = None


def _get_service(request: Request) -> MarketDataService | None:
    return getattr(request.app.state, "market_data_service", None)


@router.get("/health/market-data", response_model=MarketDataHealthStatus)
def market_data_health(request: Request) -> MarketDataHealthStatus:
    """Return separated health status for API, REST, WebSocket, feeds, and candles."""
    service = _get_service(request)
    if service is None:
        return MarketDataHealthStatus(
            api_liveness=ApiLivenessStatus(),
            exchange_connectivity=ExchangeConnectivityStatus(status="not_started"),
            websocket_transport=WebSocketTransportStatus(status="stopped"),
            feed_statuses=[],
            candle_integrity=CandleIntegrityStatus(),
        )
    return service.get_health_status()


class RateLimitQuotaResponse(BaseModel):
    """Delta public REST rate-limit window for this IP (P3-06)."""

    available: bool
    current_quota: int | None = None
    remaining_time_in_milliseconds: int | None = None
    error: str | None = None


@router.get("/market-data/rate-limit-quota", response_model=RateLimitQuotaResponse)
async def get_rate_limit_quota(request: Request) -> RateLimitQuotaResponse:
    """Read Delta's public GET /v2/rate_limits/quota (one REST call, no credentials)."""
    service = _get_service(request)
    if service is None:
        return RateLimitQuotaResponse(available=False, error="market data service not started")
    try:
        quota = await service.rest_client.get_rate_limit_quota()
    except Exception as exc:  # never surface URLs or payloads
        return RateLimitQuotaResponse(available=False, error=type(exc).__name__)
    return RateLimitQuotaResponse(
        available=True,
        current_quota=quota.current_quota,
        remaining_time_in_milliseconds=quota.remaining_time_in_milliseconds,
    )


@router.get("/market-data/candles", response_model=MarketDataCandlesResponse)
def get_buffered_candles(
    request: Request,
    symbol: str = Query(..., min_length=1, max_length=64),
    resolution: SupportedResolution = Query(...),
    include_provisional: bool = Query(default=False),
) -> MarketDataCandlesResponse:
    """Return currently buffered candles for a symbol/resolution without strategy logic."""
    clean_symbol = symbol.strip()
    if not clean_symbol:
        raise HTTPException(status_code=422, detail="symbol must be non-empty")
    service = _get_service(request)
    if service is None:
        return MarketDataCandlesResponse(
            symbol=clean_symbol,
            resolution=resolution,
            confirmed_candles=[],
            provisional_candles=[],
            pending_confirmation=[],
            missing_timestamps=[],
        )

    confirmed = service.stream_manager.get_confirmed_candles(clean_symbol, resolution)
    provisional = (
        service.stream_manager.get_provisional_candles(clean_symbol, resolution)
        if include_provisional
        else []
    )
    return MarketDataCandlesResponse(
        symbol=clean_symbol,
        resolution=resolution,
        confirmed_candles=confirmed,
        provisional_candles=provisional,
        pending_confirmation=service.stream_manager.get_pending_confirmation(
            clean_symbol, resolution
        ),
        missing_timestamps=service.stream_manager.get_missing_timestamps(
            clean_symbol, resolution
        ),
    )


@router.get("/market-data/daily-pivots", response_model=DailyPivotsResponse)
async def get_daily_pivots(
    request: Request,
    symbol: str = Query(..., min_length=1, max_length=64),
    as_of: datetime | None = Query(default=None),
) -> DailyPivotsResponse:
    """Return previous completed UTC 00:00Z daily OHLC and Fibonacci pivots if valid."""
    clean_symbol = symbol.strip()
    if not clean_symbol:
        raise HTTPException(status_code=422, detail="symbol must be non-empty")
    if as_of is not None and as_of.tzinfo is None:
        raise HTTPException(
            status_code=422, detail="as_of must include a timezone offset (UTC)"
        )

    service = _get_service(request)
    if service is None:
        return DailyPivotsResponse(
            symbol=clean_symbol,
            status="unavailable",
            reason="MarketDataService is not initialized",
        )

    if not service.settings.market_data_enabled or not service.settings.market_data_daily_enabled:
        return DailyPivotsResponse(
            symbol=clean_symbol,
            status="disabled",
            reason="Daily 1d market-data retrieval is disabled by configuration",
        )

    eval_utc = (
        as_of.astimezone(timezone.utc)
        if as_of is not None
        else service._utc_now()
    )
    if eval_utc.tzinfo is None:
        eval_utc = eval_utc.replace(tzinfo=timezone.utc)
    else:
        eval_utc = eval_utc.astimezone(timezone.utc)

    daily_candles = await service.get_completed_daily_candles(
        clean_symbol, as_of=eval_utc
    )
    prev_daily, daily_status = validate_daily_session_candles(
        daily_candles,
        evaluation_time=eval_utc,
        config=StrategyConfig(),
        instrument=clean_symbol,
    )
    if not daily_status.is_valid or prev_daily is None:
        return DailyPivotsResponse(
            symbol=clean_symbol,
            status="missing",
            reason="; ".join(daily_status.issues)
            or "Previous completed UTC daily session is unavailable",
        )

    pivots = calculate_previous_day_pivots(prev_daily)
    return DailyPivotsResponse(
        symbol=clean_symbol,
        status="available",
        daily_candle=prev_daily,
        pivots=pivots,
    )


@router.get("/market-data/chart-analysis", response_model=ChartAnalysisResponse)
async def get_chart_analysis(
    request: Request,
    symbol: str = Query(..., min_length=1, max_length=64),
    resolution: SupportedResolution = Query(...),
    include_provisional: bool = Query(default=False),
    limit: int = Query(default=300, ge=10, le=500),
    as_of: datetime | None = Query(default=None),
) -> ChartAnalysisResponse:
    """Return confirmed/provisional candles plus non-look-ahead EMA 9, swings, sweeps, and Fib retracement."""
    clean_symbol = symbol.strip()
    if not clean_symbol:
        raise HTTPException(status_code=422, detail="symbol must be non-empty")
    if as_of is not None and as_of.tzinfo is None:
        raise HTTPException(
            status_code=422, detail="as_of must include a timezone offset (UTC)"
        )

    service = _get_service(request)
    if service is None:
        eval_utc = (
            as_of.astimezone(timezone.utc)
            if as_of is not None
            else datetime.now(timezone.utc)
        )
        return ChartAnalysisResponse(
            symbol=clean_symbol,
            resolution=resolution,
            evaluation_time=eval_utc,
            ema_ready=False,
            ema_reason="MarketDataService is not initialized",
        )

    eval_utc = (
        as_of.astimezone(timezone.utc)
        if as_of is not None
        else service._utc_now()
    )
    if eval_utc.tzinfo is None:
        eval_utc = eval_utc.replace(tzinfo=timezone.utc)
    else:
        eval_utc = eval_utc.astimezone(timezone.utc)

    # Merge persisted confirmed DB candles (if DB enabled & connected) with in-memory confirmed stream.
    by_open: dict[datetime, NormalizedCandle] = {}
    db = service.database_manager
    latest_setup: ChartSetupSummary | None = None

    if db is not None and db.enabled and (await db.aensure_connected()).connected:
        def _load_from_db() -> tuple[list[NormalizedCandle], ChartSetupSummary | None]:
            with db.session() as db_session:
                db_rows, _ = MarketDataRepository.get_candles(
                    db_session,
                    symbol=clean_symbol,
                    resolution=resolution,
                    end=eval_utc,
                    include_provisional=False,
                    limit=limit,
                    offset=0,
                    newest_first=True,
                )
                loaded = [
                    NormalizedCandle(
                        symbol=clean_symbol,
                        resolution=resolution,
                        timestamp=r.open_time,
                        close_time=r.close_time,
                        open=float(r.open),
                        high=float(r.high),
                        low=float(r.low),
                        close=float(r.close),
                        volume=float(r.volume),
                        is_complete=bool(r.is_complete and not r.is_future),
                        is_future=bool(r.is_future),
                    )
                    for r in db_rows
                ]
                eval_rows, _ = StrategyRepository.list_evaluations(
                    db_session,
                    symbol=clean_symbol,
                    end=eval_utc,
                    limit=10,
                    offset=0,
                )
                found_setup: ChartSetupSummary | None = None
                for ev, sym, _, _ in eval_rows:
                    if ev.trigger_timeframe == resolution:
                        found_setup = ChartSetupSummary(
                            id=ev.id,
                            symbol=sym,
                            trigger_timeframe=ev.trigger_timeframe,
                            evaluation_time=ev.evaluation_time,
                            direction=ev.direction,  # type: ignore[arg-type]
                            is_underlying_only=ev.is_underlying_only,
                            entry_zone_low=float(ev.entry_zone_low)
                            if ev.entry_zone_low is not None
                            else None,
                            entry_zone_high=float(ev.entry_zone_high)
                            if ev.entry_zone_high is not None
                            else None,
                            stop_loss=float(ev.stop_loss)
                            if ev.stop_loss is not None
                            else None,
                            planned_risk_reward=float(ev.planned_risk_reward)
                            if ev.planned_risk_reward is not None
                            else None,
                            targets=list(ev.targets_json or []),
                            rejection_reasons=list(ev.rejection_reasons_json or []),
                        )
                        break
                return loaded, found_setup

        try:
            db_candles, latest_setup = await db.run_in_thread(_load_from_db)
            for c in db_candles:
                by_open[c.timestamp] = c
        except Exception as exc:
            # Degrade gracefully when DB queries fail; fall back to stream buffer
            logger.warning(
                "Chart analysis DB lookup fell back to stream buffer (%s)",
                type(exc).__name__,
            )
            latest_setup = None

    for c in service.stream_manager.get_confirmed_candles(clean_symbol, resolution):
        by_open[c.timestamp] = c

    completed = filter_completed_candles_as_of(list(by_open.values()), eval_utc)
    if len(completed) > limit:
        completed = completed[-limit:]

    pending = [
        ts
        for ts in service.stream_manager.get_pending_confirmation(clean_symbol, resolution)
        if ts <= eval_utc
    ]
    missing = [
        ts
        for ts in service.stream_manager.get_missing_timestamps(clean_symbol, resolution)
        if ts + timedelta(seconds=RESOLUTION_SECONDS[resolution]) <= eval_utc
    ]
    provisional = (
        [
            c
            for c in service.stream_manager.get_provisional_candles(
                clean_symbol, resolution
            )
            if c.timestamp <= eval_utc and not c.is_future
        ]
        if include_provisional
        else []
    )

    ws_feed = service.ws_client.get_feed_statuses().get((clean_symbol, resolution))
    is_stale = bool(ws_feed.is_stale) if ws_feed else False
    is_quiet = bool(ws_feed.is_quiet) if ws_feed else False

    # Detect any internal gap inside the completed series (never bridge gaps silently)
    interval_delta = timedelta(seconds=RESOLUTION_SECONDS[resolution])
    has_internal_gap = any(
        (curr.timestamp - prev.timestamp) > interval_delta
        for prev, curr in zip(completed, completed[1:])
    )

    cfg = StrategyConfig()
    ema_ready = False
    ema_reason: str | None = None
    ema_points: list[ChartEmaPoint] = []

    if len(completed) < cfg.ema_min_warmup_bars:
        ema_reason = (
            f"Insufficient completed candles for EMA {cfg.ema_period} warm-up "
            f"({len(completed)} / {cfg.ema_min_warmup_bars} required)"
        )
    elif has_internal_gap or any(ts >= completed[0].timestamp for ts in missing):
        # Intervals before the first available candle (history the exchange does not
        # return) are reported in missing_timestamps but are not gaps inside the series.
        ema_reason = (
            "EMA 9 withheld because missing candle intervals exist in series "
            "(gaps are never silently bridged)"
        )
    else:
        ema_vals = calculate_ema_series(
            [c.close for c in completed], cfg.ema_period
        )
        offset = cfg.ema_period - 1
        ema_points = [
            ChartEmaPoint(
                timestamp=completed[offset + idx].timestamp,
                value=val,
            )
            for idx, val in enumerate(ema_vals)
        ]
        ema_ready = True

    swings: list[SwingPoint] = []
    sweeps: list[LiquiditySweep] = []
    swing_retracement: FibonacciRetracement | None = None
    if completed and not has_internal_gap:
        raw_swings = detect_confirmed_swings(
            completed,
            left_bars=cfg.swing_left_bars,
            right_bars=cfg.swing_right_bars,
        )
        # Strict anti-look-ahead guard: swing only exists once confirmed_at <= eval_utc
        swings = [s for s in raw_swings if s.confirmed_at <= eval_utc]
        sweeps = [
            sw
            for sw in detect_liquidity_sweeps(
                completed,
                swings,
                timeframe=resolution,
                lookback_bars=cfg.sweep_lookback_bars,
                min_penetration_pct=cfg.min_sweep_penetration_pct,
                reclaim_tolerance_pct=cfg.reclaim_tolerance_pct,
            )
            if sw.sweep_candle_close_time <= eval_utc
        ]
        swing_retracement = calculate_swing_fibonacci_retracement(swings)

    return ChartAnalysisResponse(
        symbol=clean_symbol,
        resolution=resolution,
        evaluation_time=eval_utc,
        is_stale=is_stale,
        is_quiet=is_quiet,
        confirmed_candles=completed,
        provisional_candles=provisional,
        pending_confirmation=pending,
        missing_timestamps=missing,
        ema_period=cfg.ema_period,
        ema_warmup_required=cfg.ema_min_warmup_bars,
        ema_ready=ema_ready,
        ema_reason=ema_reason,
        ema_points=ema_points,
        swings=swings,
        sweeps=sweeps,
        swing_retracement=swing_retracement,
        latest_setup=latest_setup,
    )
