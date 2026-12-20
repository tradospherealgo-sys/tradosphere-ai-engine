"""Managed FastAPI market-data service coordinating Delta REST, WS, and stream state."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
import logging
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from app.core.log_throttle import LogThrottle
from app.alerts.service import AlertService
from app.config import Settings
from app.database.repositories import (
    MarketDataRepository,
    StrategyRepository,
)
from app.database.session import DatabaseManager
from app.exchange.delta_rest import DeltaRestClient, DeltaRestError
from app.exchange.delta_ws import (
    DeltaPublicWsClient,
    DeltaWsClosedError,
    DeltaWsError,
    WsAckEvent,
    WsCandleEvent,
    WsReconnectedEvent,
)
from app.exchange.schemas import DeltaProduct, InstrumentKind
from app.market_data.candle_stream import CandleStreamManager
from app.market_data.daily import (
    normalize_daily_candles,
    previous_completed_utc_day_start,
    select_completed_daily_candles,
)
from app.market_data.normalizer import (
    CandleNormalizationError,
    NormalizedCandle,
    NormalizedCandleSeries,
    NormalizedWsCandle,
    RESOLUTION_SECONDS,
    SupportedResolution,
)
from app.strategy import (
    DailyCandle,
    REQUIRED_EMA_TIMEFRAMES,
    StrategyConfig,
    TradeSetup,
    derive_strategy_warmup_bars,
    evaluate_trade_setup,
)

if TYPE_CHECKING:
    from app.services.strategy_monitor import StrategyMonitorService

logger = logging.getLogger(__name__)


class ApiLivenessStatus(BaseModel):
    """Independent FastAPI process liveness indicator."""

    status: Literal["healthy"] = "healthy"


class ExchangeConnectivityStatus(BaseModel):
    """REST discovery and periodic backfill connectivity health."""

    status: Literal["connected", "degraded", "disconnected", "disabled", "not_started"]
    rest_discovery_ok: bool | None = None
    last_discovery_at: datetime | None = None
    last_discovery_error: str | None = None
    last_backfill_at: datetime | None = None
    last_backfill_ok: bool | None = None
    last_backfill_error: str | None = None
    discovered_total_products: int = 0
    eligible_perpetual_count: int = 0
    subscribed_symbols: list[str] = []
    subscribed_resolutions: list[str] = []


class WebSocketTransportStatus(BaseModel):
    """WebSocket transport connection and subscription state."""

    status: Literal["connected", "reconnecting", "stopped", "error", "disabled"]
    is_connected: bool = False
    is_running: bool = False
    reconnect_count: int = 0
    desired_subscriptions: dict[str, list[str]] = {}
    acknowledged_subscriptions: dict[str, list[str]] = {}
    last_pong_at_monotonic: float | None = None
    last_candle_at_monotonic: float | None = None
    last_ack_at: datetime | None = None
    last_error: str | None = None


class FeedStreamHealth(BaseModel):
    """Per-(symbol, resolution) feed liveness and stream buffer counters."""

    symbol: str
    resolution: SupportedResolution
    subscribed_at_monotonic: float | None = None
    last_candle_at_monotonic: float | None = None
    is_quiet: bool = False
    is_stale: bool = False
    buffered_candles: int = 0
    confirmed_candles: int = 0
    provisional_candles: int = 0
    duplicate_updates: int = 0
    out_of_order_updates: int = 0
    evicted_unconfirmed: int = 0
    evicted_missing: int = 0
    warmup_required: int = 0
    warmup_progress_pct: float = 0.0
    warmup_ready: bool = False
    data_quality_ready: bool = False
    data_quality_reasons: list[str] = []


class CandleIntegrityStreamSummary(BaseModel):
    """Unresolved confirmation and missing-interval timestamps for one stream."""

    symbol: str
    resolution: SupportedResolution
    pending_confirmation: list[datetime] = []
    missing_timestamps: list[datetime] = []


class CandleIntegrityStatus(BaseModel):
    """Aggregated pending confirmations and missing candle intervals."""

    total_pending_confirmation: int = 0
    total_missing_intervals: int = 0
    streams: list[CandleIntegrityStreamSummary] = []


class DailyDataHealthStatus(BaseModel):
    """Status of completed UTC 00:00Z daily session retrieval and caching."""

    status: Literal["ready", "degraded", "missing", "disabled", "not_started"] = "not_started"
    expected_completed_session_date: date | None = None
    last_refresh_at: datetime | None = None
    last_error: str | None = None
    symbols_ready: list[str] = []
    missing_sessions: dict[str, list[datetime]] = {}


class PersistenceHealthStatus(BaseModel):
    """Observability into database persistence without exposing secrets."""

    enabled: bool = False
    connected: bool = False
    status: Literal["disabled", "connected", "unavailable", "not_initialized", "degraded"] = "disabled"
    last_write_at: datetime | None = None
    last_write_ok: bool | None = None
    last_error: str | None = None
    successful_writes: int = 0
    failed_writes: int = 0
    queue_depth: int = 0
    queue_capacity: int = 512
    dropped_events: int = 0
    coalesced_updates: int = 0
    skipped_unchanged: int = 0
    total_batches: int = 0
    last_batch_size: int = 0
    last_flush_latency_ms: float | None = None
    max_flush_latency_ms: float = 0.0


class WorkerHealthStatus(BaseModel):
    """Liveness and error supervision status for managed background loops."""

    ws_consumer_running: bool = False
    ws_persist_worker_running: bool = False
    backfill_worker_running: bool = False
    daily_worker_running: bool = False
    strategy_monitor_running: bool = False
    backfill_worker_error: str | None = None
    daily_worker_error: str | None = None
    ws_consumer_error: str | None = None
    ws_persist_worker_error: str | None = None
    strategy_monitor_error: str | None = None
    worker_restarts: dict[str, int] = {}


class MarketDataHealthStatus(BaseModel):
    """Structured market-data service health with separated subsystems."""

    api_liveness: ApiLivenessStatus
    exchange_connectivity: ExchangeConnectivityStatus
    websocket_transport: WebSocketTransportStatus
    feed_statuses: list[FeedStreamHealth] = []
    candle_integrity: CandleIntegrityStatus
    daily_data: DailyDataHealthStatus = DailyDataHealthStatus()
    persistence: PersistenceHealthStatus = PersistenceHealthStatus()
    workers: WorkerHealthStatus = WorkerHealthStatus()
    warmup_ready: bool = False
    warmup_target_bars: int = 0


def select_eligible_perpetuals(
    products: list[DeltaProduct],
    *,
    configured_symbols: list[str],
    max_subscriptions: int,
) -> list[DeltaProduct]:
    """Filter unfiltered product catalogue locally for eligible liquid perpetuals."""
    by_symbol: dict[str, DeltaProduct] = {}
    for product in products:
        if (
            product.instrument_kind == InstrumentKind.PERPETUAL
            and product.is_tradable
            and product.symbol not in by_symbol
        ):
            by_symbol[product.symbol] = product

    selected: list[DeltaProduct] = []
    for sym in configured_symbols:
        candidate = by_symbol.get(sym)
        if candidate is not None:
            selected.append(candidate)
            if len(selected) >= max_subscriptions:
                break
    return selected


class MarketDataService:
    """Lifecycle-managed service for Delta REST discovery, WS streaming, and backfill."""

    def __init__(
        self,
        *,
        settings: Settings,
        rest_client: DeltaRestClient | None = None,
        ws_client: DeltaPublicWsClient | None = None,
        stream_manager: CandleStreamManager | None = None,
        database_manager: DatabaseManager | None = None,
        alert_service: AlertService | None = None,
        strategy_monitor: StrategyMonitorService | None = None,
        strategy_config: StrategyConfig | None = None,
        utc_now_fn: Callable[[], datetime] | None = None,
        discovery_retry_interval_seconds: float = 15.0,
    ) -> None:
        self.settings = settings
        self._strategy_config = strategy_config or StrategyConfig()
        self._warmup_minimum_bars = derive_strategy_warmup_bars(
            self._strategy_config, include_swing_buffer=False
        )
        self._warmup_target_bars = derive_strategy_warmup_bars(
            self._strategy_config, include_swing_buffer=True
        )
        self._utc_now = utc_now_fn or (lambda: datetime.now(timezone.utc))
        self._alerts_known_clear: set[str] = set()
        self._discovery_retry_interval_seconds = max(0.01, discovery_retry_interval_seconds)
        self.alert_service = alert_service
        self.strategy_monitor = strategy_monitor

        self._owns_database_manager = database_manager is None and settings.database_enabled
        self.database_manager = database_manager or (
            DatabaseManager.from_settings(settings) if settings.database_enabled else None
        )

        self._owns_rest_client = rest_client is None
        self.rest_client = rest_client or DeltaRestClient(
            base_url=settings.delta_rest_base_url,
            timeout=settings.delta_rest_timeout_seconds,
        )
        self._owns_ws_client = ws_client is None
        self.ws_client = ws_client or DeltaPublicWsClient(
            url=settings.delta_ws_url,
            heartbeat_interval=settings.ws_heartbeat_interval_seconds,
            pong_timeout=settings.ws_pong_timeout_seconds,
            stale_feed_timeout=settings.ws_stale_feed_timeout_seconds,
            initial_feed_grace_period=settings.ws_initial_grace_period_seconds,
            quiet_symbols=settings.ws_quiet_symbols,
            max_reconnect_attempts=settings.ws_max_reconnect_attempts,
            max_queue_size=settings.ws_max_queue_size,
        )
        self.stream_manager = stream_manager or CandleStreamManager(
            rest_client=self.rest_client,
            max_candles_per_stream=settings.market_data_max_candles_per_stream,
        )

        self._lifecycle_lock = asyncio.Lock()
        self._backfill_lock = asyncio.Lock()
        self._daily_lock = asyncio.Lock()
        self._started = False
        self._stopping = False
        self._consumer_task: asyncio.Task[None] | None = None
        self._persist_task: asyncio.Task[None] | None = None
        self._backfill_task: asyncio.Task[None] | None = None
        self._daily_refresh_task: asyncio.Task[None] | None = None
        self._strategy_monitor_task: asyncio.Task[None] | None = None
        self._discovery_task: asyncio.Task[None] | None = None
        self._backfill_wake_event = asyncio.Event()
        self._persist_wake_event = asyncio.Event()
        self._persist_flush_lock = asyncio.Lock()

        # Bounded provisional WS candle persistence coalescer & unchanged-candle dedup cache
        self._pending_ws_candles: OrderedDict[
            tuple[str, str, datetime], tuple[NormalizedCandle, int | None]
        ] = OrderedDict()
        self._last_persisted_ws_ohlcv: OrderedDict[
            tuple[str, str, datetime], tuple[float, float, float, float, float]
        ] = OrderedDict()
        self._ws_persist_dropped: int = 0
        self._ws_persist_coalesced: int = 0
        self._ws_persist_skipped_unchanged: int = 0
        self._ws_persist_total_batches: int = 0
        self._ws_persist_last_batch_size: int = 0
        self._ws_persist_last_latency_ms: float | None = None
        self._ws_persist_max_latency_ms: float = 0.0

        self._rest_discovery_ok: bool | None = None
        self._last_discovery_at: datetime | None = None
        self._last_discovery_error: str | None = None
        self._discovered_total_products: int = 0
        self._eligible_perpetual_count: int = 0
        self._subscribed_symbols: list[str] = []
        self._subscribed_resolutions: list[SupportedResolution] = []
        self._eligible_products: dict[str, DeltaProduct] = {}

        self._last_backfill_at: datetime | None = None
        self._last_backfill_ok: bool | None = None
        self._last_backfill_error: str | None = None
        self._last_ws_ack_at: datetime | None = None
        self._ws_last_error: str | None = None

        self._daily_candles: dict[str, dict[datetime, DailyCandle]] = {}
        self._daily_missing: dict[str, list[datetime]] = {}
        self._daily_last_completed_date: dict[str, date] = {}
        self._last_daily_refresh_at: datetime | None = None
        self._last_daily_error: str | None = None

        self._last_db_write_at: datetime | None = None
        self._last_db_write_ok: bool | None = None
        self._db_log_throttle = LogThrottle(60.0)
        self._last_db_error: str | None = None
        self._db_successful_writes: int = 0
        self._db_failed_writes: int = 0
        self._db_sync_needed: bool = False
        self._backfill_worker_error: str | None = None
        self._daily_worker_error: str | None = None
        self._ws_consumer_error: str | None = None
        self._ws_persist_worker_error: str | None = None
        self._strategy_monitor_error: str | None = None
        self._worker_restarts: dict[str, int] = {
            "rest_discovery": 0,
            "ws_consumer": 0,
            "ws_persistence": 0,
            "backfill": 0,
            "daily_refresh": 0,
            "strategy_monitor": 0,
        }

    @property
    def subscribed_symbols(self) -> list[str]:
        """Return currently discovered & subscribed instrument symbols."""
        return list(self._subscribed_symbols)

    @property
    def subscribed_resolutions(self) -> list[SupportedResolution]:
        """Return active candlestick resolutions."""
        return list(self._subscribed_resolutions)

    async def _fetch_perpetual_catalogue(self, *, force_refresh: bool = False) -> list[DeltaProduct]:
        """Live perpetuals only (3 pages instead of the full ~15-page catalogue), cached.

        Falls back to the unfiltered catalogue if the filtered request fails, and to
        ``get_all_products`` for clients without the cache (test doubles).
        """
        cached = getattr(self.rest_client, "get_products_cached", None)
        if cached is None:
            return await self.rest_client.get_all_products()
        try:
            return await cached(
                contract_types=("perpetual_futures",), states=("live",), force_refresh=force_refresh
            )
        except DeltaRestError as exc:
            # Only a rejected filter (4xx schema error) falls back to the full catalogue;
            # outages (5xx, timeouts) propagate so discovery enters its retry loop.
            status = getattr(exc, "status_code", None)
            if not isinstance(status, int) or not 400 <= status < 500 or status == 429:
                raise
            logger.warning("Filtered product discovery rejected (HTTP %s); using full catalogue", status)
            return await cached(force_refresh=force_refresh)

    async def _discover_and_activate_locked(self, *, force_refresh: bool = False) -> bool:
        """Fetch products, hydrate confirmed history, subscribe WS, and start workers."""
        all_products = await self._fetch_perpetual_catalogue(force_refresh=force_refresh)
        self._last_discovery_at = self._utc_now()
        self._discovered_total_products = len(all_products)
        eligible = select_eligible_perpetuals(
            all_products,
            configured_symbols=self.settings.market_data_symbols,
            max_subscriptions=self.settings.market_data_max_subscriptions,
        )
        self._eligible_perpetual_count = len(eligible)
        self._last_discovery_error = None
        self._subscribed_symbols = [p.symbol for p in eligible]
        self._subscribed_resolutions = list(self.settings.market_data_resolutions)
        self._eligible_products = {p.symbol: p for p in eligible}

        if not self._subscribed_symbols:
            self._rest_discovery_ok = False
            self._last_discovery_error = (
                "No eligible perpetual symbols matched configured allowlist"
            )
            logger.warning(
                "No eligible perpetual symbols matched configured allowlist=%s",
                self.settings.market_data_symbols,
            )
            return False

        self.stream_manager.ensure_streams(
            self._subscribed_symbols, self._subscribed_resolutions
        )
        await self._persist_instruments(list(self._eligible_products.values()))
        hydrated = await self._hydrate_confirmed_from_db()
        if self.settings.market_data_daily_enabled:
            await self.refresh_daily_candles()
        if hydrated == 0 or self._needs_startup_backfill():
            await self._run_reconnect_backfill()

        await self.ws_client.subscribe_candles(
            self._subscribed_symbols,
            self._subscribed_resolutions,
        )
        self.ws_client.start()
        if (
            self.database_manager is not None
            and self.database_manager.enabled
            and (self._persist_task is None or self._persist_task.done())
        ):
            self._persist_task = asyncio.create_task(
                self._supervise_worker("ws_persistence", self._ws_persist_loop),
                name="market-data-ws-persistence",
            )
        if self._consumer_task is None or self._consumer_task.done():
            self._consumer_task = asyncio.create_task(
                self._supervise_worker("ws_consumer", self._consume_ws_events),
                name="market-data-ws-consumer",
            )
        if self._backfill_task is None or self._backfill_task.done():
            self._backfill_task = asyncio.create_task(
                self._supervise_worker("backfill", self._periodic_backfill_loop),
                name="market-data-rest-backfill",
            )
        if self.settings.market_data_daily_enabled and (
            self._daily_refresh_task is None or self._daily_refresh_task.done()
        ):
            self._daily_refresh_task = asyncio.create_task(
                self._supervise_worker("daily_refresh", self._periodic_daily_refresh_loop),
                name="market-data-daily-refresh",
            )
        if (
            self.strategy_monitor is not None
            and self.strategy_monitor.enabled
            and (self._strategy_monitor_task is None or self._strategy_monitor_task.done())
        ):
            self._strategy_monitor_task = asyncio.create_task(
                self._supervise_worker("strategy_monitor", self.strategy_monitor.run_loop),
                name="strategy-monitor-worker",
            )
        self._rest_discovery_ok = True
        self._last_discovery_error = None
        logger.info(
            "MarketDataService started for symbols=%s resolutions=%s",
            self._subscribed_symbols,
            self._subscribed_resolutions,
        )
        return True

    async def _discovery_retry_loop(self) -> None:
        """Bounded retry loop recovering market-data workers after startup REST outage."""
        attempt = 0
        while not self._stopping and self._rest_discovery_ok is not True:
            factor = min(8, 2 ** min(attempt, 3))
            delay = min(120.0, self._discovery_retry_interval_seconds * factor)
            await asyncio.sleep(delay)
            if self._stopping:
                break
            attempt += 1
            try:
                activated = False
                async with self._lifecycle_lock:
                    if self._stopping or self._rest_discovery_ok is True:
                        break
                    activated = await self._discover_and_activate_locked(force_refresh=True)
                if activated:
                    await self._resolve_alert_safe("worker:rest_discovery")
                    break
                logger.warning(
                    "REST discovery retry #%d yielded no eligible instruments; continuing retries",
                    attempt,
                )
            except DeltaRestError as exc:
                self._last_discovery_at = self._utc_now()
                self._rest_discovery_ok = False
                self._last_discovery_error = f"{type(exc).__name__}: {exc}"
                logger.warning("REST discovery retry #%d failed: %s", attempt, self._last_discovery_error)

    async def start(self) -> None:
        """Discover eligible instruments, subscribe over WebSocket, and start workers."""
        async with self._lifecycle_lock:
            if self._started:
                return
            self._stopping = False

            if self.database_manager is not None and self.database_manager.enabled:
                await self.database_manager.aconnect()

            if not self.settings.market_data_enabled:
                self._started = True
                logger.info("MarketDataService disabled via settings")
                return

            try:
                activated = await self._discover_and_activate_locked()
            except DeltaRestError as exc:
                self._last_discovery_at = self._utc_now()
                self._rest_discovery_ok = False
                self._last_discovery_error = f"{type(exc).__name__}: {exc}"
                self._subscribed_symbols = []
                self._subscribed_resolutions = []
                self._started = True
                logger.warning(
                    "MarketDataService starting in degraded state; REST discovery failed: %s",
                    self._last_discovery_error,
                )
                if self._discovery_task is None or self._discovery_task.done():
                    self._discovery_task = asyncio.create_task(
                        self._supervise_worker("rest_discovery", self._discovery_retry_loop),
                        name="market-data-rest-discovery",
                    )
                return
            except Exception as exc:
                await self._cleanup_locked()
                raise RuntimeError(
                    f"Unexpected MarketDataService startup failure: {type(exc).__name__}"
                ) from exc

            if not activated:
                self._started = True
                logger.warning(
                    "MarketDataService starting in degraded state; empty eligible discovery will retry"
                )
                if self._discovery_task is None or self._discovery_task.done():
                    self._discovery_task = asyncio.create_task(
                        self._supervise_worker("rest_discovery", self._discovery_retry_loop),
                        name="market-data-rest-discovery",
                    )
                return

            self._started = True

    async def _cleanup_locked(self) -> None:
        self._stopping = True
        self._backfill_wake_event.set()
        self._persist_wake_event.set()
        producer_tasks = [
            t
            for t in (
                self._discovery_task,
                self._strategy_monitor_task,
                self._daily_refresh_task,
                self._backfill_task,
                self._consumer_task,
            )
            if t is not None
        ]
        persist_task = self._persist_task
        self._discovery_task = None
        self._strategy_monitor_task = None
        self._daily_refresh_task = None
        self._backfill_task = None
        self._consumer_task = None
        self._persist_task = None
        for task in producer_tasks:
            if not task.done():
                task.cancel()
        if producer_tasks:
            await asyncio.gather(*producer_tasks, return_exceptions=True)

        if persist_task is not None:
            if not persist_task.done():
                persist_task.cancel()
            await asyncio.gather(persist_task, return_exceptions=True)

        if self._pending_ws_candles and self.database_manager is not None and self.database_manager.enabled:
            try:
                await asyncio.wait_for(self.flush_pending_persistence(), timeout=5.0)
            except Exception as exc:
                logger.warning("Pending WS persistence shutdown flush skipped (%s)", type(exc).__name__)

        await self.ws_client.aclose()
        if self._owns_rest_client:
            await self.rest_client.aclose()
        if self.database_manager is not None and self._owns_database_manager:
            await self.database_manager.aclose()
        self._started = False

    async def stop(self) -> None:
        """Cleanly cancel background tasks and close managed exchange clients."""
        async with self._lifecycle_lock:
            await self._cleanup_locked()
            logger.info("MarketDataService stopped cleanly")

    async def _raise_alert_safe(self, **kwargs: Any) -> None:
        if self.alert_service is None:
            return
        key = str(kwargs.get("alert_key", "")).strip()[:128]
        self._alerts_known_clear.discard(key)
        if self.database_manager is not None and self.database_manager.enabled:
            await self.database_manager.run_in_thread(
                lambda: self.alert_service.raise_alert(**kwargs)  # type: ignore[union-attr]
            )
        else:
            self.alert_service.raise_alert(**kwargs)

    async def _resolve_alert_safe(self, alert_key: str) -> None:
        if self.alert_service is None:
            return
        # Called on every accepted WebSocket tick: once an alert is known to be clear,
        # skip the database round-trip until this service raises it again. The first
        # call after start still resolves any alert left active by a previous run.
        key = alert_key.strip()[:128]
        if key in self._alerts_known_clear:
            return
        if self.database_manager is not None and self.database_manager.enabled:
            await self.database_manager.run_in_thread(
                lambda: self.alert_service.resolve_alert(alert_key)  # type: ignore[union-attr]
            )
        else:
            self.alert_service.resolve_alert(alert_key)
        self._alerts_known_clear.add(key)

    async def _supervise_worker(
        self,
        worker_name: str,
        worker_fn: Callable[[], Awaitable[None]],
    ) -> None:
        """Supervise a background worker, restarting with bounded backoff on failure."""
        backoff_schedule = (1.0, 2.0, 5.0, 15.0, 30.0)
        attempt = 0
        while not self._stopping:
            try:
                await worker_fn()
                if attempt > 0:
                    await self._resolve_alert_safe(f"worker:{worker_name}")
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                if worker_name == "ws_consumer":
                    self._ws_consumer_error = err_msg
                elif worker_name == "ws_persistence":
                    self._ws_persist_worker_error = err_msg
                elif worker_name == "backfill":
                    self._backfill_worker_error = err_msg
                elif worker_name == "daily_refresh":
                    self._daily_worker_error = err_msg
                elif worker_name == "strategy_monitor":
                    self._strategy_monitor_error = err_msg
                self._worker_restarts[worker_name] = (
                    self._worker_restarts.get(worker_name, 0) + 1
                )
                logger.exception(
                    "Supervised worker %s crashed (restart #%d): %s",
                    worker_name,
                    self._worker_restarts[worker_name],
                    err_msg,
                )
                await self._raise_alert_safe(
                    alert_key=f"worker:{worker_name}",
                    category="WORKER",
                    severity="ERROR",
                    title=f"Worker {worker_name} crashed and is restarting",
                    message=err_msg,
                    metadata={"restarts": self._worker_restarts[worker_name]},
                )
                delay = backoff_schedule[min(attempt, len(backoff_schedule) - 1)]
                attempt += 1
                await asyncio.sleep(delay)

    async def _consume_ws_events(self) -> None:
        try:
            if (
                not self._stopping
                and not self.ws_client.is_running
                and not getattr(self.ws_client, "is_closed", False)
            ):
                self.ws_client.start()

            while not self._stopping:
                try:
                    event = await self.ws_client.next_event()
                except DeltaWsClosedError:
                    if self._stopping or getattr(self.ws_client, "is_closed", False):
                        break
                    self._ws_last_error = "DeltaWsClosedError: stream closed unexpectedly"
                    await self._raise_alert_safe(
                        alert_key="websocket:transport",
                        category="WEBSOCKET",
                        severity="ERROR",
                        title="WebSocket stream closed unexpectedly",
                        message=self._ws_last_error,
                    )
                    raise
                except DeltaWsError as exc:
                    self._ws_last_error = f"{type(exc).__name__}: {exc}"
                    logger.error("WebSocket consumer recoverable error: %s", self._ws_last_error)
                    await self._raise_alert_safe(
                        alert_key="websocket:transport",
                        category="WEBSOCKET",
                        severity="ERROR",
                        title="WebSocket transport error",
                        message=self._ws_last_error,
                    )
                    raise

                if isinstance(event, WsCandleEvent):
                    ingest_res = self.stream_manager.ingest_ws_candle(event.candle)
                    if ingest_res.status == "accepted":
                        self._enqueue_ws_candle(event.candle)
                    else:
                        self._ws_persist_skipped_unchanged += 1
                    self._ws_consumer_error = None
                    await self._resolve_alert_safe("worker:ws_consumer")
                    if ingest_res.boundary_advanced or ingest_res.gap_timestamps:
                        self._backfill_wake_event.set()
                elif isinstance(event, WsAckEvent):
                    self._last_ws_ack_at = self._utc_now()
                    self._ws_last_error = None
                    self._ws_consumer_error = None
                    await self._resolve_alert_safe("websocket:transport")
                    await self._resolve_alert_safe("worker:ws_consumer")
                elif isinstance(event, WsReconnectedEvent):
                    logger.info(
                        "WebSocket reconnected (attempt=%d); running gap backfill",
                        event.attempt,
                    )
                    await self._resolve_alert_safe("websocket:transport")
                    await self._run_reconnect_backfill()
        except asyncio.CancelledError:
            raise

    async def _run_db_write(self, fn: Callable[[], object]) -> bool:
        if self.database_manager is None or not self.database_manager.enabled:
            return False
        try:
            status = await self.database_manager.aensure_connected()
            if not status.connected:
                raise RuntimeError(f"Database unavailable ({status.last_error or status.status})")
            await self.database_manager.run_in_thread(fn)
            self._last_db_write_at = self._utc_now()
            if self._last_db_write_ok is False:
                logger.info("Database persistence recovered")
                self._db_log_throttle.reset("db_write_failed")
            self._last_db_write_ok = True
            self._last_db_error = None
            self._db_successful_writes += 1
            await self._resolve_alert_safe("database:write")
            return True
        except (SQLAlchemyError, RuntimeError) as exc:
            self._last_db_write_at = self._utc_now()
            self._last_db_write_ok = False
            self._last_db_error = type(exc).__name__
            self._db_failed_writes += 1
            self._db_sync_needed = True
            emit, suppressed = self._db_log_throttle.allow("db_write_failed")
            if emit:
                logger.warning(
                    "Database persistence failed (%s); %d repeats suppressed; recovery sync queued",
                    self._last_db_error, suppressed,
                )
            await self._raise_alert_safe(
                alert_key="database:write",
                category="DATABASE",
                severity="ERROR",
                title="PostgreSQL persistence write failed",
                message=f"Database write error ({self._last_db_error}); recovery sync queued",
            )
            return False

    async def _hydrate_confirmed_from_db(self) -> int:
        """Hydrate bounded in-memory stream buffers from persisted confirmed candles on startup."""
        if (
            self.database_manager is None
            or not self.database_manager.enabled
            or not (await self.database_manager.aensure_connected()).connected
            or not self._subscribed_symbols
        ):
            return 0

        limit = self.settings.market_data_max_candles_per_stream
        symbols = list(self._subscribed_symbols)
        resolutions = list(self._subscribed_resolutions)

        def _load() -> list[tuple[str, SupportedResolution, list[NormalizedCandle]]]:
            assert self.database_manager is not None
            loaded: list[tuple[str, SupportedResolution, list[NormalizedCandle]]] = []
            with self.database_manager.session() as db_session:
                for sym in symbols:
                    for res in resolutions:
                        rows, _ = MarketDataRepository.get_candles(
                            db_session,
                            symbol=sym,
                            resolution=res,
                            include_provisional=False,
                            limit=limit,
                            offset=0,
                            newest_first=True,
                        )
                        candles = [
                            NormalizedCandle(
                                symbol=sym,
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
                        ]
                        if candles:
                            loaded.append((sym, res, candles))
            return loaded

        try:
            batches = await self.database_manager.run_in_thread(_load)
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.warning("Startup DB candle hydration failed (%s)", type(exc).__name__)
            return 0

        total = 0
        for sym, res, candles in batches:
            total += self.stream_manager.hydrate_confirmed_candles(sym, res, candles)
        return total

    def _required_confirmed_bars(self, res: SupportedResolution) -> int:
        """Warm-up bars plus one higher-timeframe span (see backfill_after_reconnect)."""
        if not self._subscribed_resolutions:
            return self._warmup_target_bars
        max_interval = max(RESOLUTION_SECONDS[r] for r in self._subscribed_resolutions)
        return self._warmup_target_bars + -(-max_interval // RESOLUTION_SECONDS[res])

    def _needs_startup_backfill(self) -> bool:
        now_s = int(self._utc_now().timestamp())
        for sym in self._subscribed_symbols:
            for res in self._subscribed_resolutions:
                if self.stream_manager.get_missing_timestamps(sym, res):
                    return True
                confirmed = self.stream_manager.get_confirmed_candles(sym, res)
                if not confirmed or len(confirmed) < self._required_confirmed_bars(res):
                    return True
                latest_close_s = int(confirmed[-1].close_time.timestamp())
                if now_s - latest_close_s >= RESOLUTION_SECONDS[res]:
                    return True
        return False

    def _has_hydrated_gap(self) -> bool:
        return self._needs_startup_backfill()

    async def _sync_confirmed_streams_to_db(self) -> None:
        """Flush buffered confirmed candles to PostgreSQL after a transient DB outage."""
        if (
            not self._db_sync_needed
            or self.database_manager is None
            or not self.database_manager.enabled
        ):
            return

        status = await self.database_manager.aping()
        if not status.connected:
            return

        payloads: list[tuple[str, SupportedResolution, list[NormalizedCandle]]] = []
        for sym in self._subscribed_symbols:
            for res in self._subscribed_resolutions:
                confirmed = self.stream_manager.get_confirmed_candles(sym, res)
                if confirmed:
                    payloads.append((sym, res, confirmed))

        if not payloads:
            self._db_sync_needed = False
            return

        def _flush() -> None:
            assert self.database_manager is not None
            with self.database_manager.session() as db_session:
                for sym, res, candles in payloads:
                    MarketDataRepository.upsert_candles(
                        db_session,
                        symbol=sym,
                        resolution=res,
                        candles=candles,
                        source="recovery_sync",
                    )

        await self._run_db_write(_flush)
        if self._last_db_write_ok is True:
            self._db_sync_needed = False

    async def _persist_instruments(self, products: list[DeltaProduct]) -> None:
        if not products or self.database_manager is None or not self.database_manager.enabled:
            return

        def _op() -> None:
            assert self.database_manager is not None
            with self.database_manager.session() as db_session:
                for p in products:
                    MarketDataRepository.upsert_instrument(
                        db_session,
                        symbol=p.symbol,
                        instrument_kind=p.instrument_kind,
                        product=p,
                    )

        await self._run_db_write(_op)

    def _enqueue_ws_candle(self, ws_candle: NormalizedWsCandle) -> bool:
        """Buffer a provisional WS candle in bounded coalescing memory instead of per-tick DB writes."""
        if self.database_manager is None or not self.database_manager.enabled:
            return False

        key = (ws_candle.symbol, ws_candle.resolution, ws_candle.timestamp)
        ohlcv = (
            ws_candle.open,
            ws_candle.high,
            ws_candle.low,
            ws_candle.close,
            ws_candle.volume,
        )
        provisional = NormalizedCandle(
            symbol=ws_candle.symbol,
            resolution=ws_candle.resolution,
            timestamp=ws_candle.timestamp,
            close_time=ws_candle.close_time,
            open=ws_candle.open,
            high=ws_candle.high,
            low=ws_candle.low,
            close=ws_candle.close,
            volume=ws_candle.volume,
            is_complete=False,
            is_future=False,
        )

        existing_pending = self._pending_ws_candles.get(key)
        if existing_pending is not None:
            prev_c, _ = existing_pending
            if (prev_c.open, prev_c.high, prev_c.low, prev_c.close, prev_c.volume) == ohlcv:
                self._ws_persist_skipped_unchanged += 1
                return False
            self._pending_ws_candles[key] = (provisional, ws_candle.update_timestamp_us)
            self._pending_ws_candles.move_to_end(key)
            self._ws_persist_coalesced += 1
            return True

        if self._last_persisted_ws_ohlcv.get(key) == ohlcv:
            self._ws_persist_skipped_unchanged += 1
            return False

        max_q = max(1, self.settings.market_data_ws_persist_queue_size)
        if len(self._pending_ws_candles) >= max_q:
            # Explicit backpressure: evict oldest provisional update; finalized candles bypass this queue.
            self._pending_ws_candles.popitem(last=False)
            self._ws_persist_dropped += 1
            if self._ws_persist_dropped == 1 or self._ws_persist_dropped % 50 == 0:
                logger.warning(
                    "Provisional WS persistence queue full (cap=%d); dropped oldest update (total_dropped=%d)",
                    max_q,
                    self._ws_persist_dropped,
                )

        self._pending_ws_candles[key] = (provisional, ws_candle.update_timestamp_us)
        if len(self._pending_ws_candles) >= self.settings.market_data_ws_persist_batch_size:
            self._persist_wake_event.set()
        return True

    async def flush_pending_persistence(self, *, max_batches: int | None = None) -> int:
        """Flush buffered provisional WS candles to PostgreSQL in bounded batches."""
        if self.database_manager is None or not self.database_manager.enabled:
            self._pending_ws_candles.clear()
            return 0

        flushed_total = 0
        batch_limit = max(1, self.settings.market_data_ws_persist_batch_size)
        max_cache_keys = max(128, self.settings.market_data_max_subscriptions * 16)

        async with self._persist_flush_lock:
            batches_done = 0
            while self._pending_ws_candles and (max_batches is None or batches_done < max_batches):
                batch_entries: list[tuple[tuple[str, str, datetime], tuple[NormalizedCandle, int | None]]] = []
                while self._pending_ws_candles and len(batch_entries) < batch_limit:
                    k, v = self._pending_ws_candles.popitem(last=False)
                    batch_entries.append((k, v))

                if not batch_entries:
                    break

                # Sort deterministically by timestamp within batch without blocking ingestion order
                payload = sorted(
                    (v for _, v in batch_entries),
                    key=lambda item: (item[0].timestamp, item[0].symbol, item[0].resolution),
                )

                def _op() -> None:
                    assert self.database_manager is not None
                    with self.database_manager.session() as db_session:
                        MarketDataRepository.upsert_ws_candle_batch(
                            db_session,
                            payload,
                            source="delta_ws",
                        )

                t0 = time.monotonic()
                ok = await self._run_db_write(_op)
                latency_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
                self._ws_persist_last_latency_ms = round(latency_ms, 3)
                if latency_ms > self._ws_persist_max_latency_ms:
                    self._ws_persist_max_latency_ms = round(latency_ms, 3)

                if ok:
                    self._ws_persist_total_batches += 1
                    self._ws_persist_last_batch_size = len(batch_entries)
                    flushed_total += len(batch_entries)
                    for key, (candle, _) in batch_entries:
                        self._last_persisted_ws_ohlcv[key] = (
                            candle.open,
                            candle.high,
                            candle.low,
                            candle.close,
                            candle.volume,
                        )
                        self._last_persisted_ws_ohlcv.move_to_end(key)
                    while len(self._last_persisted_ws_ohlcv) > max_cache_keys:
                        self._last_persisted_ws_ohlcv.popitem(last=False)
                else:
                    # Re-queue failed batch items safely up to queue cap, preserving any newer ticks.
                    max_q = max(1, self.settings.market_data_ws_persist_queue_size)
                    for key, val in reversed(batch_entries):
                        if key in self._pending_ws_candles:
                            continue
                        if len(self._pending_ws_candles) >= max_q:
                            self._ws_persist_dropped += 1
                            continue
                        self._pending_ws_candles[key] = val
                        self._pending_ws_candles.move_to_end(key, last=False)
                    break

                batches_done += 1

        return flushed_total

    async def _ws_persist_loop(self) -> None:
        """Supervised periodic batch-flusher for provisional WS candle persistence."""
        try:
            while not self._stopping:
                self._persist_wake_event.clear()
                try:
                    await asyncio.wait_for(
                        self._persist_wake_event.wait(),
                        timeout=self.settings.market_data_ws_persist_flush_interval_seconds,
                    )
                except asyncio.TimeoutError:
                    pass
                if self._stopping:
                    break
                if self._pending_ws_candles:
                    await self.flush_pending_persistence()
                    self._ws_persist_worker_error = None
        except asyncio.CancelledError:
            raise

    async def _persist_confirmed_candles(
        self,
        *,
        symbol: str,
        resolution: SupportedResolution,
        candles: list[NormalizedCandle],
        source: str = "delta_rest",
    ) -> None:
        if not candles:
            return
        if self.database_manager is not None and self.database_manager.enabled:
            def _op() -> None:
                assert self.database_manager is not None
                with self.database_manager.session() as db_session:
                    MarketDataRepository.upsert_candles(
                        db_session,
                        symbol=symbol,
                        resolution=resolution,
                        candles=candles,
                        source=source,
                    )

            await self._run_db_write(_op)

        if self.strategy_monitor is not None:
            self.strategy_monitor.notify_confirmed_candles(
                symbol=symbol, resolution=resolution, candles=candles
            )

    async def _persist_daily_candles(
        self, symbol: str, candles: list[DailyCandle]
    ) -> None:
        if not candles or self.database_manager is None or not self.database_manager.enabled:
            return

        def _op() -> None:
            assert self.database_manager is not None
            with self.database_manager.session() as db_session:
                MarketDataRepository.upsert_daily_candles(
                    db_session,
                    symbol=symbol,
                    candles=candles,
                    source="delta_rest",
                )

        await self._run_db_write(_op)

    async def _run_reconnect_backfill(self) -> None:
        async with self._backfill_lock:
            await self._run_reconnect_backfill_locked(as_of=self._utc_now())

    async def _run_reconnect_backfill_locked(self, *, as_of: datetime | None = None) -> None:
        now_utc = as_of or self._utc_now()
        try:
            recovered_by_stream = await self.stream_manager.backfill_after_reconnect(
                lookback_intervals=5,
                min_warmup_bars=self._warmup_target_bars,
                max_backfill_intervals=max(
                    200, self.settings.market_data_max_candles_per_stream
                ),
                as_of=now_utc,
            )
            if isinstance(recovered_by_stream, dict):
                for sym in self._subscribed_symbols:
                    for res in self._subscribed_resolutions:
                        confirmed = recovered_by_stream.get((sym, res), [])
                        if confirmed:
                            await self._persist_confirmed_candles(
                                symbol=sym,
                                resolution=res,
                                candles=confirmed,
                                source="backfill",
                            )
            else:
                for sym in self._subscribed_symbols:
                    for res in self._subscribed_resolutions:
                        confirmed = self.stream_manager.get_confirmed_candles(sym, res)
                        if confirmed:
                            await self._persist_confirmed_candles(
                                symbol=sym,
                                resolution=res,
                                candles=confirmed,
                                source="backfill",
                            )
            self._last_backfill_at = self._utc_now()
            self._last_backfill_ok = True
            self._last_backfill_error = None
        except (DeltaRestError, CandleNormalizationError) as exc:
            self._last_backfill_at = self._utc_now()
            self._last_backfill_ok = False
            self._last_backfill_error = f"{type(exc).__name__}: {exc}"
            logger.warning("Reconnect REST backfill failed: %s", self._last_backfill_error)

    async def confirm_pending_intervals(
        self,
        *,
        as_of: datetime | None = None,
        max_candles_per_request: int = 1500,
        max_backfill_intervals: int | None = None,
    ) -> None:
        """Confirm elapsed pending or missing candle intervals via REST backfill."""
        effective_max = (
            max_backfill_intervals
            if max_backfill_intervals is not None
            else max(200, self.settings.market_data_max_candles_per_stream)
        )
        async with self._backfill_lock:
            await self._confirm_pending_intervals_locked(
                as_of=as_of,
                max_candles_per_request=max_candles_per_request,
                max_backfill_intervals=effective_max,
            )

    async def _confirm_pending_intervals_locked(
        self,
        *,
        as_of: datetime | None = None,
        max_candles_per_request: int = 1500,
        max_backfill_intervals: int = 200,
    ) -> None:
        await self._sync_confirmed_streams_to_db()
        now_utc = as_of or self._utc_now()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            now_utc = now_utc.astimezone(timezone.utc)
        now_s = int(now_utc.timestamp())

        needs_warmup_or_retry = self._last_backfill_ok is False or any(
            len(self.stream_manager.get_confirmed_candles(sym, res)) < self._required_confirmed_bars(res)
            for sym in self._subscribed_symbols
            for res in self._subscribed_resolutions
        )
        if needs_warmup_or_retry and self._subscribed_symbols:
            await self._run_reconnect_backfill_locked(as_of=now_utc)

        had_error = False
        last_error_msg: str | None = None
        ran_any = False

        for sym in self._subscribed_symbols:
            for res in self._subscribed_resolutions:
                interval_s = RESOLUTION_SECONDS[res]
                unresolved = set(
                    self.stream_manager.get_pending_confirmation(sym, res)
                ) | set(self.stream_manager.get_missing_timestamps(sym, res))

                elapsed = [
                    ts
                    for ts in unresolved
                    if int(ts.timestamp()) + interval_s <= now_s
                ]
                if not elapsed:
                    continue

                ran_any = True
                earliest_s = int(min(elapsed).timestamp())
                latest_s = int(max(elapsed).timestamp())
                earliest_allowed_s = now_s - (interval_s * max_backfill_intervals)
                if earliest_s < earliest_allowed_s:
                    earliest_s = (earliest_allowed_s // interval_s) * interval_s

                chunk_start_s = earliest_s
                try:
                    while chunk_start_s <= latest_s:
                        chunk_end_s = min(
                            latest_s,
                            chunk_start_s + (max_candles_per_request - 1) * interval_s,
                        )
                        confirmed = await self.stream_manager.backfill_and_confirm(
                            symbol=sym,
                            resolution=res,
                            start=chunk_start_s,
                            end=chunk_end_s,
                            as_of=now_utc,
                        )
                        await self._persist_confirmed_candles(
                            symbol=sym,
                            resolution=res,
                            candles=confirmed,
                            source="backfill",
                        )
                        chunk_start_s = chunk_end_s + interval_s
                except (DeltaRestError, CandleNormalizationError) as exc:
                    had_error = True
                    last_error_msg = f"{type(exc).__name__}: {exc}"
                    logger.warning(
                        "Periodic REST confirmation failed for %s %s: %s",
                        sym,
                        res,
                        last_error_msg,
                    )

        if ran_any:
            self._last_backfill_at = now_utc
            self._last_backfill_ok = not had_error
            self._last_backfill_error = last_error_msg

    async def refresh_daily_candles(
        self,
        *,
        as_of: datetime | None = None,
        force: bool = False,
    ) -> None:
        """Retrieve and persist completed UTC 00:00Z daily candles after rollover."""
        if not self.settings.market_data_daily_enabled or not self._subscribed_symbols:
            return
        async with self._daily_lock:
            now_utc = as_of or self._utc_now()
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            else:
                now_utc = now_utc.astimezone(timezone.utc)

            expected_prev_day = previous_completed_utc_day_start(now_utc)
            expected_prev_date = expected_prev_day.date()
            lookback_start = expected_prev_day - timedelta(
                days=max(0, self.settings.market_data_daily_lookback_days - 1)
            )
            current_day_start = expected_prev_day + timedelta(days=1)

            errors: list[str] = []
            for sym in self._subscribed_symbols:
                if (
                    not force
                    and self._daily_last_completed_date.get(sym) == expected_prev_date
                ):
                    continue
                try:
                    raw = await self.rest_client.get_historical_candles(
                        symbol=sym,
                        resolution="1d",
                        start=lookback_start,
                        end=expected_prev_day,
                    )
                    normalized, missing = normalize_daily_candles(
                        raw,
                        symbol=sym,
                        as_of=now_utc,
                        expected_start=lookback_start,
                        expected_end=expected_prev_day,
                        allow_future_candles=False,
                    )
                    completed = [
                        d
                        for d in normalized
                        if d.is_complete
                        and not d.is_future
                        and d.timestamp < current_day_start
                    ]
                    cache = self._daily_candles.setdefault(sym, {})
                    for d in completed:
                        cache[d.timestamp] = d
                    # Bound in-memory daily cache to most recent 60 completed sessions
                    if len(cache) > 60:
                        for old_key in sorted(cache)[:-60]:
                            cache.pop(old_key, None)

                    self._daily_missing[sym] = list(missing)
                    if expected_prev_day in cache:
                        self._daily_last_completed_date[sym] = expected_prev_date

                    await self._persist_daily_candles(sym, completed)
                except (DeltaRestError, CandleNormalizationError, ValueError) as exc:
                    err = f"{sym}: {type(exc).__name__}: {exc}"
                    errors.append(err)
                    logger.warning("Daily 1d refresh failed for %s", err)

            self._last_daily_refresh_at = now_utc
            self._last_daily_error = "; ".join(errors) if errors else None

    async def _periodic_daily_refresh_loop(self) -> None:
        try:
            while not self._stopping:
                await asyncio.sleep(self.settings.market_data_daily_refresh_interval_seconds)
                if self._stopping:
                    break
                try:
                    await self.refresh_daily_candles()
                    self._daily_worker_error = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._daily_worker_error = f"{type(exc).__name__}: {exc}"
                    logger.warning(
                        "Daily refresh loop recovered from unexpected error: %s",
                        self._daily_worker_error,
                    )
        except asyncio.CancelledError:
            raise

    async def get_completed_daily_candles(
        self,
        symbol: str,
        *,
        as_of: datetime | None = None,
    ) -> list[DailyCandle]:
        """Return strictly completed UTC daily session candles for strategy evaluation."""
        clean_symbol = symbol.strip()
        now_utc = as_of or self._utc_now()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            now_utc = now_utc.astimezone(timezone.utc)

        cached = list(self._daily_candles.get(clean_symbol, {}).values())
        if not cached and self.database_manager is not None and self.database_manager.enabled:
            def _load() -> list[DailyCandle]:
                assert self.database_manager is not None
                with self.database_manager.session() as db_session:
                    return MarketDataRepository.get_daily_candles(
                        db_session, symbol=clean_symbol
                    )

            try:
                cached = await self.database_manager.run_in_thread(_load)
            except (SQLAlchemyError, RuntimeError) as exc:
                logger.warning("Failed reading daily candles from DB (%s)", type(exc).__name__)
                cached = []

        return select_completed_daily_candles(cached, as_of=now_utc)

    async def evaluate_strategy(
        self,
        symbol: str,
        *,
        evaluation_time: datetime | None = None,
        trigger_timeframe: SupportedResolution = "15m",
        config: StrategyConfig | None = None,
        persist_evaluation: bool = True,
    ) -> TradeSetup:
        """Evaluate strategy using buffered confirmed candles and completed 1d sessions."""
        clean_symbol = symbol.strip()
        eval_utc = evaluation_time or self._utc_now()
        if eval_utc.tzinfo is None:
            eval_utc = eval_utc.replace(tzinfo=timezone.utc)
        else:
            eval_utc = eval_utc.astimezone(timezone.utc)

        series_by_res: dict[SupportedResolution, NormalizedCandleSeries] = {}
        for res in REQUIRED_EMA_TIMEFRAMES:
            confirmed = self.stream_manager.get_confirmed_candles(clean_symbol, res)
            missing = list(self.stream_manager.get_missing_timestamps(clean_symbol, res))
            if (
                len(confirmed) < self._warmup_minimum_bars
                and self.database_manager is not None
                and self.database_manager.enabled
                and (await self.database_manager.aensure_connected()).connected
            ):
                db_candles = await self._load_confirmed_from_db(
                    clean_symbol, res, as_of=eval_utc
                )
                if db_candles:
                    merged: dict[datetime, NormalizedCandle] = {
                        c.timestamp: c for c in db_candles
                    }
                    for c in confirmed:
                        merged[c.timestamp] = c
                    confirmed = [merged[ts] for ts in sorted(merged)]
            series_by_res[res] = NormalizedCandleSeries(
                symbol=clean_symbol,
                resolution=res,
                candles=confirmed,
                missing_timestamps=missing,
            )

        daily_candles = await self.get_completed_daily_candles(
            clean_symbol, as_of=eval_utc
        )
        product = self._eligible_products.get(clean_symbol)
        market_type = (
            product.instrument_kind if product is not None else InstrumentKind.PERPETUAL
        )
        is_tradable = product.is_tradable if product is not None else True
        cfg = config or StrategyConfig()

        setup = evaluate_trade_setup(
            instrument=clean_symbol,
            market_type=market_type,
            series_by_resolution=series_by_res,
            daily_candles=daily_candles,
            evaluation_time=eval_utc,
            trigger_timeframe=trigger_timeframe,
            config=cfg,
            is_tradable=is_tradable,
        )

        if (
            persist_evaluation
            and self.database_manager is not None
            and self.database_manager.enabled
        ):
            def _save() -> None:
                assert self.database_manager is not None
                with self.database_manager.session() as db_session:
                    StrategyRepository.record_evaluation(
                        db_session,
                        setup,
                        strategy_config=cfg,
                    )

            await self._run_db_write(_save)

        return setup

    async def _load_confirmed_from_db(
        self,
        symbol: str,
        resolution: SupportedResolution,
        *,
        as_of: datetime,
    ) -> list[NormalizedCandle]:
        if self.database_manager is None or not self.database_manager.enabled:
            return []

        limit = self.settings.market_data_max_candles_per_stream

        def _query() -> list[NormalizedCandle]:
            assert self.database_manager is not None
            with self.database_manager.session() as db_session:
                rows, _ = MarketDataRepository.get_candles(
                    db_session,
                    symbol=symbol,
                    resolution=resolution,
                    end=as_of,
                    include_provisional=False,
                    limit=limit,
                    offset=0,
                    newest_first=True,
                )
                return [
                    NormalizedCandle(
                        symbol=symbol,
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
                    for r in reversed(rows)
                    if r.is_complete and not r.is_future
                ]

        try:
            return await self.database_manager.run_in_thread(_query)
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.warning("Fallback DB candle query failed (%s)", type(exc).__name__)
            return []

    def _compute_daily_status(self) -> DailyDataHealthStatus:
        if not self.settings.market_data_enabled or not self.settings.market_data_daily_enabled:
            return DailyDataHealthStatus(status="disabled")
        if self._last_daily_refresh_at is None:
            return DailyDataHealthStatus(status="not_started")

        prev_day_start = previous_completed_utc_day_start(self._utc_now())
        prev_date = prev_day_start.date()
        ready_syms = sorted(
            sym
            for sym in self._subscribed_symbols
            if prev_day_start in self._daily_candles.get(sym, {})
        )
        missing_map = {
            sym: list(ts_list)
            for sym, ts_list in self._daily_missing.items()
            if ts_list
        }

        if self._last_daily_error is not None:
            status: Literal["ready", "degraded", "missing", "disabled", "not_started"] = "degraded"
        elif self._subscribed_symbols and len(ready_syms) < len(self._subscribed_symbols):
            status = "missing"
        else:
            status = "ready"

        return DailyDataHealthStatus(
            status=status,
            expected_completed_session_date=prev_date,
            last_refresh_at=self._last_daily_refresh_at,
            last_error=self._last_daily_error,
            symbols_ready=ready_syms,
            missing_sessions=missing_map,
        )

    def _compute_persistence_status(self) -> PersistenceHealthStatus:
        if self.database_manager is None or not self.database_manager.enabled:
            return PersistenceHealthStatus(enabled=False, connected=False, status="disabled")

        db_stat = self.database_manager.ensure_connected()
        status: Literal[
            "disabled", "connected", "unavailable", "not_initialized", "degraded"
        ] = db_stat.status
        if db_stat.connected and self._last_db_write_ok is False:
            status = "degraded"
        return PersistenceHealthStatus(
            enabled=True,
            connected=db_stat.connected,
            status=status,
            last_write_at=self._last_db_write_at,
            last_write_ok=self._last_db_write_ok,
            last_error=self._last_db_error or db_stat.last_error,
            successful_writes=self._db_successful_writes,
            failed_writes=self._db_failed_writes,
            queue_depth=len(self._pending_ws_candles),
            queue_capacity=self.settings.market_data_ws_persist_queue_size,
            dropped_events=self._ws_persist_dropped,
            coalesced_updates=self._ws_persist_coalesced,
            skipped_unchanged=self._ws_persist_skipped_unchanged,
            total_batches=self._ws_persist_total_batches,
            last_batch_size=self._ws_persist_last_batch_size,
            last_flush_latency_ms=self._ws_persist_last_latency_ms,
            max_flush_latency_ms=self._ws_persist_max_latency_ms,
        )

    async def _periodic_backfill_loop(self) -> None:
        try:
            while not self._stopping:
                self._backfill_wake_event.clear()
                try:
                    await asyncio.wait_for(
                        self._backfill_wake_event.wait(),
                        timeout=self.settings.market_data_backfill_interval_seconds,
                    )
                except asyncio.TimeoutError:
                    pass
                if self._stopping:
                    break
                try:
                    await self.confirm_pending_intervals()
                    self._backfill_worker_error = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._backfill_worker_error = f"{type(exc).__name__}: {exc}"
                    logger.warning(
                        "Periodic backfill loop recovered from unexpected error: %s",
                        self._backfill_worker_error,
                    )
        except asyncio.CancelledError:
            raise

    def _compute_exchange_status(
        self,
    ) -> Literal["connected", "degraded", "disconnected", "disabled", "not_started"]:
        if not self.settings.market_data_enabled:
            return "disabled"
        if not self._started:
            return "not_started"
        if self._rest_discovery_ok is False:
            return "disconnected"
        if self._last_backfill_ok is False:
            return "degraded"
        if self._rest_discovery_ok is True:
            return "connected"
        return "not_started"

    def _compute_ws_status(
        self,
    ) -> Literal["connected", "reconnecting", "stopped", "error", "disabled"]:
        if not self.settings.market_data_enabled:
            return "disabled"
        if self.ws_client.terminal_error is not None or self._ws_last_error is not None:
            return "error"
        if self.ws_client.is_connected:
            return "connected"
        if self.ws_client.is_running:
            return "reconnecting"
        return "stopped"

    def get_health_status(self) -> MarketDataHealthStatus:
        """Build separated health snapshot for API, REST, WS, feeds, and integrity."""
        ws_statuses = self.ws_client.get_feed_statuses()
        feed_health: list[FeedStreamHealth] = []
        integrity_streams: list[CandleIntegrityStreamSummary] = []
        total_pending = 0
        total_missing = 0
        now_utc = self._utc_now()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            now_utc = now_utc.astimezone(timezone.utc)
        all_streams_ready = bool(self._subscribed_symbols and self._subscribed_resolutions)

        for sym in self._subscribed_symbols:
            for res in self._subscribed_resolutions:
                ws_feed = ws_statuses.get((sym, res))
                stats = self.stream_manager.get_stats(sym, res)
                pending = self.stream_manager.get_pending_confirmation(sym, res)
                missing = self.stream_manager.get_missing_timestamps(sym, res)
                confirmed = self.stream_manager.get_confirmed_candles(sym, res)

                total_pending += len(pending)
                total_missing += len(missing)

                warmup_req = self._warmup_minimum_bars
                confirmed_count = stats["confirmed_candles"]
                warmup_pct = (
                    min(100.0, round((confirmed_count / warmup_req) * 100.0, 1))
                    if warmup_req > 0
                    else 100.0
                )
                stream_warmup_ready = confirmed_count >= warmup_req
                dq_reasons: list[str] = []
                if not stream_warmup_ready:
                    dq_reasons.append(
                        f"Warmup incomplete ({confirmed_count}/{warmup_req} completed candles)"
                    )
                if missing:
                    dq_reasons.append(f"{len(missing)} missing candle interval(s)")
                is_quiet = ws_feed.is_quiet if ws_feed else False
                is_stale = ws_feed.is_stale if ws_feed else False
                if is_stale and not is_quiet:
                    dq_reasons.append("WebSocket feed is stale")
                if confirmed:
                    latest_close = confirmed[-1].close_time
                    age_s = (now_utc - latest_close).total_seconds()
                    max_age_s = RESOLUTION_SECONDS[res] * self._strategy_config.max_staleness_multiplier
                    if age_s > max_age_s:
                        dq_reasons.append(
                            f"Latest confirmed candle is stale ({age_s:.0f}s > {max_age_s:.0f}s)"
                        )
                stream_dq_ready = len(dq_reasons) == 0
                if not stream_warmup_ready or not stream_dq_ready:
                    all_streams_ready = False

                feed_health.append(
                    FeedStreamHealth(
                        symbol=sym,
                        resolution=res,
                        subscribed_at_monotonic=(
                            ws_feed.subscribed_at if ws_feed else None
                        ),
                        last_candle_at_monotonic=(
                            ws_feed.last_candle_at if ws_feed else None
                        ),
                        is_quiet=is_quiet,
                        is_stale=is_stale,
                        buffered_candles=stats["buffered_candles"],
                        confirmed_candles=confirmed_count,
                        provisional_candles=stats["provisional_candles"],
                        duplicate_updates=stats["duplicate_updates"],
                        out_of_order_updates=stats["out_of_order_updates"],
                        evicted_unconfirmed=stats["evicted_unconfirmed"],
                        evicted_missing=stats["evicted_missing"],
                        warmup_required=warmup_req,
                        warmup_progress_pct=warmup_pct,
                        warmup_ready=stream_warmup_ready,
                        data_quality_ready=stream_dq_ready,
                        data_quality_reasons=dq_reasons,
                    )
                )
                integrity_streams.append(
                    CandleIntegrityStreamSummary(
                        symbol=sym,
                        resolution=res,
                        pending_confirmation=pending,
                        missing_timestamps=missing,
                    )
                )

        ws_error = self._ws_last_error
        if ws_error is None and self.ws_client.terminal_error is not None:
            term = self.ws_client.terminal_error
            ws_error = f"{type(term).__name__}: {term}"

        return MarketDataHealthStatus(
            api_liveness=ApiLivenessStatus(),
            exchange_connectivity=ExchangeConnectivityStatus(
                status=self._compute_exchange_status(),
                rest_discovery_ok=self._rest_discovery_ok,
                last_discovery_at=self._last_discovery_at,
                last_discovery_error=self._last_discovery_error,
                last_backfill_at=self._last_backfill_at,
                last_backfill_ok=self._last_backfill_ok,
                last_backfill_error=self._last_backfill_error,
                discovered_total_products=self._discovered_total_products,
                eligible_perpetual_count=self._eligible_perpetual_count,
                subscribed_symbols=list(self._subscribed_symbols),
                subscribed_resolutions=list(self._subscribed_resolutions),
            ),
            websocket_transport=WebSocketTransportStatus(
                status=self._compute_ws_status(),
                is_connected=self.ws_client.is_connected,
                is_running=self.ws_client.is_running,
                reconnect_count=self.ws_client.reconnect_count,
                desired_subscriptions=self.ws_client.desired_subscriptions,
                acknowledged_subscriptions=self.ws_client.acknowledged_subscriptions,
                last_pong_at_monotonic=self.ws_client.last_pong_at,
                last_candle_at_monotonic=self.ws_client.last_candle_at,
                last_ack_at=self._last_ws_ack_at,
                last_error=ws_error,
            ),
            feed_statuses=feed_health,
            candle_integrity=CandleIntegrityStatus(
                total_pending_confirmation=total_pending,
                total_missing_intervals=total_missing,
                streams=integrity_streams,
            ),
            daily_data=self._compute_daily_status(),
            persistence=self._compute_persistence_status(),
            warmup_ready=all_streams_ready,
            warmup_target_bars=self._warmup_target_bars,
            workers=WorkerHealthStatus(
                ws_consumer_running=bool(
                    self._consumer_task is not None and not self._consumer_task.done()
                ),
                ws_persist_worker_running=bool(
                    self._persist_task is not None and not self._persist_task.done()
                ),
                backfill_worker_running=bool(
                    self._backfill_task is not None and not self._backfill_task.done()
                ),
                daily_worker_running=bool(
                    self._daily_refresh_task is not None
                    and not self._daily_refresh_task.done()
                ),
                strategy_monitor_running=bool(
                    self._strategy_monitor_task is not None
                    and not self._strategy_monitor_task.done()
                ),
                backfill_worker_error=self._backfill_worker_error,
                daily_worker_error=self._daily_worker_error,
                ws_consumer_error=self._ws_consumer_error,
                ws_persist_worker_error=self._ws_persist_worker_error,
                strategy_monitor_error=self._strategy_monitor_error,
                worker_restarts=dict(self._worker_restarts),
            ),
        )
