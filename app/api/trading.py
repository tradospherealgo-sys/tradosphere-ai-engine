"""FastAPI router for deterministic risk controls, virtual paper trading, alerts, and performance."""

from __future__ import annotations

from decimal import Decimal
import logging
import math
from typing import Annotated, Callable, Literal, TypeVar
import uuid

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.execution.fill_model import executable_reference_price
from app.alerts.service import (
    AlertCategory,
    AlertService,
    AlertSeverity,
    AlertStatus,
    SystemAlertItem,
)
from app.database.session import DatabaseManager, DatabaseUnavailableError
from app.exchange.schemas import DeltaProduct, DeltaTicker, InstrumentKind
from app.market_data.normalizer import SupportedResolution
from app.paper_trading.schemas import (
    ManualPaperOrderRequest,
    PaperAccountSummary,
    PaperExecutionOutcome,
    PaperFillItem,
    PaperOrderItem,
    PaperPositionItem,
    PaperTradingConfig,
    PerformanceSummaryResponse,
    RiskEventItem,
)
from app.paper_trading.service import PaperTradingService
from app.risk.schemas import RiskConfig
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService, StrategyMonitorStatus
from app.strategy.schemas import TradeSetup

logger = logging.getLogger(__name__)
router = APIRouter(tags=["paper-risk-alerts"])


def _get_db(request: Request) -> DatabaseManager | None:
    return getattr(request.app.state, "database_manager", None)


def _get_alert_service(request: Request) -> AlertService:
    existing = getattr(request.app.state, "alert_service", None)
    if existing is not None:
        return existing
    svc = AlertService(database_manager=_get_db(request))
    request.app.state.alert_service = svc
    return svc


def _get_paper_service(request: Request) -> PaperTradingService:
    existing = getattr(request.app.state, "paper_trading_service", None)
    if existing is not None:
        return existing
    svc = PaperTradingService(
        database_manager=_get_db(request),
        alert_service=_get_alert_service(request),
    )
    request.app.state.paper_trading_service = svc
    return svc


def _get_md_service(request: Request) -> MarketDataService | None:
    return getattr(request.app.state, "market_data_service", None)


_T = TypeVar("_T")


async def _run_trading_op(
    db: DatabaseManager | None, fn: Callable[[], _T]
) -> _T:
    """Execute sync paper/risk/alert op cleanly with sanitized HTTP 503 on DB outages."""
    try:
        if db is not None and db.enabled:
            status = await db.aensure_connected()
            if not status.connected:
                raise HTTPException(
                    status_code=503,
                    detail=f"PostgreSQL database is unavailable ({status.last_error or status.status})",
                )
            return await db.run_in_thread(fn)
        return fn()
    except HTTPException:
        raise
    except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database operation unavailable ({type(exc).__name__})",
        ) from exc


class RiskAndPaperConfigResponse(BaseModel):
    risk_config: RiskConfig
    paper_config: PaperTradingConfig


class UpdateRiskAndPaperConfigRequest(BaseModel):
    risk_config: RiskConfig | None = None
    paper_config: PaperTradingConfig | None = None


