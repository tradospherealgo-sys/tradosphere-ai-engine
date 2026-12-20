"""Autonomous supervised strategy evaluation, idempotency, and paper-trade dispatch."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import logging
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.execution.fill_model import (
    DEFAULT_ENTRY_PRICE_MODE,
    executable_reference_price,
    select_planned_entry_price,
)
from app.alerts.service import AlertService
from app.database.models import StrategyEvaluationRecord
from app.database.repositories import StrategyRepository, compute_strategy_config_hash
from app.core.log_throttle import LogThrottle
from app.intelligence.annotation import IntelligenceAnnotation
from app.database.session import DatabaseManager, DatabaseUnavailableError
from app.market_data.normalizer import RESOLUTION_SECONDS, NormalizedCandle, SupportedResolution
from app.paper_trading.service import PaperTradingService
from app.strategy.schemas import StrategyConfig, TradeSetup

if TYPE_CHECKING:
    from app.derivatives.options_analytics import OptionsAnalyticsService
    from app.services.market_data_service import MarketDataService

logger = logging.getLogger(__name__)


class StrategyMonitorStatus(BaseModel):
    """Observable runtime telemetry for the autonomous strategy monitor."""

    enabled: bool = True
    is_running: bool = False
    auto_execute_paper: bool = False
    evaluations_total: int = 0
    accepted_signals_total: int = 0
    rejected_signals_total: int = 0
    duplicate_evals_skipped: int = 0
    duplicate_signals_suppressed: int = 0
    paper_executions_total: int = 0
    paper_rejections_total: int = 0
    last_evaluation_at: datetime | None = None
    last_evaluated_symbol: str | None = None
    last_evaluated_timeframe: str | None = None
    last_error: str | None = None
    tracked_streams: dict[str, datetime] = {}
    # Task 27A: explicit database-outage disclosure.
    db_degraded: bool = False
    db_outage_since: datetime | None = None
    db_deferred_evaluations_total: int = 0
    degraded_mode_note: str | None = None
    # Advisory intelligence annotations per stream (read-only; never used for decisions).
    intelligence_annotations: dict[str, IntelligenceAnnotation] = {}


def signal_identity(setup: TradeSetup, resolution: str) -> str:
    """Stable identity of a trade idea: instrument, timeframe, direction and the sweep.

    ``setup_timestamp`` is the evaluation time, so every later candle close that still
    sees the same liquidity sweep used to raise a new alert and (with auto-execution)
    open a new paper position for one market event (P2-03). Keying on the sweep candle
    makes repeats of the same idea collapse into one alert occurrence and one
    idempotent paper order, across restarts.
    """
    wanted = "bullish" if setup.direction == "LONG" else "bearish"
    sweeps = [
        sw for sw in (setup.evidence.liquidity_sweeps if setup.evidence is not None else [])
        if sw.direction == wanted
    ]
    anchor = (
        max(_ensure_utc(sw.sweep_candle_timestamp) for sw in sweeps).isoformat()
        if sweeps
        else _ensure_utc(setup.setup_timestamp).isoformat()
    )
    return f"{setup.instrument}:{resolution}:{setup.direction}:{anchor}"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_underlying_from_symbol(symbol: str) -> str:
    clean = symbol.strip().upper()
    if "-" in clean:
        parts = clean.split("-")
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    if clean.endswith("USDT") and len(clean) > 4:
        return clean[:-4]
    if clean.endswith("USD") and len(clean) > 3:
        return clean[:-3]
    return clean


class StrategyMonitorService:
    """Evaluates confirmed candles idempotently and routes valid setups to risk & paper engine."""

    def __init__(
        self,
        *,
        market_data_service: MarketDataService,
        paper_trading_service: PaperTradingService,
        alert_service: AlertService | None = None,
        options_service: OptionsAnalyticsService | None = None,
        database_manager: DatabaseManager | None = None,
        strategy_config: StrategyConfig | None = None,
        enabled: bool = True,
        poll_interval_seconds: float = 15.0,
    ) -> None:
        self._md = market_data_service
        self._paper = paper_trading_service
        self._alerts = alert_service
        self._options = options_service
        self._db = database_manager
        self._strategy_config = strategy_config or StrategyConfig()
        self.enabled = enabled
        self.poll_interval_seconds = poll_interval_seconds

        self._lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._eval_keys_seen: OrderedDict[str, None] = OrderedDict()
        self._last_evaluated_candle_ts: dict[tuple[str, SupportedResolution], datetime] = {}

        self._is_running = False
        self._evaluations_total = 0
        self._accepted_signals_total = 0
        self._rejected_signals_total = 0
        self._duplicate_evals_skipped = 0
        self._duplicate_signals_suppressed = 0
        self._signal_ids_seen: OrderedDict[str, None] = OrderedDict()
        self._funding_cache: dict[str, tuple[float, Decimal | None, Decimal | None]] = {}
        self._paper_executions_total = 0
        self._paper_rejections_total = 0
        self._last_evaluation_at: datetime | None = None
        self._last_evaluated_symbol: str | None = None
        self._last_evaluated_timeframe: str | None = None
        self._last_error: str | None = None
        # DB-outage handling (Task 27A)
        self._log_throttle = LogThrottle(60.0)
        # Optional read-only annotator (Task 27A-F). Written by evaluate_once only; read by get_status only.
        self.intelligence_annotator: Any = None
        self._annotations: dict[str, IntelligenceAnnotation] = {}
        self._db_degraded = False
        self._db_outage_since: datetime | None = None
        self._db_deferred_evals_total = 0
        self._db_deferred_keys: OrderedDict[str, None] = OrderedDict()

    _DEGRADED_NOTE = (
        "PostgreSQL unavailable: strategy evaluation, paper-bar processing, signal alerts and "
        "paper execution are DEFERRED (nothing is persisted or executed). Signals are not "
        "discarded: the latest closed bar per stream is re-evaluated when the database "
        "recovers; bars that closed and were superseded during the outage are not evaluated "
        "retroactively."
    )

    def _note_db_outage(self, eval_key: str, symbol: str, resolution: str) -> None:
        if not self._db_degraded:
            self._db_degraded = True
            self._db_outage_since = datetime.now(timezone.utc)
        if eval_key not in self._db_deferred_keys:  # count each deferred evaluation once
            self._db_deferred_keys[eval_key] = None
            self._db_deferred_evals_total += 1
            while len(self._db_deferred_keys) > 1000:
                self._db_deferred_keys.popitem(last=False)
        emit, suppressed = self._log_throttle.allow("db_outage")
        if emit:
            logger.warning(
                "PostgreSQL unavailable: strategy evaluation deferred (%d deferred so far, "
                "%d repeats suppressed; latest %s %s)",
                self._db_deferred_evals_total, suppressed, symbol, resolution,
            )

    def _annotate_readonly(self, symbol: str, resolution: SupportedResolution, direction: str) -> None:
        """Record an advisory intelligence annotation. Observer only: result is stored
        for display and never consulted by acceptance, risk or execution code."""
        annotator = self.intelligence_annotator
        if annotator is None:
            return
        try:
            self._annotations[f"{symbol}:{resolution}"] = annotator.annotate(symbol, resolution, direction)
        except Exception:  # pragma: no cover - annotator already guards itself
            logger.debug("intelligence annotation failed", exc_info=True)

    def _note_db_recovered(self) -> None:
        if self._db_degraded:
            logger.info(
                "PostgreSQL recovered after outage since %s; resuming strategy evaluation "
                "(%d evaluations were deferred)",
                self._db_outage_since, self._db_deferred_evals_total,
            )
            self._db_degraded = False
            self._db_outage_since = None
            self._db_deferred_keys.clear()
            self._log_throttle.reset("db_outage")
            self._log_throttle.reset("db_paused_bar")

    def notify_confirmed_candles(
        self,
        *,
        symbol: str,
        resolution: SupportedResolution,
        candles: list[NormalizedCandle],
    ) -> None:
        """Wake monitor loop when newly confirmed candles arrive."""
        if not candles:
            return
        self._wake_event.set()

    def _build_eval_key(
        self,
        *,
        symbol: str,
        resolution: SupportedResolution,
        candle_close_time: datetime,
    ) -> str:
        cfg_hash = compute_strategy_config_hash(self._strategy_config)
        raw = f"tradosphere_mtf_liquidity_sweep:1.0.0:{cfg_hash}:{symbol}:{resolution}:{_ensure_utc(candle_close_time).isoformat()}:live"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _remember_eval_key(self, eval_key: str) -> None:
        self._eval_keys_seen[eval_key] = None
        self._eval_keys_seen.move_to_end(eval_key)
        while len(self._eval_keys_seen) > 10000:
            self._eval_keys_seen.popitem(last=False)

    def _db_eval_exists(self, eval_key: str) -> bool:
        if self._db is None or not self._db.enabled:
            return False
        if not self._db.ensure_connected().connected:
            return False
        try:
            with self._db.session() as session:
                found = session.scalar(
                    select(StrategyEvaluationRecord.id).where(
                        StrategyEvaluationRecord.evaluation_key == eval_key
                    )
                )
                return found is not None
        except Exception as exc:
            logger.warning("Failed checking eval key existence (%s)", type(exc).__name__)
            return False

    async def evaluate_once(
        self,
        *,
        symbol: str,
        resolution: SupportedResolution,
        force: bool = False,
    ) -> TradeSetup | None:
        """Run one idempotent evaluation on the latest confirmed candle for (symbol, resolution)."""
        async with self._lock:
            confirmed = self._md.stream_manager.get_confirmed_candles(symbol, resolution)
            if not confirmed:
                return None

            latest_candle = confirmed[-1]
            latest_close_utc = _ensure_utc(latest_candle.close_time)
            prev_ts = self._last_evaluated_candle_ts.get((symbol, resolution))
            if not force and prev_ts is not None and latest_close_utc <= prev_ts:
                return None

            eval_key = self._build_eval_key(
                symbol=symbol,
                resolution=resolution,
                candle_close_time=latest_close_utc,
            )

            db_connected = False
            if self._db is not None and self._db.enabled:
                db_status = await self._db.aensure_connected()
                db_connected = db_status.connected

            if self._db is not None and self._db.enabled:
                if db_connected:
                    self._note_db_recovered()
                elif not force:
                    # Database is a hard requirement for persisting evaluations, alerts and
                    # paper trading.  Defer (do not discard, do not half-process): the eval
                    # key is NOT marked seen, so the bar is evaluated once after recovery.
                    self._note_db_outage(eval_key, symbol, resolution)
                    return None

            if not force:
                if eval_key in self._eval_keys_seen:
                    self._duplicate_evals_skipped += 1
                    self._last_evaluated_candle_ts[(symbol, resolution)] = latest_close_utc
                    return None
                if self._db is not None and self._db.enabled and db_connected:
                    exists = await self._db.run_in_thread(
                        lambda: self._db_eval_exists(eval_key)
                    )
                    if exists:
                        self._remember_eval_key(eval_key)
                        self._duplicate_evals_skipped += 1
                        self._last_evaluated_candle_ts[(symbol, resolution)] = latest_close_utc
                        return None

            # Mark-to-market & evaluate SL/TP exits on open paper positions first
            await self._process_paper_bar(symbol=symbol, candle=latest_candle)

            setup = await self._md.evaluate_strategy(
                symbol,
                evaluation_time=latest_close_utc,
                trigger_timeframe=resolution,
                config=self._strategy_config,
                persist_evaluation=False,
            )

            self._annotate_readonly(symbol, resolution, setup.direction)

            eval_record_id: str | None = None
            persisted_ok = self._db is None or not self._db.enabled
            if self._db is not None and self._db.enabled and db_connected:
                def _persist_eval() -> str:
                    assert self._db is not None
                    with self._db.session() as session:
                        rec = StrategyRepository.record_evaluation(
                            session,
                            setup,
                            strategy_config=self._strategy_config,
                            evaluation_key=eval_key,
                        )
                        return rec.id

                try:
                    eval_record_id = await self._db.run_in_thread(_persist_eval)
                    persisted_ok = True
                except Exception as exc:
                    logger.warning("Failed persisting monitored evaluation (%s)", type(exc).__name__)

            # Never mark an evaluation finalized or trigger downstream signal execution
            # if required database persistence failed.
            if self._db is not None and self._db.enabled and not persisted_ok:
                if not self._db.get_status().connected:
                    # The connection died mid-evaluation (cached "connected" state was stale:
                    # first detection of a real outage).  Treat exactly like a detected
                    # outage: defer, count once, leave the bar unmarked for re-evaluation.
                    self._note_db_outage(eval_key, symbol, resolution)
                    return None
                self._evaluations_total += 1
                self._last_evaluation_at = datetime.now(timezone.utc)
                self._last_evaluated_symbol = symbol
                self._last_evaluated_timeframe = resolution
                self._last_error = (
                    "Evaluation persistence failed; halted accepted signal handling"
                    if setup.direction in ("LONG", "SHORT")
                    else "Evaluation persistence failed"
                )
                if setup.direction in ("LONG", "SHORT"):
                    self._paper_rejections_total += 1
                    logger.warning(
                        "Halting accepted %s signal for %s %s because evaluation DB persistence failed",
                        setup.direction,
                        symbol,
                        resolution,
                    )
                    return setup
                self._rejected_signals_total += 1
                await self._handle_rejected_signal(setup=setup, resolution=resolution)
                return setup

            if persisted_ok or not setup.data_quality.is_valid:
                self._remember_eval_key(eval_key)
                self._last_evaluated_candle_ts[(symbol, resolution)] = latest_close_utc

            self._evaluations_total += 1
            self._last_evaluation_at = datetime.now(timezone.utc)
            self._last_evaluated_symbol = symbol
            self._last_evaluated_timeframe = resolution

            if setup.direction in ("LONG", "SHORT"):
                self._accepted_signals_total += 1
                await self._handle_accepted_signal(
                    setup=setup,
                    eval_key=eval_key,
                    evaluation_id=eval_record_id,
                    resolution=resolution,
                )
            else:
                self._rejected_signals_total += 1
                await self._handle_rejected_signal(setup=setup, resolution=resolution)

            return setup

    async def _resolve_perpetual_funding_snapshot(
        self, symbol: str
    ) -> tuple[Decimal | None, Decimal | None]:
        """Return cached (funding_rate_pct, mark_price) for perpetuals (60s TTL, best-effort)."""
        import time

        product = getattr(self._md, "_eligible_products", {}).get(symbol)
        if product is not None and product.instrument_kind.value != "perpetual":
            return None, None
        now_m = time.monotonic()
        cached = self._funding_cache.get(symbol)
        if cached is not None and now_m - cached[0] < 60.0:
            return cached[1], cached[2]
        rest_client = getattr(self._md, "rest_client", None)
        if rest_client is None or not hasattr(rest_client, "get_ticker"):
            return (cached[1], cached[2]) if cached is not None else (None, None)
        try:
            ticker = await rest_client.get_ticker(symbol)
            fr = Decimal(str(ticker.funding_rate)) if getattr(ticker, "funding_rate", None) is not None else None
            mp = Decimal(str(ticker.mark_price)) if getattr(ticker, "mark_price", None) is not None else None
            self._funding_cache[symbol] = (now_m, fr, mp)
            return fr, mp
        except Exception:
            return (cached[1], cached[2]) if cached is not None else (None, None)

    async def _process_paper_bar(
        self, *, symbol: str, candle: NormalizedCandle
    ) -> None:
        high = Decimal(str(candle.high))
        low = Decimal(str(candle.low))
        close = Decimal(str(candle.close))
        open_px = Decimal(str(candle.open))
        bar_open = _ensure_utc(candle.timestamp)
        ts = _ensure_utc(candle.close_time)
        funding_rate_pct, funding_mark = await self._resolve_perpetual_funding_snapshot(symbol)
        try:
            if self._db is not None and self._db.enabled:
                status = await self._db.aensure_connected()
                if not status.connected:
                    raise DatabaseUnavailableError(
                        "PostgreSQL unavailable; market bar processing paused"
                    )
                await self._db.run_in_thread(
                    lambda: self._paper.process_market_bar(
                        symbol=symbol,
                        high_price=high,
                        low_price=low,
                        close_price=close,
                        bar_timestamp=ts,
                        bar_open_time=bar_open,
                        open_price=open_px,
                        funding_rate_pct=funding_rate_pct,
                        mark_price=funding_mark,
                    )
                )
            else:
                self._paper.process_market_bar(
                    symbol=symbol,
                    high_price=high,
                    low_price=low,
                    close_price=close,
                    bar_timestamp=ts,
                    bar_open_time=bar_open,
                    open_price=open_px,
                    funding_rate_pct=funding_rate_pct,
                    mark_price=funding_mark,
                )
        except DatabaseUnavailableError as exc:
            self._last_error = str(exc)
            emit, suppressed = self._log_throttle.allow("db_paused_bar")
            if emit:
                logger.warning(
                    "Paused paper bar processing during DB outage: %s (%d repeats suppressed)",
                    self._last_error, suppressed,
                )

    async def _handle_accepted_signal(
        self,
        *,
        setup: TradeSetup,
        eval_key: str,
        evaluation_id: str | None,
        resolution: SupportedResolution,
    ) -> None:
        assert setup.entry_zone is not None and setup.stop_loss is not None
        sig_id = signal_identity(setup, resolution)
        sig_hash = hashlib.sha256(sig_id.encode("utf-8")).hexdigest()[:40]
        if sig_id in self._signal_ids_seen:
            # Same sweep seen again on a later close: no new alert, no new order.
            self._duplicate_signals_suppressed += 1
            logger.info("Suppressed repeat signal for %s", sig_id)
            return
        self._signal_ids_seen[sig_id] = None
        while len(self._signal_ids_seen) > 2048:
            self._signal_ids_seen.popitem(last=False)
        option_candidates: list[dict[str, Any]] = []
        if self._options is not None:
            underlying = _extract_underlying_from_symbol(setup.instrument)
            try:
                chain = await self._options.analyze_chain(
                    underlying_symbol=underlying,
                    option_type="call" if setup.direction == "LONG" else "put",
                    eligible_only=True,
                    limit=5,
                )
                option_candidates = [
                    {
                        "symbol": c.symbol,
                        "strike": c.strike_price,
                        "mid_price": c.mid_price,
                        "delta": c.model_greeks.delta,
                    }
                    for c in chain.contracts[:3]
                ]
            except Exception:
                option_candidates = []

        if self._alerts is not None:
            def _raise_sig_alert() -> None:
                assert self._alerts is not None
                self._alerts.raise_alert(
                    # Same sweep after a restart bumps occurrence_count instead of a new alert.
                    alert_key=f"signal:{sig_hash}",
                    category="SIGNAL",
                    severity="INFO",
                    symbol=setup.instrument,
                    title=f"{setup.direction} Setup ({setup.instrument} {resolution})",
                    message=(
                        f"Entry zone {setup.entry_zone.low}-{setup.entry_zone.high}, "
                        f"SL {setup.stop_loss}, RR {setup.risk_reward}"
                    ),
                    metadata={
                        "direction": setup.direction,
                        "timeframe": resolution,
                        "option_candidates": option_candidates,
                    },
                )

            try:
                if self._db is not None and self._db.enabled:
                    await self._db.run_in_thread(_raise_sig_alert)
                else:
                    _raise_sig_alert()
            except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
                self._last_error = f"Signal alert persistence failed ({type(exc).__name__})"
                logger.warning(self._last_error)

        try:
            if self._db is not None and self._db.enabled:
                _, paper_cfg = await self._db.run_in_thread(
                    lambda: self._paper.get_configs(fail_on_db_outage=True)
                )
            else:
                _, paper_cfg = self._paper.get_configs(fail_on_db_outage=True)
        except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
            self._paper_rejections_total += 1
            self._last_error = f"Paper config unavailable ({type(exc).__name__})"
            logger.warning(self._last_error)
            return
        if not paper_cfg.auto_execute_signals or not setup.targets:
            return

        product = self._md._eligible_products.get(setup.instrument)
        # Same limit price selection as the backtest engine (shared fill model).
        entry_px = Decimal(str(select_planned_entry_price(setup, DEFAULT_ENTRY_PRICE_MODE)))
        try:
            ticker = await self._md.rest_client.get_ticker(setup.instrument)
        except Exception as exc:  # public REST failure must never produce a fill
            self._paper_rejections_total += 1
            self._last_error = (
                f"Live price unavailable for {setup.instrument}; auto paper fill skipped "
                f"({type(exc).__name__})"
            )
            logger.warning(self._last_error)
            return
        quotes = ticker.quotes
        market_px = executable_reference_price(
            setup.direction,  # type: ignore[arg-type]
            best_bid=quotes.best_bid if quotes is not None else None,
            best_ask=quotes.best_ask if quotes is not None else None,
            last_price=ticker.close if ticker.close is not None else ticker.mark_price,
        )
        if market_px is None:
            self._paper_rejections_total += 1
            self._last_error = f"Ticker for {setup.instrument} has no usable price; auto paper fill skipped"
            logger.warning(self._last_error)
            return
        stop_px = Decimal(str(setup.stop_loss))
        targets = [
            {
                "label": t.label,
                "price": str(Decimal(str(t.price))),
                "risk_reward": str(Decimal(str(t.risk_reward))),
            }
            for t in setup.targets
        ]

        def _exec() -> Any:
            return self._paper.execute_proposal(
                # Keyed on the sweep (not the evaluation), so a restart that re-sees the
                # same idea replays the existing order instead of opening a second one.
                idempotency_key=f"auto:{sig_hash}",
                symbol=setup.instrument,
                direction=setup.direction,  # type: ignore[arg-type]
                entry_price=entry_px,
                stop_loss=stop_px,
                targets=targets,
                product=product,
                evaluation_id=evaluation_id,
                setup=setup,
                strategy_config=self._strategy_config,
                market_price=market_px,
            )

        try:
            if self._db is not None and self._db.enabled:
                status = await self._db.aensure_connected()
                if not status.connected:
                    self._paper_rejections_total += 1
                    self._last_error = "PostgreSQL unavailable; halted auto paper execution"
                    logger.warning(self._last_error)
                    return
                outcome = await self._db.run_in_thread(_exec)
            else:
                outcome = _exec()
        except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
            self._paper_rejections_total += 1
            self._last_error = f"Auto paper execution halted ({type(exc).__name__})"
            logger.warning(self._last_error)
            return

        if outcome.executed and not outcome.idempotent_replay:
            self._paper_executions_total += 1
        elif not outcome.executed:
            self._paper_rejections_total += 1

    async def _handle_rejected_signal(
        self, *, setup: TradeSetup, resolution: SupportedResolution
    ) -> None:
        if self._alerts is None:
            return

        def _sync_alert() -> None:
            assert self._alerts is not None
            if not setup.data_quality.is_valid:
                self._alerts.raise_alert(
                    alert_key=f"data_quality:{setup.instrument}:{resolution}",
                    category="DATA_QUALITY",
                    severity="WARNING",
                    symbol=setup.instrument,
                    title=f"Data Quality Rejection ({setup.instrument} {resolution})",
                    message="; ".join(setup.rejection_reasons[:3]) or "Incomplete market data",
                    metadata={"rejection_reasons": setup.rejection_reasons},
                )
            else:
                self._alerts.resolve_alert(f"data_quality:{setup.instrument}:{resolution}")

        try:
            if self._db is not None and self._db.enabled:
                await self._db.run_in_thread(_sync_alert)
            else:
                _sync_alert()
        except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
            self._last_error = f"Rejected signal alert persistence failed ({type(exc).__name__})"
            logger.warning(self._last_error)

    async def scan_all_streams(self) -> int:
        """Evaluate every subscribed (symbol, resolution) from finest to coarsest."""
        evaluated = 0
        resolutions = sorted(
            list(self._md.subscribed_resolutions),
            key=lambda r: RESOLUTION_SECONDS.get(r, 999999),
        )
        for sym in list(self._md.subscribed_symbols):
            for res in resolutions:
                res_setup = await self.evaluate_once(symbol=sym, resolution=res)
                if res_setup is not None:
                    evaluated += 1
        return evaluated

    async def run_loop(self) -> None:
        """Supervised periodic + event-woken monitoring loop."""
        self._is_running = True
        try:
            while not self._md._stopping:
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(
                        self._wake_event.wait(), timeout=self.poll_interval_seconds
                    )
                except asyncio.TimeoutError:
                    pass
                if self._md._stopping:
                    break
                await self.scan_all_streams()
                if not self._db_degraded:
                    self._last_error = None
        finally:
            self._is_running = False

    def get_status(self) -> StrategyMonitorStatus:
        auto_exec = False
        last_err = self._last_error
        try:
            _, paper_cfg = self._paper.get_configs(fail_on_db_outage=True)
            auto_exec = paper_cfg.auto_execute_signals
        except DatabaseUnavailableError as exc:
            last_err = last_err or str(exc)
        return StrategyMonitorStatus(
            enabled=self.enabled,
            is_running=self._is_running,
            auto_execute_paper=auto_exec,
            evaluations_total=self._evaluations_total,
            accepted_signals_total=self._accepted_signals_total,
            rejected_signals_total=self._rejected_signals_total,
            duplicate_evals_skipped=self._duplicate_evals_skipped,
            duplicate_signals_suppressed=self._duplicate_signals_suppressed,
            paper_executions_total=self._paper_executions_total,
            paper_rejections_total=self._paper_rejections_total,
            last_evaluation_at=self._last_evaluation_at,
            last_evaluated_symbol=self._last_evaluated_symbol,
            last_evaluated_timeframe=self._last_evaluated_timeframe,
            last_error=last_err or (self._DEGRADED_NOTE if self._db_degraded else None),
            db_degraded=self._db_degraded,
            db_outage_since=self._db_outage_since,
            db_deferred_evaluations_total=self._db_deferred_evals_total,
            degraded_mode_note=self._DEGRADED_NOTE if self._db_degraded else None,
            intelligence_annotations=dict(self._annotations),
            tracked_streams={
                f"{sym}:{res}": ts
                for (sym, res), ts in sorted(self._last_evaluated_candle_ts.items())
            },
        )
