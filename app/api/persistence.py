"""Paginated API endpoints for database readiness, historical data, signals, journal, and backtests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import math
from typing import Annotated, Any, Literal
import uuid

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.backtesting.engine import compute_config_hash
from app.backtesting.runner import BacktestRunner
from app.backtesting.historical_data import _fetch_chunked_raw_candles
from app.backtesting.schemas import BacktestConfig, HistoricalDataset
from app.config import get_settings
from app.core.logging import redact_secrets
from app.database.repositories import (
    BacktestRepository,
    MarketDataRepository,
    StrategyRepository,
)
from app.database.session import DatabaseManager, DatabaseStatus, DatabaseUnavailableError
from app.exchange.delta_rest import DeltaRestError
from app.exchange.schemas import InstrumentKind
from app.market_data.daily import normalize_daily_candles, select_completed_daily_candles
from app.market_data.normalizer import (
    CandleNormalizationError,
    NormalizedCandle,
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
    SupportedResolution,
    normalize_rest_candles,
)
from app.strategy.schemas import DailyCandle, REQUIRED_EMA_TIMEFRAMES

logger = logging.getLogger(__name__)
router = APIRouter(tags=["persistence"])


class HistoricalCandleItem(BaseModel):
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    is_complete: bool
    is_provisional: bool
    is_future: bool
    source: str


class PaginatedCandlesResponse(BaseModel):
    symbol: str
    resolution: str
    total: int
    limit: int
    offset: int
    items: list[HistoricalCandleItem]


class StrategySignalItem(BaseModel):
    id: str
    symbol: str
    strategy_name: str
    strategy_config_hash: str
    trigger_timeframe: str
    evaluation_time: datetime
    direction: str
    is_underlying_only: bool
    entry_zone_low: Decimal | None = None
    entry_zone_high: Decimal | None = None
    stop_loss: Decimal | None = None
    planned_risk_reward: Decimal | None = None
    targets: list[dict[str, Any]] | None = None
    evidence: dict[str, Any] | None = None
    rejection_reasons: list[str]


class PaginatedSignalsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[StrategySignalItem]


class TradeFillItem(BaseModel):
    fill_role: str
    side: str
    fill_timestamp: datetime
    base_price: Decimal | None = None
    fill_price: Decimal
    quantity: Decimal
    fee_amount: Decimal
    slippage_amount: Decimal
    reason: str | None = None


class TradeJournalItem(BaseModel):
    id: str
    backtest_run_id: str | None = None
    journal_code: str
    symbol: str
    strategy_name: str
    execution_mode: str
    timeframe: str
    signal_timestamp: datetime
    direction: str
    execution_status: str
    outcome: str
    planned_entry_price: Decimal | None = None
    stop_loss: Decimal | None = None
    selected_target_label: str | None = None
    selected_target_price: Decimal | None = None
    planned_risk_reward: Decimal | None = None
    entry_fill_timestamp: datetime | None = None
    entry_fill_price: Decimal | None = None
    exit_timestamp: datetime | None = None
    exit_price: Decimal | None = None
    exit_reason: str | None = None
    both_sl_tp_touched: bool
    bars_held: int
    quantity: Decimal
    fees: Decimal
    slippage_cost: Decimal
    gross_pnl: Decimal
    net_pnl: Decimal
    realized_r: Decimal | None = None
    fills: list[TradeFillItem] = []
    evidence: dict[str, Any] | None = None
    rejection_reasons: list[str]


class PaginatedJournalResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[TradeJournalItem]


class BacktestRunSummary(BaseModel):
    id: str
    run_key: str
    symbol: str
    strategy_name: str
    strategy_version: str
    backtest_config_hash: str
    trigger_timeframe: str
    evaluation_start: datetime
    evaluation_end: datetime
    initial_capital: Decimal
    final_equity: Decimal
    total_evaluations: int
    total_signals: int
    executed_trades: int
    rejected_evaluations: int
    net_pnl: Decimal
    win_rate: Decimal | None = None
    profit_factor: Decimal | None = None
    max_drawdown: Decimal
    average_realized_r: Decimal | None = None
    created_at: datetime


class PaginatedBacktestRunsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[BacktestRunSummary]


class BacktestRunDetailResponse(BacktestRunSummary):
    backtest_config: dict[str, Any]
    dataset_metadata: dict[str, Any]
    validation_report: dict[str, Any]
    metrics: dict[str, Any]
    split_info: dict[str, Any] | None = None
    overfitting_diagnostics: dict[str, Any] | None = None


def _get_db_manager(request: Request) -> DatabaseManager | None:
    direct = getattr(request.app.state, "database_manager", None)
    if direct is not None:
        return direct
    service = getattr(request.app.state, "market_data_service", None)
    if service is not None:
        return getattr(service, "database_manager", None)
    return None


def _require_enabled_db(request: Request) -> DatabaseManager:
    db = _get_db_manager(request)
    if db is None or not db.enabled:
        raise HTTPException(
            status_code=503, detail="Database persistence is disabled"
        )
    return db


def _coerce_query_dt(value: datetime | None, name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise HTTPException(
            status_code=422, detail=f"{name} must include a timezone offset (UTC)"
        )
    return value.astimezone(timezone.utc)



def _get_backtest_runner(request: Request) -> BacktestRunner:
    runner = getattr(request.app.state, "backtest_runner", None)
    if runner is None:
        settings = getattr(request.app.state, "settings", None)
        kind = getattr(settings, "backtest_executor", "process")
        runner = BacktestRunner(kind=kind)
        request.app.state.backtest_runner = runner
    return runner

@router.get("/health/database", response_model=DatabaseStatus)
async def database_readiness(request: Request) -> JSONResponse:
    """Report separated database readiness without exposing secrets."""
    db = _get_db_manager(request)
    if db is None or not db.enabled:
        status = DatabaseStatus(enabled=False, connected=False, status="disabled")
        return JSONResponse(status_code=200, content=status.model_dump(mode="json"))

    status = await db.aping()
    code = 200 if status.connected else 503
    return JSONResponse(status_code=code, content=status.model_dump(mode="json"))


@router.get("/market-data/history", response_model=PaginatedCandlesResponse)
async def get_historical_candles(
    request: Request,
    symbol: str = Query(..., min_length=1, max_length=64),
    resolution: Literal["5m", "15m", "1h", "4h", "1d"] = Query(...),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    include_provisional: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> PaginatedCandlesResponse:
    db = _require_enabled_db(request)
    clean_symbol = symbol.strip()
    if not clean_symbol:
        raise HTTPException(status_code=422, detail="symbol must be non-empty")
    start_utc = _coerce_query_dt(start, "start")
    end_utc = _coerce_query_dt(end, "end")
    if start_utc and end_utc and start_utc > end_utc:
        raise HTTPException(status_code=422, detail="start must be <= end")

    def _query() -> tuple[list[HistoricalCandleItem], int]:
        with db.session() as db_session:
            rows, total = MarketDataRepository.get_candles(
                db_session,
                symbol=clean_symbol,
                resolution=resolution,
                start=start_utc,
                end=end_utc,
                include_provisional=include_provisional,
                limit=limit,
                offset=offset,
            )
            items = [
                HistoricalCandleItem(
                    open_time=r.open_time,
                    close_time=r.close_time,
                    open=r.open,
                    high=r.high,
                    low=r.low,
                    close=r.close,
                    volume=r.volume,
                    is_complete=r.is_complete,
                    is_provisional=r.is_provisional,
                    is_future=r.is_future,
                    source=r.source,
                )
                for r in rows
            ]
            return items, total

    try:
        items, total = await db.run_in_thread(_query)
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503, detail=f"Database unavailable: {type(exc).__name__}"
        ) from exc

    return PaginatedCandlesResponse(
        symbol=symbol.strip(),
        resolution=resolution,
        total=total,
        limit=limit,
        offset=offset,
        items=items,
    )


@router.get("/strategy/signals", response_model=PaginatedSignalsResponse)
async def get_strategy_signals(
    request: Request,
    symbol: str | None = Query(default=None, min_length=1, max_length=64),
    direction: Literal["LONG", "SHORT", "NO_TRADE"] | None = Query(default=None),
    strategy_name: str | None = Query(default=None, min_length=1, max_length=64),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedSignalsResponse:
    db = _require_enabled_db(request)
    start_utc = _coerce_query_dt(start, "start")
    end_utc = _coerce_query_dt(end, "end")
    if start_utc and end_utc and start_utc > end_utc:
        raise HTTPException(status_code=422, detail="start must be <= end")

    def _query() -> tuple[list[StrategySignalItem], int]:
        with db.session() as db_session:
            rows, total = StrategyRepository.list_evaluations(
                db_session,
                symbol=symbol,
                direction=direction,
                strategy_name=strategy_name,
                start=start_utc,
                end=end_utc,
                limit=limit,
                offset=offset,
            )
            items = [
                StrategySignalItem(
                    id=ev.id,
                    symbol=sym,
                    strategy_name=s_name,
                    strategy_config_hash=cfg_hash,
                    trigger_timeframe=ev.trigger_timeframe,
                    evaluation_time=ev.evaluation_time,
                    direction=ev.direction,
                    is_underlying_only=ev.is_underlying_only,
                    entry_zone_low=ev.entry_zone_low,
                    entry_zone_high=ev.entry_zone_high,
                    stop_loss=ev.stop_loss,
                    planned_risk_reward=ev.planned_risk_reward,
                    targets=ev.targets_json,
                    evidence=ev.evidence_json,
                    rejection_reasons=ev.rejection_reasons_json,
                )
                for ev, sym, s_name, cfg_hash in rows
            ]
            return items, total

    try:
        items, total = await db.run_in_thread(_query)
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503, detail=f"Database unavailable: {type(exc).__name__}"
        ) from exc

    return PaginatedSignalsResponse(
        total=total, limit=limit, offset=offset, items=items
    )


@router.get("/journal/entries", response_model=PaginatedJournalResponse)
async def get_trade_journal(
    request: Request,
    symbol: str | None = Query(default=None, min_length=1, max_length=64),
    direction: Literal["LONG", "SHORT", "NO_TRADE"] | None = Query(default=None),
    strategy_name: str | None = Query(default=None, min_length=1, max_length=64),
    outcome: Literal["WIN", "LOSS", "BREAKEVEN", "NO_FILL", "NO_TRADE", "OPEN"] | None = Query(
        default=None
    ),
    execution_mode: Literal["paper", "backtest"] | None = Query(default=None),
    backtest_run_id: str | None = Query(default=None, min_length=1, max_length=64),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedJournalResponse:
    db = _require_enabled_db(request)
    start_utc = _coerce_query_dt(start, "start")
    end_utc = _coerce_query_dt(end, "end")
    if start_utc and end_utc and start_utc > end_utc:
        raise HTTPException(status_code=422, detail="start must be <= end")

    def _query() -> tuple[list[TradeJournalItem], int]:
        with db.session() as db_session:
            rows, total = BacktestRepository.list_journal_entries(
                db_session,
                symbol=symbol,
                start=start_utc,
                end=end_utc,
                direction=direction,
                strategy_name=strategy_name,
                outcome=outcome,
                execution_mode=execution_mode,
                backtest_run_id=backtest_run_id,
                limit=limit,
                offset=offset,
            )
            items = [
                TradeJournalItem(
                    id=rec.id,
                    backtest_run_id=rec.backtest_run_id,
                    journal_code=rec.journal_code,
                    symbol=sym,
                    strategy_name=s_name,
                    execution_mode=rec.execution_mode,
                    timeframe=rec.timeframe,
                    signal_timestamp=rec.signal_timestamp,
                    direction=rec.direction,
                    execution_status=rec.execution_status,
                    outcome=rec.outcome,
                    planned_entry_price=rec.planned_entry_price,
                    stop_loss=rec.stop_loss,
                    selected_target_label=rec.selected_target_label,
                    selected_target_price=rec.selected_target_price,
                    planned_risk_reward=rec.planned_risk_reward,
                    entry_fill_timestamp=rec.entry_fill_timestamp,
                    entry_fill_price=rec.entry_fill_price,
                    exit_timestamp=rec.exit_timestamp,
                    exit_price=rec.exit_price,
                    exit_reason=rec.exit_reason,
                    both_sl_tp_touched=rec.both_sl_tp_touched,
                    bars_held=rec.bars_held,
                    quantity=rec.quantity,
                    fees=rec.fees,
                    slippage_cost=rec.slippage_cost,
                    gross_pnl=rec.gross_pnl,
                    net_pnl=rec.net_pnl,
                    realized_r=rec.realized_r,
                    fills=[
                        TradeFillItem(
                            fill_role=f.fill_role,
                            side=f.side,
                            fill_timestamp=f.fill_timestamp,
                            base_price=f.base_price,
                            fill_price=f.fill_price,
                            quantity=f.quantity,
                            fee_amount=f.fee_amount,
                            slippage_amount=f.slippage_amount,
                            reason=f.reason,
                        )
                        for f in rec.fills
                    ],
                    evidence=rec.evidence_json,
                    rejection_reasons=rec.rejection_reasons_json,
                )
                for rec, sym, s_name in rows
            ]
            return items, total

    try:
        items, total = await db.run_in_thread(_query)
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503, detail=f"Database unavailable: {type(exc).__name__}"
        ) from exc

    return PaginatedJournalResponse(
        total=total, limit=limit, offset=offset, items=items
    )


@router.get("/backtests/runs", response_model=PaginatedBacktestRunsResponse)
async def list_backtest_runs(
    request: Request,
    symbol: str | None = Query(default=None, min_length=1, max_length=64),
    strategy_name: str | None = Query(default=None, min_length=1, max_length=64),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PaginatedBacktestRunsResponse:
    db = _require_enabled_db(request)

    def _query() -> tuple[list[BacktestRunSummary], int]:
        with db.session() as db_session:
            rows, total = BacktestRepository.list_runs(
                db_session,
                symbol=symbol,
                strategy_name=strategy_name,
                limit=limit,
                offset=offset,
            )
            items = [
                BacktestRunSummary(
                    id=run.id,
                    run_key=run.run_key,
                    symbol=sym,
                    strategy_name=s_name,
                    strategy_version=s_ver,
                    backtest_config_hash=run.backtest_config_hash,
                    trigger_timeframe=run.trigger_timeframe,
                    evaluation_start=run.evaluation_start,
                    evaluation_end=run.evaluation_end,
                    initial_capital=run.initial_capital,
                    final_equity=run.final_equity,
                    total_evaluations=run.total_evaluations,
                    total_signals=run.total_signals,
                    executed_trades=run.executed_trades,
                    rejected_evaluations=run.rejected_evaluations,
                    net_pnl=run.net_pnl,
                    win_rate=run.win_rate,
                    profit_factor=run.profit_factor,
                    max_drawdown=run.max_drawdown,
                    average_realized_r=run.average_realized_r,
                    created_at=run.created_at,
                )
                for run, sym, s_name, s_ver in rows
            ]
            return items, total

    try:
        items, total = await db.run_in_thread(_query)
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503, detail=f"Database unavailable: {type(exc).__name__}"
        ) from exc

    return PaginatedBacktestRunsResponse(
        total=total, limit=limit, offset=offset, items=items
    )


@router.get("/backtests/runs/{run_id}", response_model=BacktestRunDetailResponse)
async def get_backtest_run_detail(
    request: Request,
    run_id: str,
) -> BacktestRunDetailResponse:
    db = _require_enabled_db(request)

    def _query() -> BacktestRunDetailResponse | None:
        with db.session() as db_session:
            found = BacktestRepository.get_run(db_session, run_id)
            if found is None:
                return None
            run, sym, s_name, s_ver = found
            return BacktestRunDetailResponse(
                id=run.id,
                run_key=run.run_key,
                symbol=sym,
                strategy_name=s_name,
                strategy_version=s_ver,
                backtest_config_hash=run.backtest_config_hash,
                trigger_timeframe=run.trigger_timeframe,
                evaluation_start=run.evaluation_start,
                evaluation_end=run.evaluation_end,
                initial_capital=run.initial_capital,
                final_equity=run.final_equity,
                total_evaluations=run.total_evaluations,
                total_signals=run.total_signals,
                executed_trades=run.executed_trades,
                rejected_evaluations=run.rejected_evaluations,
                net_pnl=run.net_pnl,
                win_rate=run.win_rate,
                profit_factor=run.profit_factor,
                max_drawdown=run.max_drawdown,
                average_realized_r=run.average_realized_r,
                created_at=run.created_at,
                backtest_config=run.backtest_config_json,
                dataset_metadata=run.dataset_metadata_json,
                validation_report=run.validation_report_json,
                metrics=run.metrics_json,
                split_info=run.split_info_json,
                overfitting_diagnostics=run.overfitting_diagnostics_json,
            )

    try:
        detail = await db.run_in_thread(_query)
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503, detail=f"Database unavailable: {type(exc).__name__}"
        ) from exc

    if detail is None:
        raise HTTPException(status_code=404, detail="Backtest run not found")
    return detail


class RunBacktestRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=64)
    trigger_timeframe: SupportedResolution = "15m"
    lookback_days: int = Field(default=7, ge=2, le=365)
    initial_capital: Annotated[float, Field(default=10000.0, gt=0.0, allow_inf_nan=False)] = 10000.0
    position_notional: Annotated[float, Field(default=1000.0, gt=0.0, allow_inf_nan=False)] = 1000.0
    fee_rate: Annotated[float, Field(default=0.0005, ge=0.0, le=0.05, allow_inf_nan=False)] = 0.0005
    slippage_bps: Annotated[float, Field(default=5.0, ge=0.0, le=500.0, allow_inf_nan=False)] = 5.0
    train_ratio: Annotated[float | None, Field(default=0.7, ge=0.1, le=0.9, allow_inf_nan=False)] = 0.7
    fetch_missing_from_exchange: bool = True

    @field_validator("symbol")
    @classmethod
    def _validate_non_blank_symbol(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("symbol must be non-empty")
        return clean

    @field_validator("initial_capital", "position_notional", "fee_rate", "slippage_bps", "train_ratio")
    @classmethod
    def _validate_finite_float(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("numeric field must be finite")
        return value


def _compute_missing_window_timestamps(
    candles: list[NormalizedCandle],
    *,
    resolution: SupportedResolution,
    start_utc: datetime,
    end_utc: datetime,
) -> list[datetime]:
    interval_s = RESOLUTION_SECONDS[resolution]
    aligned_start_s = ((int(start_utc.timestamp()) + interval_s - 1) // interval_s) * interval_s
    aligned_end_s = ((int(end_utc.timestamp()) // interval_s) * interval_s) - interval_s
    if aligned_start_s > aligned_end_s:
        return []
    present = {int(c.timestamp.timestamp()) for c in candles}
    return [
        datetime.fromtimestamp(ts_s, tz=timezone.utc)
        for ts_s in range(aligned_start_s, aligned_end_s + 1, interval_s)
        if ts_s not in present
    ]


@router.post("/backtests/run", response_model=BacktestRunDetailResponse)
async def execute_and_persist_backtest(
    request: Request,
    payload: RunBacktestRequest,
) -> BacktestRunDetailResponse:
    """Run a chronological zero-look-ahead backtest (with optional OOS split) and persist it."""
    clean_symbol = payload.symbol.strip()
    if not clean_symbol:
        raise HTTPException(status_code=422, detail="symbol must be non-empty")

    app_settings = getattr(request.app.state, "settings", None) or get_settings()
    if payload.lookback_days > app_settings.backtest_max_lookback_days:
        raise HTTPException(
            status_code=422,
            detail=(
                f"lookback_days ({payload.lookback_days}) exceeds configured maximum "
                f"({app_settings.backtest_max_lookback_days} days)"
            ),
        )

    now_utc = datetime.now(timezone.utc)
    start_utc = now_utc - timedelta(days=payload.lookback_days)
    max_bars = app_settings.backtest_max_candles_per_timeframe
    page_size = app_settings.backtest_db_page_size
    window_seconds = max(0, int((now_utc - start_utc).total_seconds()))

    for res in REQUIRED_EMA_TIMEFRAMES:
        estimated_bars = (window_seconds // RESOLUTION_SECONDS[res]) + 1
        if estimated_bars > max_bars:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Requested {payload.lookback_days}d window (~{estimated_bars} candles for {res}) "
                    f"exceeds backtest_max_candles_per_timeframe={max_bars}; reduce lookback_days"
                ),
            )

    db = _get_db_manager(request)
    md_service = getattr(request.app.state, "market_data_service", None)

    db_candles_by_res: dict[SupportedResolution, dict[datetime, NormalizedCandle]] = {}
    daily_candles: list[DailyCandle] = []

    if db is not None and db.enabled:
        db_status = await db.aensure_connected()
        if db_status.connected:
            def _load_db_hist() -> tuple[dict[SupportedResolution, list[NormalizedCandle]], list[DailyCandle]]:
                loaded: dict[SupportedResolution, list[NormalizedCandle]] = {}
                with db.session() as db_session:
                    for res in REQUIRED_EMA_TIMEFRAMES:
                        res_candles: list[NormalizedCandle] = []
                        offset = 0
                        while True:
                            rows, total = MarketDataRepository.get_candles(
                                db_session,
                                symbol=clean_symbol,
                                resolution=res,
                                start=start_utc,
                                end=now_utc,
                                include_provisional=False,
                                limit=page_size,
                                offset=offset,
                                newest_first=False,
                            )
                            if total > max_bars:
                                raise ValueError(
                                    f"Stored {res} history ({total} rows) exceeds backtest_max_candles_per_timeframe={max_bars}"
                                )
                            res_candles.extend(
                                NormalizedCandle(
                                    symbol=clean_symbol,
                                    resolution=res,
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
                                for r in rows
                                if r.is_complete and not r.is_future
                            )
                            offset += len(rows)
                            if not rows or offset >= total:
                                break
                        loaded[res] = res_candles
                    d_candles = MarketDataRepository.get_daily_candles(
                        db_session,
                        symbol=clean_symbol,
                        limit=max(90, payload.lookback_days + 10),
                    )
                return loaded, d_candles

            try:
                db_loaded, daily_candles = await db.run_in_thread(_load_db_hist)
                for res, candles in db_loaded.items():
                    db_candles_by_res[res] = {c.timestamp: c for c in candles}
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
                raise HTTPException(
                    status_code=503,
                    detail=f"Database operation unavailable ({type(exc).__name__})",
                ) from exc

    series_by_res: dict[SupportedResolution, NormalizedCandleSeries] = {}
    gap_fill_errors: list[str] = []
    for res in REQUIRED_EMA_TIMEFRAMES:
        merged_by_ts: dict[datetime, NormalizedCandle] = dict(db_candles_by_res.get(res, {}))
        missing_ts = _compute_missing_window_timestamps(
            list(merged_by_ts.values()),
            resolution=res,
            start_utc=start_utc,
            end_utc=now_utc,
        )

        if md_service is not None:
            for c in md_service.stream_manager.get_confirmed_candles(clean_symbol, res):
                if start_utc <= c.timestamp <= now_utc and c.timestamp not in merged_by_ts:
                    merged_by_ts[c.timestamp] = c
            missing_ts = _compute_missing_window_timestamps(
                list(merged_by_ts.values()),
                resolution=res,
                start_utc=start_utc,
                end_utc=now_utc,
            )

            if payload.fetch_missing_from_exchange and (not merged_by_ts or missing_ts):
                try:
                    raw = await _fetch_chunked_raw_candles(
                        md_service.rest_client,
                        symbol=clean_symbol,
                        resolution=res,
                        interval_seconds=RESOLUTION_SECONDS[res],
                        start=start_utc,
                        end=now_utc,
                        max_candles_per_request=min(2000, page_size),
                    )
                    norm = normalize_rest_candles(
                        raw,
                        symbol=clean_symbol,
                        resolution=res,
                        as_of=now_utc,
                        expected_start=start_utc,
                        expected_end=now_utc,
                    )
                    for c in norm.candles:
                        if c.is_complete and not c.is_future:
                            merged_by_ts[c.timestamp] = c
                    missing_ts = _compute_missing_window_timestamps(
                        list(merged_by_ts.values()),
                        resolution=res,
                        start_utc=start_utc,
                        end_utc=now_utc,
                    )
                except (
                    DeltaRestError,
                    CandleNormalizationError,
                    ValueError,
                    RuntimeError,
                ) as exc:
                    msg = (
                        f"REST gap fill failed for {clean_symbol} {res} "
                        f"({type(exc).__name__}): {redact_secrets(str(exc))}"
                    )
                    logger.warning(msg)
                    gap_fill_errors.append(msg[:240])
                except Exception as exc:
                    msg = f"Unexpected REST gap fill error for {clean_symbol} {res} ({type(exc).__name__})"
                    logger.warning(msg)
                    gap_fill_errors.append(msg)

        sorted_candles = sorted(merged_by_ts.values(), key=lambda c: c.timestamp)
        if len(sorted_candles) > max_bars:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Loaded {len(sorted_candles)} candles for {clean_symbol} {res}, "
                    f"exceeding limit {max_bars}"
                ),
            )
        series_by_res[res] = NormalizedCandleSeries(
            symbol=clean_symbol,
            resolution=res,
            candles=sorted_candles,
            missing_timestamps=missing_ts,
        )

    if md_service is not None and not daily_candles:
        daily_candles = await md_service.get_completed_daily_candles(
            clean_symbol, as_of=now_utc
        )
        if not daily_candles and payload.fetch_missing_from_exchange:
            try:
                raw_d = await _fetch_chunked_raw_candles(
                    md_service.rest_client,
                    symbol=clean_symbol,
                    resolution="1d",
                    interval_seconds=86400,
                    start=start_utc - timedelta(days=3),
                    end=now_utc,
                    max_candles_per_request=min(2000, page_size),
                )
                norm_d, _ = normalize_daily_candles(raw_d, symbol=clean_symbol, as_of=now_utc)
                daily_candles = select_completed_daily_candles(norm_d, as_of=now_utc)
            except (
                DeltaRestError,
                CandleNormalizationError,
                ValueError,
                RuntimeError,
            ) as exc:
                msg = (
                    f"REST daily gap fill failed for {clean_symbol} "
                    f"({type(exc).__name__}): {redact_secrets(str(exc))}"
                )
                logger.warning(msg)
                gap_fill_errors.append(msg[:240])
            except Exception as exc:
                msg = f"Unexpected REST daily gap fill error for {clean_symbol} ({type(exc).__name__})"
                logger.warning(msg)
                gap_fill_errors.append(msg)

    trigger_series = series_by_res.get(payload.trigger_timeframe)
    if trigger_series is None or len(trigger_series.candles) < 30:
        if gap_fill_errors:
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Historical gap-fill failure left insufficient confirmed candles for "
                    f"{clean_symbol} {payload.trigger_timeframe}: {'; '.join(gap_fill_errors[:3])}"
                ),
            )
        raise HTTPException(
            status_code=422,
            detail=f"Insufficient historical confirmed candles for {clean_symbol} {payload.trigger_timeframe} to execute backtest",
        )
    if payload.train_ratio is not None and len(trigger_series.candles) < 60:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Out-of-sample train_ratio={payload.train_ratio} requires at least 60 completed trigger candles "
                f"(got {len(trigger_series.candles)}). Increase lookback_days or set train_ratio=null."
            ),
        )

    dataset = HistoricalDataset(
        symbol=clean_symbol,
        market_type=InstrumentKind.PERPETUAL,
        start_time=min(start_utc, trigger_series.candles[0].timestamp),
        end_time=max(now_utc, trigger_series.candles[-1].close_time),
        series_by_resolution=series_by_res,
        daily_candles=daily_candles,
    )
    bt_config = BacktestConfig(
        trigger_timeframe=payload.trigger_timeframe,
        initial_capital=payload.initial_capital,
        position_notional=payload.position_notional,
        fee_rate=payload.fee_rate,
        slippage_bps=payload.slippage_bps,
    )

    runner = _get_backtest_runner(request)
    try:
        # CPU-bound: runs in the backtest worker, never on the API event loop.
        result_obj, tt_res = await runner.run(
            dataset, bt_config, train_ratio=payload.train_ratio
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=f"Backtest worker unavailable ({exc})") from exc

    if gap_fill_errors:
        merged_issues = list(result_obj.data_validation.issues)
        for err in gap_fill_errors:
            if err not in merged_issues:
                merged_issues.append(err)
        result_obj = result_obj.model_copy(
            update={
                "data_validation": result_obj.data_validation.model_copy(
                    update={"issues": merged_issues}
                )
            }
        )

    run_key = f"bt-{clean_symbol}-{payload.trigger_timeframe}-{uuid.uuid4().hex[:10]}"
    if db is not None and db.enabled:
        db_status = await db.aensure_connected()
        if not db_status.connected:
            raise HTTPException(
                status_code=503,
                detail=f"PostgreSQL database is unavailable ({db_status.last_error or db_status.status})",
            )

        def _save() -> str:
            with db.session() as db_session:
                rec = BacktestRepository.persist_backtest_result(
                    db_session,
                    result_obj,
                    run_key=run_key,
                    train_test=tt_res,
                )
                return rec.id

        try:
            saved_id = await db.run_in_thread(_save)
        except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Database operation unavailable ({type(exc).__name__})",
            ) from exc
        return await get_backtest_run_detail(request, saved_id)

    m = result_obj.metrics
    return BacktestRunDetailResponse(
        id=run_key,
        run_key=run_key,
        symbol=clean_symbol,
        strategy_name="tradosphere_mtf_liquidity_sweep",
        strategy_version="1.0.0",
        backtest_config_hash=compute_config_hash(bt_config),
        trigger_timeframe=payload.trigger_timeframe,
        evaluation_start=result_obj.evaluation_start,
        evaluation_end=result_obj.evaluation_end,
        initial_capital=Decimal(str(m.initial_capital)),
        final_equity=Decimal(str(m.final_equity)),
        total_evaluations=m.total_evaluations,
        total_signals=m.total_signals,
        executed_trades=m.executed_trades,
        rejected_evaluations=m.rejected_evaluations,
        net_pnl=Decimal(str(m.net_pnl)),
        win_rate=Decimal(str(m.win_rate)) if m.win_rate is not None else None,
        profit_factor=Decimal(str(m.profit_factor)) if m.profit_factor is not None else None,
        max_drawdown=Decimal(str(m.max_drawdown)),
        average_realized_r=(
            Decimal(str(m.average_realized_r)) if m.average_realized_r is not None else None
        ),
        created_at=now_utc,
        backtest_config=bt_config.model_dump(mode="json"),
        dataset_metadata={
            "symbol": clean_symbol,
            "start_time": dataset.start_time.isoformat(),
            "end_time": dataset.end_time.isoformat(),
            "gap_fill_errors": gap_fill_errors,
        },
        validation_report=result_obj.data_validation.model_dump(mode="json"),
        metrics=m.model_dump(mode="json"),
        split_info=tt_res.split_info.model_dump(mode="json") if tt_res else None,
        overfitting_diagnostics=(
            tt_res.diagnostics.model_dump(mode="json") if tt_res else None
        ),
    )