class ResetPaperAccountRequest(BaseModel):
    starting_balance: Annotated[
        Decimal | None, Field(default=None, gt=Decimal("0"), allow_inf_nan=False)
    ]

    @field_validator("starting_balance")
    @classmethod
    def _validate_finite_balance(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("starting_balance must be finite")
        return value


class ClosePositionRequest(BaseModel):
    exit_price: Annotated[
        Decimal | None, Field(default=None, gt=Decimal("0"), allow_inf_nan=False)
    ]
    reason: str = Field(default="MANUAL_CLOSE", min_length=1, max_length=64)

    @field_validator("exit_price")
    @classmethod
    def _validate_finite_exit(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("exit_price must be finite")
        return value

    @field_validator("reason")
    @classmethod
    def _validate_non_blank_reason(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("reason must be non-empty")
        return clean


class PaginatedPositionsResponse(BaseModel):
    items: list[PaperPositionItem]
    total: int
    limit: int
    offset: int


class PaginatedOrdersResponse(BaseModel):
    items: list[PaperOrderItem]
    total: int
    limit: int
    offset: int


class PaginatedFillsResponse(BaseModel):
    items: list[PaperFillItem]
    total: int
    limit: int
    offset: int


class PaginatedRiskEventsResponse(BaseModel):
    items: list[RiskEventItem]
    total: int
    limit: int
    offset: int


class PaginatedAlertsResponse(BaseModel):
    items: list[SystemAlertItem]
    total: int
    limit: int
    offset: int


@router.get("/paper/account", response_model=PaperAccountSummary)
async def get_paper_account(request: Request) -> PaperAccountSummary:
    svc = _get_paper_service(request)
    db = _get_db(request)
    return await _run_trading_op(db, svc.get_account_summary)


@router.post("/paper/account/reset", response_model=PaperAccountSummary)
async def reset_paper_account(
    request: Request,
    payload: ResetPaperAccountRequest,
) -> PaperAccountSummary:
    svc = _get_paper_service(request)
    db = _get_db(request)
    return await _run_trading_op(
        db, lambda: svc.reset_account(starting_balance=payload.starting_balance)
    )


@router.get("/paper/positions", response_model=PaginatedPositionsResponse)
async def list_paper_positions(
    request: Request,
    status: Literal["OPEN", "CLOSED"] | None = Query(default=None),
    symbol: str | None = Query(default=None, min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedPositionsResponse:
    clean_symbol: str | None = None
    if symbol is not None:
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise HTTPException(status_code=422, detail="symbol must be non-empty")
    svc = _get_paper_service(request)
    db = _get_db(request)
    items, total = await _run_trading_op(
        db,
        lambda: svc.list_positions(
            status=status, symbol=clean_symbol, limit=limit, offset=offset
        ),
    )
    return PaginatedPositionsResponse(items=items, total=total, limit=limit, offset=offset)


@router.post("/paper/positions/{position_id}/close", response_model=PaperPositionItem)
async def close_paper_position(
    request: Request,
    position_id: str,
    payload: ClosePositionRequest,
) -> PaperPositionItem:
    svc = _get_paper_service(request)
    db = _get_db(request)
    closed = await _run_trading_op(
        db,
        lambda: svc.close_position(
            position_id=position_id,
            exit_price=payload.exit_price,
            reason=payload.reason,
        ),
    )
    if closed is None:
        raise HTTPException(status_code=404, detail="Paper position not found")
    return closed


_ALLOWED_ORDER_STATUSES: frozenset[str] = frozenset(
    {"PENDING", "FILLED", "REJECTED", "CANCELLED"}
)


@router.get("/paper/orders", response_model=PaginatedOrdersResponse)
async def list_paper_orders(
    request: Request,
    symbol: str | None = Query(default=None, min_length=1, max_length=64),
    status: str | None = Query(default=None, min_length=1, max_length=24),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedOrdersResponse:
    clean_symbol: str | None = None
    if symbol is not None:
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise HTTPException(status_code=422, detail="symbol must be non-empty")
    clean_status: str | None = None
    if status is not None:
        clean_status = status.strip().upper()
        if not clean_status or clean_status not in _ALLOWED_ORDER_STATUSES:
            raise HTTPException(
                status_code=422,
                detail="status must be one of PENDING, FILLED, REJECTED, CANCELLED",
            )
    svc = _get_paper_service(request)
    db = _get_db(request)
    items, total = await _run_trading_op(
        db,
        lambda: svc.list_orders(
            symbol=clean_symbol, status=clean_status, limit=limit, offset=offset
        ),
    )
    return PaginatedOrdersResponse(items=items, total=total, limit=limit, offset=offset)


@router.post("/paper/orders", response_model=PaperExecutionOutcome)
async def submit_manual_paper_order(
    request: Request,
    payload: ManualPaperOrderRequest,
) -> PaperExecutionOutcome:
    """Execute a strictly simulated paper order after deterministic risk validation."""
    svc = _get_paper_service(request)
    md = _get_md_service(request)
    clean_sym = payload.symbol.strip()

    product: DeltaProduct | None = None
    ticker: DeltaTicker | None = None
    is_option = (
        payload.instrument_kind in {InstrumentKind.CALL_OPTION, InstrumentKind.PUT_OPTION}
        or clean_sym.startswith(("C-", "P-"))
    )
    if md is not None:
        product = md._eligible_products.get(clean_sym)
        if product is None or is_option:
            try:
                if product is None:
                    cached_fetch = getattr(md.rest_client, "get_products_cached", None)
                    all_prods = (
                        await cached_fetch()
                        if cached_fetch is not None
                        else await md.rest_client.get_all_products()
                    )
                    for p in all_prods:
                        if p.symbol == clean_sym:
                            product = p
                            break
                if is_option:
                    ticker = await md.rest_client.get_ticker(clean_sym)
            except Exception as exc:
                logger.warning(
                    "Optional product/ticker enrichment failed for %s (%s)",
                    clean_sym,
                    type(exc).__name__,
                )
                if product is None:
                    product = None

    # Shared fill model: perpetual paper entries are limit orders checked against the
    # live executable price. With market data enabled a missing price refuses the fill
    # instead of filling at the requested price.
    market_price: Decimal | None = None
    # Unknown instruments (product is None) fail closed inside the paper engine.
    if md is not None and not is_option and product is not None:
        try:
            live_ticker = await md.rest_client.get_ticker(clean_sym)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Live price for {clean_sym} unavailable; paper fill refused ({type(exc).__name__})",
            ) from exc
        quotes = live_ticker.quotes
        market_price = executable_reference_price(
            payload.direction,
            best_bid=quotes.best_bid if quotes is not None else None,
            best_ask=quotes.best_ask if quotes is not None else None,
            last_price=live_ticker.close if live_ticker.close is not None else live_ticker.mark_price,
        )
        if market_price is None:
            raise HTTPException(
                status_code=503,
                detail=f"Ticker for {clean_sym} has no usable price; paper fill refused",
            )

    targets = [
        {"label": f"tp_{idx + 1}", "price": str(price)}
        for idx, price in enumerate(payload.targets)
    ]
    explicit_key = payload.idempotency_key.strip() if payload.idempotency_key else ""
    idem_key = explicit_key or f"manual:{clean_sym}:{payload.direction}:{uuid.uuid4().hex[:16]}"
    fallback_kind = payload.instrument_kind or (
        InstrumentKind.CALL_OPTION
        if clean_sym.startswith("C-")
        else (
            InstrumentKind.PUT_OPTION
            if clean_sym.startswith("P-")
            else InstrumentKind.PERPETUAL
        )
    )

    db = _get_db(request)
    return await _run_trading_op(
        db,
        lambda: svc.execute_proposal(
            idempotency_key=idem_key,
            symbol=clean_sym,
            direction=payload.direction,
            entry_price=payload.entry_price,
            stop_loss=payload.stop_loss,
            targets=targets,
            product=product,
            ticker=ticker,
            requested_quantity=payload.requested_quantity,
            fallback_kind=fallback_kind,
            market_price=market_price,
        ),
    )


@router.get("/paper/fills", response_model=PaginatedFillsResponse)
async def list_paper_fills(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedFillsResponse:
    svc = _get_paper_service(request)
    db = _get_db(request)
    items, total = await _run_trading_op(
        db, lambda: svc.list_fills(limit=limit, offset=offset)
    )
    return PaginatedFillsResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/risk/config", response_model=RiskAndPaperConfigResponse)
async def get_risk_and_paper_config(request: Request) -> RiskAndPaperConfigResponse:
    svc = _get_paper_service(request)
    db = _get_db(request)
    r_cfg, p_cfg = await _run_trading_op(
        db, lambda: svc.get_configs(fail_on_db_outage=True)
    )
    return RiskAndPaperConfigResponse(risk_config=r_cfg, paper_config=p_cfg)


@router.put("/risk/config", response_model=RiskAndPaperConfigResponse)
async def update_risk_and_paper_config(
    request: Request,
    payload: UpdateRiskAndPaperConfigRequest,
) -> RiskAndPaperConfigResponse:
    svc = _get_paper_service(request)
    db = _get_db(request)
    r_cfg, p_cfg = await _run_trading_op(
        db,
        lambda: svc.update_configs(
            risk_config=payload.risk_config,
            paper_config=payload.paper_config,
        ),
    )
    return RiskAndPaperConfigResponse(risk_config=r_cfg, paper_config=p_cfg)


@router.get("/risk/events", response_model=PaginatedRiskEventsResponse)
async def list_risk_events(
    request: Request,
    symbol: str | None = Query(default=None, min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedRiskEventsResponse:
    clean_symbol: str | None = None
    if symbol is not None:
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise HTTPException(status_code=422, detail="symbol must be non-empty")
    svc = _get_paper_service(request)
    db = _get_db(request)
    items, total = await _run_trading_op(
        db, lambda: svc.list_risk_events(symbol=clean_symbol, limit=limit, offset=offset)
    )
    return PaginatedRiskEventsResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/performance/summary", response_model=PerformanceSummaryResponse)
async def get_performance_summary(
    request: Request,
    execution_mode: Literal["all", "paper", "backtest"] = Query(default="all"),
    symbol: str | None = Query(default=None, min_length=1, max_length=64),
) -> PerformanceSummaryResponse:
    clean_symbol: str | None = None
    if symbol is not None:
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise HTTPException(status_code=422, detail="symbol must be non-empty")
    svc = _get_paper_service(request)
    db = _get_db(request)
    return await _run_trading_op(
        db,
        lambda: svc.get_performance_summary(
            execution_mode=execution_mode, symbol=clean_symbol
        ),
    )


@router.get("/alerts", response_model=PaginatedAlertsResponse)
async def list_system_alerts(
    request: Request,
    status: AlertStatus | None = Query(default=None),
    category: AlertCategory | None = Query(default=None),
    severity: AlertSeverity | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedAlertsResponse:
    alerts = _get_alert_service(request)
    db = _get_db(request)
    items, total = await _run_trading_op(
        db,
        lambda: alerts.list_alerts(
            status=status, category=category, severity=severity, limit=limit, offset=offset
        ),
    )
    return PaginatedAlertsResponse(items=items, total=total, limit=limit, offset=offset)


@router.post("/alerts/{alert_id}/acknowledge", response_model=SystemAlertItem)
async def acknowledge_system_alert(
    request: Request,
    alert_id: str,
) -> SystemAlertItem:
    alerts = _get_alert_service(request)
    db = _get_db(request)
    item = await _run_trading_op(db, lambda: alerts.acknowledge_alert(alert_id))
    if item is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    return item


@router.post("/alerts/{alert_id}/resolve", response_model=SystemAlertItem)
async def resolve_system_alert(
    request: Request,
    alert_id: str,
) -> SystemAlertItem:
    alerts = _get_alert_service(request)
    db = _get_db(request)
    item = await _run_trading_op(db, lambda: alerts.resolve_alert_by_id(alert_id))
    if item is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    return item


class EvaluateMonitoringRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=64)
    trigger_timeframe: SupportedResolution = "15m"
    force: bool = True

    @field_validator("symbol")
    @classmethod
    def _validate_non_blank_symbol(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("symbol must be non-empty")
        return clean


class EvaluateMonitoringResponse(BaseModel):
    setup: TradeSetup | None
    evaluated: bool


@router.get("/monitoring/status", response_model=StrategyMonitorStatus)
async def get_monitoring_status(request: Request) -> StrategyMonitorStatus:
    monitor: StrategyMonitorService | None = getattr(
        request.app.state, "strategy_monitor", None
    )
    if monitor is None:
        return StrategyMonitorStatus(enabled=False, is_running=False)
    db = _get_db(request)
    if db is not None and db.enabled:
        await db.aensure_connected()
        return await db.run_in_thread(monitor.get_status)
    return monitor.get_status()


@router.post("/monitoring/evaluate", response_model=EvaluateMonitoringResponse)
async def trigger_monitoring_evaluation(
    request: Request,
    payload: EvaluateMonitoringRequest,
) -> EvaluateMonitoringResponse:
    monitor: StrategyMonitorService | None = getattr(
        request.app.state, "strategy_monitor", None
    )
    if monitor is None:
        raise HTTPException(status_code=503, detail="Strategy monitor not initialized")
    setup = await monitor.evaluate_once(
        symbol=payload.symbol,
        resolution=payload.trigger_timeframe,
        force=payload.force,
    )
    return EvaluateMonitoringResponse(setup=setup, evaluated=setup is not None)
