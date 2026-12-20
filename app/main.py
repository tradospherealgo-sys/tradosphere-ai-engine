"""FastAPI application factory, lifecycle management, security headers, and health endpoints."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
import hmac
import logging
import math
import os
import signal
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.alerts.notifier import AlertNotifier
from app.core.watchdog import HealthWatchdog
from app.core.health import ReadinessReport, evaluate_readiness
from app.backtesting.runner import BacktestRunner
from app.alerts.service import AlertService
from app.api.ai_options import router as ai_options_router
from app.api.intelligence import router as intelligence_router
from app.api.market_data import router as market_data_router
from app.api.persistence import router as persistence_router
from app.api.trading import router as trading_router
from app.config import Settings, get_settings
from app.core.api_token import resolve_local_api_token
from app.core.logging import configure_logging
from app.core.security import (
    BoundedRateLimiter,
    build_allowed_origins,
    classify_rate_limit_rule,
    is_allowed_host_header,
    is_allowed_request_origin,
    is_loopback_host,
    verify_local_api_token,
)
from app.core.telemetry import (
    ProcessResourceSample,
    SoakSummaryResponse,
    SystemTelemetryService,
)
from app.database.session import DatabaseManager
from app.derivatives.options_analytics import OptionsAnalyticsService
from app.exchange.delta_market_feed import DeltaMarketFeedClient
from app.intelligence.live_order_flow import LiveOrderFlowService
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService


def create_app(
    *,
    settings: Settings | None = None,
    market_data_service: MarketDataService | None = None,
    database_manager: DatabaseManager | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(
        level=resolved_settings.log_level,
        log_dir=resolved_settings.log_dir,
        enable_file=resolved_settings.app_env != "test",
    )

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        db_mgr = database_manager or getattr(fastapi_app.state, "database_manager", None)
        service = market_data_service or getattr(
            fastapi_app.state, "market_data_service", None
        )
        if db_mgr is None and service is not None:
            db_mgr = service.database_manager
        if db_mgr is None and resolved_settings.database_enabled:
            db_mgr = DatabaseManager.from_settings(resolved_settings)

        if db_mgr is not None and db_mgr.enabled:
            await db_mgr.aconnect()

        notifier = AlertNotifier(
            webhook_url=(
                resolved_settings.alert_webhook_url.get_secret_value()
                if resolved_settings.alert_webhook_url is not None
                else None
            ),
            telegram_bot_token=(
                resolved_settings.alert_telegram_bot_token.get_secret_value()
                if resolved_settings.alert_telegram_bot_token is not None
                else None
            ),
            telegram_chat_id=resolved_settings.alert_telegram_chat_id,
            min_severity=resolved_settings.alert_notify_min_severity,
            cooldown_seconds=resolved_settings.alert_notify_cooldown_seconds,
        )
        alert_svc = getattr(fastapi_app.state, "alert_service", None) or AlertService(
            database_manager=db_mgr, notifier=notifier
        )
        if getattr(alert_svc, "notifier", None) is None:
            alert_svc.notifier = notifier
        paper_cfg = PaperTradingConfig(
            starting_balance=Decimal(
                str(resolved_settings.paper_trading_starting_balance)
            ),
            auto_execute_signals=resolved_settings.paper_trading_auto_execute,
        )
        paper_svc = getattr(
            fastapi_app.state, "paper_trading_service", None
        ) or PaperTradingService(
            database_manager=db_mgr,
            alert_service=alert_svc,
            paper_config=paper_cfg,
        )

        if service is None:
            service = MarketDataService(
                settings=resolved_settings,
                database_manager=db_mgr,
                alert_service=alert_svc,
            )
        else:
            if db_mgr is not None and service.database_manager is None:
                service.database_manager = db_mgr
            if service.alert_service is None:
                service.alert_service = alert_svc

        options_svc = getattr(
            fastapi_app.state, "options_service", None
        ) or OptionsAnalyticsService(
            settings=resolved_settings,
            market_data_service=service,
        )
        monitor_svc = getattr(
            fastapi_app.state, "strategy_monitor", None
        ) or StrategyMonitorService(
            market_data_service=service,
            paper_trading_service=paper_svc,
            alert_service=alert_svc,
            options_service=options_svc,
            database_manager=db_mgr,
            enabled=resolved_settings.strategy_monitor_enabled,
            poll_interval_seconds=resolved_settings.strategy_monitor_poll_seconds,
        )
        if service.strategy_monitor is None:
            service.strategy_monitor = monitor_svc

        telemetry_svc = SystemTelemetryService(
            settings=resolved_settings,
            database_manager=db_mgr,
            market_data_service=service,
            paper_trading_service=paper_svc,
            strategy_monitor=monitor_svc,
        )

        if resolved_settings.intelligence_annotation_enabled and monitor_svc.intelligence_annotator is None:
            from app.intelligence.annotation import IntelligenceAnnotator

            monitor_svc.intelligence_annotator = IntelligenceAnnotator(
                lambda: service.stream_manager,
                lambda: getattr(fastapi_app.state, "live_order_flow_service", None),
            )

        fastapi_app.state.settings = resolved_settings
        backtest_runner = getattr(fastapi_app.state, "backtest_runner", None) or BacktestRunner(
            kind=resolved_settings.backtest_executor
        )
        fastapi_app.state.backtest_runner = backtest_runner
        fastapi_app.state.database_manager = service.database_manager or db_mgr
        fastapi_app.state.alert_service = alert_svc
        fastapi_app.state.paper_trading_service = paper_svc
        fastapi_app.state.options_service = options_svc
        fastapi_app.state.strategy_monitor = monitor_svc
        fastapi_app.state.market_data_service = service
        fastapi_app.state.telemetry_service = telemetry_svc

        async def _evaluate_for_watchdog() -> ReadinessReport:
            mgr = getattr(fastapi_app.state, "database_manager", None)
            if mgr is not None and mgr.enabled:
                try:
                    await mgr.aensure_connected(min_probe_interval_seconds=5.0)
                except Exception:
                    pass
            return evaluate_readiness(fastapi_app.state, resolved_settings)

        watchdog = HealthWatchdog(
            evaluate=_evaluate_for_watchdog,
            alert_service=alert_svc,
            interval_seconds=resolved_settings.health_watchdog_interval_seconds,
        )
        fastapi_app.state.health_watchdog = watchdog
        fastapi_app.state.alert_notifier = alert_svc.notifier

        await service.start()
        if resolved_settings.market_data_enabled and resolved_settings.app_env != "test":
            telemetry_svc.start()
        if resolved_settings.health_watchdog_enabled and resolved_settings.app_env != "test":
            watchdog.start()

        # Task 25A: live Delta India order-flow feed. Enabled when the real
        # market-data feed is enabled and we are not in test/CI. The feed
        # subscribes only to PUBLIC channels (all_trades, l2_orderbook).
        live_feed_client: DeltaMarketFeedClient | None = None
        live_of_svc: LiveOrderFlowService | None = None
        live_symbols = [
            s.strip() for s in resolved_settings.live_order_flow_symbols.split(",") if s.strip()
        ]
        live_enabled = (
            resolved_settings.market_data_enabled
            and resolved_settings.app_env != "test"
            and resolved_settings.live_order_flow_enabled
            and bool(live_symbols)
        )
        if live_enabled:
            live_feed_client = DeltaMarketFeedClient(symbols=live_symbols)
            live_of_svc = LiveOrderFlowService(live_feed_client)
            live_feed_client.start()
            live_of_svc.start()
            fastapi_app.state.delta_market_feed = live_feed_client
            fastapi_app.state.live_order_flow_service = live_of_svc
        else:
            fastapi_app.state.delta_market_feed = None
            fastapi_app.state.live_order_flow_service = None
        try:
            yield
        finally:
            if live_of_svc is not None:
                await live_of_svc.aclose()
            if live_feed_client is not None:
                await live_feed_client.aclose()
            await watchdog.stop()
            if alert_svc.notifier is not None:
                await asyncio.to_thread(alert_svc.notifier.close)
            backtest_runner.shutdown()
            await telemetry_svc.stop()
            await options_svc.aclose()
            await service.stop()
            if db_mgr is not None and database_manager is None:
                await db_mgr.aclose()

    application = FastAPI(
        title=resolved_settings.app_name,
        description=resolved_settings.app_description,
        version=resolved_settings.app_version,
        debug=resolved_settings.debug,
        lifespan=lifespan,
    )

    allowed_origins = build_allowed_origins(
        resolved_settings.cors_allowed_origins, resolved_settings.port
    )
    rate_limiter = BoundedRateLimiter(
        max_buckets=resolved_settings.rate_limit_max_buckets
    )
    expected_token = resolve_local_api_token(resolved_settings)
    supervisor_token = os.environ.get("TRADOSPHERE_SUPERVISOR_TOKEN") or None
    require_token_on_reads = not is_loopback_host(resolved_settings.host)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Accept",
            "Authorization",
            "X-Tradosphere-Token",
        ],
    )

    def _apply_security_headers(response: Response) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @application.middleware("http")
    async def _security_boundary(request: Request, call_next) -> Response:
        if not is_allowed_host_header(request):
            return _apply_security_headers(
                JSONResponse(
                    status_code=403,
                    content={"detail": "Host header not permitted for local API"},
                )
            )
        if not is_allowed_request_origin(request, allowed_origins):
            return _apply_security_headers(
                JSONResponse(
                    status_code=403,
                    content={"detail": "Request origin is not permitted"},
                )
            )
        if request.url.path != "/internal/shutdown" and not verify_local_api_token(
            request,
            expected_token,
            require_on_reads=require_token_on_reads,
        ):
            return _apply_security_headers(
                JSONResponse(
                    status_code=401,
                    content={
                        "detail": "Authentication required: missing or invalid local API token"
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )
            )
        if resolved_settings.rate_limit_enabled:
            rule = classify_rate_limit_rule(
                method=request.method,
                path=request.url.path,
                ai_limit=resolved_settings.rate_limit_ai_per_minute,
                backtest_limit=resolved_settings.rate_limit_backtest_per_minute,
                options_limit=resolved_settings.rate_limit_options_per_minute,
                mutations_limit=resolved_settings.rate_limit_mutations_per_minute,
            )
            if rule is not None:
                client_key = (
                    request.client.host if request.client is not None else "loopback"
                )
                decision = rate_limiter.check(client_key=client_key, rule=rule)
                if not decision.allowed:
                    return _apply_security_headers(
                        JSONResponse(
                            status_code=429,
                            content={
                                "detail": "Inbound rate limit exceeded; please retry shortly"
                            },
                            headers={"Retry-After": str(decision.retry_after_seconds)},
                        )
                    )
        response = await call_next(request)
        return _apply_security_headers(response)

    @application.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        def _sanitize(val: Any) -> Any:
            if isinstance(val, (float, Decimal)) and not math.isfinite(val):
                return str(val)
            if isinstance(val, dict):
                return {k: _sanitize(v) for k, v in val.items()}
            if isinstance(val, (list, tuple)):
                return [_sanitize(v) for v in val]
            if isinstance(val, BaseException):
                return str(val)
            return val

        return JSONResponse(
            status_code=422,
            content={"detail": _sanitize(exc.errors())},
        )

    application.include_router(market_data_router)
    application.include_router(persistence_router)
    application.include_router(ai_options_router)
    application.include_router(trading_router)
    application.include_router(intelligence_router)
    application.state.settings = resolved_settings
    application.state.rate_limiter = rate_limiter

    @application.get("/")
    def home() -> dict[str, str]:
        return {"status": "online", "project": resolved_settings.app_name}

    async def _readiness(request: Request) -> ReadinessReport:
        db_mgr = getattr(request.app.state, "database_manager", None)
        if db_mgr is not None and db_mgr.enabled:
            try:
                await db_mgr.aensure_connected(min_probe_interval_seconds=5.0)
            except Exception:  # status is read back below; a probe error is a failure
                pass
        return evaluate_readiness(request.app.state, resolved_settings)

    @application.get("/health/live")
    def health_live() -> dict[str, str]:
        """Liveness only: the process and event loop respond."""
        return {"status": "alive"}

    @application.post("/internal/shutdown", status_code=202, include_in_schema=False)
    async def internal_shutdown(request: Request) -> JSONResponse:
        """Graceful stop requested by scripts/supervisor.py (per-run token, loopback only).

        Console signals cannot reach a windowless child on Windows, so the supervisor
        asks over HTTP; the app then raises SIGINT in its own process, which uvicorn
        handles exactly like Ctrl+C (lifespan shutdown runs, workers stop cleanly).
        """
        provided = request.headers.get("x-supervisor-token") or ""
        client_host = request.client.host if request.client is not None else ""
        if (
            supervisor_token is None
            or not hmac.compare_digest(provided, supervisor_token)
            or not is_loopback_host(client_host)
        ):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        logging.getLogger(__name__).info("Graceful shutdown requested by supervisor")
        asyncio.get_running_loop().call_later(0.2, signal.raise_signal, signal.SIGINT)
        return JSONResponse(status_code=202, content={"status": "stopping"})

    @application.get("/health/ready", response_model=ReadinessReport)
    async def health_ready(request: Request) -> JSONResponse:
        """Readiness: 200 only when every enabled essential dependency works, else 503."""
        report = await _readiness(request)
        return JSONResponse(
            status_code=200 if report.ready else 503,
            content=report.model_dump(mode="json"),
        )

    @application.get("/health", response_model=ReadinessReport)
    async def health(request: Request) -> ReadinessReport:
        """Overall status (healthy / degraded / unhealthy) with per-dependency checks.

        Always HTTP 200 so dashboards can show *why* the service is degraded; use
        /health/ready for an HTTP-status readiness gate and /health/live for liveness.
        """
        return await _readiness(request)

    @application.get("/health/system", response_model=ProcessResourceSample)
    def system_resources(request: Request) -> ProcessResourceSample:
        telemetry: SystemTelemetryService | None = getattr(
            request.app.state, "telemetry_service", None
        )
        if telemetry is None:
            telemetry = SystemTelemetryService(settings=resolved_settings)
            request.app.state.telemetry_service = telemetry
        return telemetry.sample_process_resources()

    @application.get("/monitoring/soak", response_model=SoakSummaryResponse)
    def soak_summary(request: Request) -> SoakSummaryResponse:
        telemetry: SystemTelemetryService | None = getattr(
            request.app.state, "telemetry_service", None
        )
        if telemetry is None:
            telemetry = SystemTelemetryService(settings=resolved_settings)
            request.app.state.telemetry_service = telemetry
        return telemetry.get_soak_summary()

    return application


settings = get_settings()
app = create_app(settings=settings)
