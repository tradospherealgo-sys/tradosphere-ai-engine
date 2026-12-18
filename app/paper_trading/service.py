"""Complete virtual paper-trading engine with Decimal accounting and restart recovery.

SAFETY INVARIANT: This service NEVER connects to authenticated exchange order endpoints.
All fills, balances, positions, and P&L are simulated strictly in local PostgreSQL/memory.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import logging
import threading
from typing import Any, Literal
import uuid

from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.execution.fill_model import (
    marketable_limit_fill_price,
    stop_exit_base_price,
    target_exit_base_price,
)
from app.execution.funding import (
    DEFAULT_FUNDING_INTERVAL_SECONDS,
    calculate_funding_cashflow,
    extract_funding_interval_seconds,
    iter_funding_boundaries,
)
from app.alerts.service import AlertService
from app.database.models import (
    InstrumentRecord,
    PaperAccountRecord,
    PaperFillRecord,
    PaperOrderRecord,
    PaperPositionRecord,
    RiskConfigRecord,
    RiskEventRecord,
    TradeFillRecord,
    TradeJournalRecord,
)
from app.database.repositories import MarketDataRepository, StrategyRepository
from app.database.session import DatabaseManager, DatabaseUnavailableError
from app.exchange.schemas import DeltaProduct, DeltaTicker, InstrumentKind
from app.paper_trading.schemas import (
    DailyPerformancePoint,
    PaperAccountSummary,
    PaperExecutionOutcome,
    PaperFillItem,
    PaperOrderItem,
    PaperPositionItem,
    PaperTargetItem,
    PaperTradingConfig,
    PerformanceBreakdownItem,
    PerformanceSummaryResponse,
    RiskEventItem,
)
from app.risk.engine import evaluate_trade_risk, snap_price_to_tick
from app.risk.schemas import (
    ContractSpec,
    OpenPositionExposure,
    OptionQuoteSnapshot,
    RiskAccountSnapshot,
    RiskConfig,
    RiskDecision,
    RiskTradeProposal,
)
from app.strategy.schemas import StrategyConfig, TradeSetup

logger = logging.getLogger(__name__)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TEN_THOUSAND = Decimal("10000")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_dec(val: object, default: Decimal = _ZERO) -> Decimal:
    if val is None:
        return default
    if isinstance(val, Decimal):
        return val if val.is_finite() else default
    try:
        parsed = Decimal(str(val).strip())
        return parsed if parsed.is_finite() else default
    except (InvalidOperation, ValueError):
        return default


def _compute_unrealized_pnl(
    *,
    side: str,
    entry_price: Decimal,
    mark_price: Decimal,
    quantity: Decimal,
    contract_value: Decimal,
) -> Decimal:
    if quantity <= _ZERO:
        return _ZERO
    diff = (mark_price - entry_price) if side == "LONG" else (entry_price - mark_price)
    return diff * quantity * contract_value


def _apply_slippage(
    *,
    base_price: Decimal,
    trade_action: Literal["BUY", "SELL"],
    slippage_bps: Decimal,
    tick_size: Decimal,
) -> tuple[Decimal, Decimal]:
    if slippage_bps <= _ZERO:
        return base_price, _ZERO
    slip_fraction = slippage_bps / _TEN_THOUSAND
    raw_price = (
        base_price * (_ONE + slip_fraction)
        if trade_action == "BUY"
        else base_price * (_ONE - slip_fraction)
    )
    fill_price = snap_price_to_tick(raw_price, tick_size) if tick_size > _ZERO else raw_price
    if fill_price <= _ZERO:
        fill_price = base_price
    return fill_price, abs(fill_price - base_price)


def _bound_prefixed_key(prefix: str, key: str, max_len: int = 128) -> str:
    """Apply prefix cleanly while guaranteeing key fits database VARCHAR(max_len)."""
    clean = key.strip()
    if len(prefix) + len(clean) <= max_len:
        return f"{prefix}{clean}"
    digest_len = max(16, max_len - len(prefix))
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:digest_len]
    return f"{prefix}{digest}"


def _extract_product_step_limits(raw_specs: dict[str, Any] | None) -> tuple[Decimal, Decimal]:
    """Extract positive min_quantity and quantity_step from Delta product_specs if present."""
    if not isinstance(raw_specs, dict):
        return Decimal("1"), Decimal("1")
    min_q = Decimal("1")
    step = Decimal("1")
    for key in ("minimum_order_size", "min_order_size", "min_quantity"):
        val = raw_specs.get(key)
        if val is not None:
            parsed = _to_dec(val, Decimal("0"))
            if parsed > _ZERO:
                min_q = parsed
                break
    for key in ("quantity_step", "order_size_step", "lot_size", "step_size"):
        val = raw_specs.get(key)
        if val is not None:
            parsed = _to_dec(val, Decimal("0"))
            if parsed > _ZERO:
                step = parsed
                break
    return min_q, step


def _quantize_partial_exit_qty(
    remaining_qty: Decimal,
    ratio: Decimal,
    quantity_step: Decimal,
) -> Decimal:
    """Quantize partial exit quantity cleanly to an exact instrument quantity_step."""
    step = quantity_step if quantity_step > _ZERO else Decimal("1")
    raw_qty = remaining_qty * ratio
    steps = (raw_qty / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return steps * step


def _contract_spec_from_product(
    *,
    symbol: str,
    product: DeltaProduct | None,
) -> ContractSpec | None:
    """Build ContractSpec strictly from verified exchange product metadata; fail closed if missing."""
    if product is None:
        return None

    underlying = (
        product.underlying_asset.symbol.strip().upper()
        if product.underlying_asset and product.underlying_asset.symbol
        else (symbol.split("-")[1].strip().upper() if "-" in symbol else "")
    )
    if not underlying:
        return None

    tick = _to_dec(product.tick_size, _ZERO) if product.tick_size is not None else _ZERO
    cval = _to_dec(product.contract_value, _ZERO) if product.contract_value is not None else _ZERO
    settlement_dt = None
    if product.settlement_time:
        raw_s = product.settlement_time.strip()
        if raw_s.endswith(("Z", "z")):
            raw_s = f"{raw_s[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(raw_s)
            settlement_dt = (
                parsed.replace(tzinfo=timezone.utc)
                if parsed.tzinfo is None
                else parsed.astimezone(timezone.utc)
            )
        except ValueError:
            settlement_dt = None

    reduce_only = False
    if product.product_specs:
        reduce_only = bool(product.product_specs.get("only_reduce_only_orders_allowed"))
    min_qty, qty_step = _extract_product_step_limits(product.product_specs)

    return ContractSpec(
        symbol=product.symbol,
        underlying_symbol=underlying,
        instrument_kind=product.instrument_kind,
        tick_size=tick if tick > _ZERO else None,
        contract_value=cval if cval > _ZERO else None,
        min_quantity=min_qty,
        quantity_step=qty_step,
        is_tradable=product.is_tradable,
        reduce_only=reduce_only,
        settlement_time=settlement_dt,
    )


def _option_quote_from_ticker(ticker: DeltaTicker | None) -> OptionQuoteSnapshot | None:
    if ticker is None:
        return None
    quote_ts: datetime | None = None
    if ticker.timestamp and ticker.timestamp >= 1_000_000_000_000_000:
        try:
            quote_ts = datetime.fromtimestamp(ticker.timestamp / 1_000_000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            quote_ts = None
    oi = ticker.oi_contracts if ticker.oi_contracts is not None else ticker.oi
    is_tradable = (
        ticker.product_trading_status is None
        or ticker.product_trading_status.strip().lower() == "operational"
    )
    return OptionQuoteSnapshot(
        best_bid=_to_dec(ticker.quotes.best_bid) if (ticker.quotes and ticker.quotes.best_bid is not None) else None,
        best_ask=_to_dec(ticker.quotes.best_ask) if (ticker.quotes and ticker.quotes.best_ask is not None) else None,
        mark_price=_to_dec(ticker.mark_price) if ticker.mark_price is not None else None,
        oi_contracts=_to_dec(oi) if oi is not None else None,
        quote_timestamp=quote_ts,
        is_tradable=is_tradable,
        reduce_only=bool(ticker.oi_reduce_only_mode),
    )


class PaperTradingService:
    """Persistent virtual paper-trading engine with risk checks, partial exits, and recovery."""

    def __init__(
        self,
        *,
        database_manager: DatabaseManager | None = None,
        alert_service: AlertService | None = None,
        risk_config: RiskConfig | None = None,
        paper_config: PaperTradingConfig | None = None,
        utc_now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = database_manager
        self._alerts = alert_service
        self._risk_config = risk_config or RiskConfig()
        self._paper_config = paper_config or PaperTradingConfig()
        self._utc_now = utc_now_fn or _utc_now
        self._exec_lock = threading.RLock()

        # In-memory state mirror used when DB is disabled
        now = self._utc_now()
        self._mem_account = PaperAccountSummary(
            id="paper-account-default",
            account_key="default",
            starting_balance=self._paper_config.starting_balance,
            cash_balance=self._paper_config.starting_balance,
            equity=self._paper_config.starting_balance,
            realized_pnl=_ZERO,
            unrealized_pnl=_ZERO,
            total_funding_pnl=_ZERO,
            total_fees_paid=_ZERO,
            total_slippage_paid=_ZERO,
            daily_realized_pnl=_ZERO,
            daily_utc_date=now.date().isoformat(),
            open_positions_count=0,
            is_trading_paused=self._paper_config.is_trading_paused,
            updated_at=now,
        )
        self._mem_positions: dict[str, PaperPositionItem] = {}
        self._mem_orders: dict[str, PaperOrderItem] = {}
        self._mem_fills: list[PaperFillItem] = []
        self._mem_risk_events: list[RiskEventItem] = []
        self._mem_idempotency: dict[str, PaperExecutionOutcome] = {}
        self._position_qty_steps: dict[str, Decimal] = {}
        self._position_last_bar_ts: dict[str, datetime] = {}

    def _use_db(self) -> bool:
        """Return True when PostgreSQL persistence is active; raise on outage if DB enabled."""
        if self._db is None or not self._db.enabled:
            return False
        status = self._db.ensure_connected()
        if not status.connected:
            raise DatabaseUnavailableError(
                f"PostgreSQL unavailable ({status.last_error or status.status}); paper persistence halted"
            )
        return True

    def get_configs(self, *, fail_on_db_outage: bool = False) -> tuple[RiskConfig, PaperTradingConfig]:
        """Return active risk & paper configs (loading from DB if persisted)."""
        try:
            use_db = self._use_db()
        except DatabaseUnavailableError:
            if fail_on_db_outage:
                raise
            return self._risk_config, self._paper_config
        if use_db:
            assert self._db is not None
            try:
                with self._db.session() as session:
                    rec = session.scalar(
                        select(RiskConfigRecord).where(RiskConfigRecord.config_key == "default")
                    )
                    if rec is not None:
                        self._risk_config = RiskConfig.model_validate(rec.risk_json)
                        self._paper_config = PaperTradingConfig.model_validate(rec.paper_json)
            except DatabaseUnavailableError:
                if fail_on_db_outage:
                    raise
            except (SQLAlchemyError, ValueError, RuntimeError) as exc:
                logger.warning("Failed loading risk config from DB (%s)", type(exc).__name__)
        return self._risk_config, self._paper_config

    def update_configs(
        self,
        *,
        risk_config: RiskConfig | None = None,
        paper_config: PaperTradingConfig | None = None,
    ) -> tuple[RiskConfig, PaperTradingConfig]:
        """Validate and persist updated runtime risk & paper-trading settings."""
        with self._exec_lock:
            return self._update_configs_locked(
                risk_config=risk_config,
                paper_config=paper_config,
            )

    def _update_configs_locked(
        self,
        *,
        risk_config: RiskConfig | None = None,
        paper_config: PaperTradingConfig | None = None,
    ) -> tuple[RiskConfig, PaperTradingConfig]:
        if risk_config is not None:
            self._risk_config = risk_config
        if paper_config is not None:
            self._paper_config = paper_config
            self._mem_account.is_trading_paused = paper_config.is_trading_paused

        if self._use_db():
            assert self._db is not None
            now = _ensure_utc(self._utc_now())
            with self._db.session() as session:
                rec = session.scalar(
                    select(RiskConfigRecord).where(RiskConfigRecord.config_key == "default")
                )
                r_json = self._risk_config.model_dump(mode="json")
                p_json = self._paper_config.model_dump(mode="json")
                if rec is None:
                    rec = RiskConfigRecord(
                        config_key="default",
                        risk_json=r_json,
                        paper_json=p_json,
                        updated_at=now,
                    )
                    session.add(rec)
                else:
                    rec.risk_json = r_json
                    rec.paper_json = p_json
                    rec.updated_at = now
                acc = self._ensure_db_account(session, now, for_update=True)
                acc.is_trading_paused = self._paper_config.is_trading_paused
                session.flush()
        return self._risk_config, self._paper_config

    def _ensure_db_account(
        self,
        session: Session,
        now: datetime,
        *,
        for_update: bool = False,
    ) -> PaperAccountRecord:
        stmt = select(PaperAccountRecord).where(PaperAccountRecord.account_key == "default")
        if (
            for_update
            and session.bind is not None
            and session.bind.dialect.name == "postgresql"
        ):
            stmt = stmt.with_for_update()
        acc = session.scalar(stmt)
        today_str = now.date().isoformat()
        if acc is None:
            acc = PaperAccountRecord(
                account_key="default",
                starting_balance=self._paper_config.starting_balance,
                cash_balance=self._paper_config.starting_balance,
                realized_pnl=_ZERO,
                total_fees_paid=_ZERO,
                total_slippage_paid=_ZERO,
                daily_realized_pnl=_ZERO,
                daily_utc_date=today_str,
                is_trading_paused=self._paper_config.is_trading_paused,
                created_at=now,
                updated_at=now,
            )
            try:
                # SAVEPOINT: a concurrent writer (another process) may create the
                # singleton account first; fall back to its row, locked, if so.
                with session.begin_nested():
                    session.add(acc)
                    session.flush()
            except IntegrityError:
                acc = session.scalar(stmt)
                if acc is None:
                    raise
        elif acc.daily_utc_date != today_str:
            acc.daily_utc_date = today_str
            acc.daily_realized_pnl = _ZERO
            if acc.lockout_until is not None and _ensure_utc(acc.lockout_until) <= now:
                acc.lockout_until = None
            acc.updated_at = now
            session.flush()
        return acc

    def _position_from_record(self, rec: PaperPositionRecord) -> PaperPositionItem:
        targets = [PaperTargetItem.model_validate(t) for t in (rec.targets_json or [])]
        net_pnl = rec.realized_pnl + rec.unrealized_pnl
        realized_r: Decimal | None = None
        if rec.status == "CLOSED" and rec.initial_risk_amount > _ZERO:
            realized_r = (rec.realized_pnl / rec.initial_risk_amount).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
        return PaperPositionItem(
            id=rec.id,
            idempotency_key=rec.idempotency_key,
            symbol=rec.symbol,
            underlying_symbol=rec.underlying_symbol,
            instrument_kind=rec.instrument_kind,
            side=rec.side,  # type: ignore[arg-type]
            status=rec.status,  # type: ignore[arg-type]
            initial_quantity=rec.initial_quantity,
            remaining_quantity=rec.remaining_quantity,
            contract_value=rec.contract_value,
            tick_size=rec.tick_size,
            entry_price=rec.entry_price,
            mark_price=rec.mark_price,
            stop_loss=rec.stop_loss,
            targets=targets,
            next_target_index=rec.next_target_index,
            initial_risk_amount=rec.initial_risk_amount,
            realized_pnl=rec.realized_pnl,
            unrealized_pnl=rec.unrealized_pnl,
            funding_pnl=rec.funding_pnl,
            net_pnl=net_pnl,
            realized_r=realized_r,
            fees_paid=rec.fees_paid,
            slippage_paid=rec.slippage_paid,
            funding_interval_seconds=rec.funding_interval_seconds,
            last_funding_at=rec.last_funding_at,
            exit_reason=rec.exit_reason,
            opened_at=rec.opened_at,
            closed_at=rec.closed_at,
        )

    def _order_from_record(self, rec: PaperOrderRecord) -> PaperOrderItem:
        return PaperOrderItem(
            id=rec.id,
            idempotency_key=rec.idempotency_key,
            position_id=rec.position_id,
            evaluation_id=rec.evaluation_id,
            symbol=rec.symbol,
            side=rec.side,  # type: ignore[arg-type]
            order_type=rec.order_type,
            role=rec.role,
            requested_quantity=rec.requested_quantity,
            filled_quantity=rec.filled_quantity,
            limit_price=rec.limit_price,
            avg_fill_price=rec.avg_fill_price,
            stop_loss=rec.stop_loss,
            status=rec.status,
            rejection_reason=rec.rejection_reason,
            created_at=rec.created_at,
        )

    def _fill_from_record(self, rec: PaperFillRecord) -> PaperFillItem:
        return PaperFillItem(
            id=rec.id,
            order_id=rec.order_id,
            position_id=rec.position_id,
            fill_role=rec.fill_role,
            side=rec.side,
            base_price=rec.base_price,
            fill_price=rec.fill_price,
            quantity=rec.quantity,
            fee_amount=rec.fee_amount,
            slippage_amount=rec.slippage_amount,
            realized_pnl=rec.realized_pnl,
            reason=rec.reason,
            fill_timestamp=rec.fill_timestamp,
        )

    def _ensure_mem_account_day(self, now: datetime) -> None:
        today = now.date().isoformat()
        if self._mem_account.daily_utc_date != today:
            self._mem_account.daily_utc_date = today
            self._mem_account.daily_realized_pnl = _ZERO
        if self._mem_account.lockout_until is not None and self._mem_account.lockout_until <= now:
            self._mem_account.lockout_until = None

    def _trim_mem_caches(self) -> None:
        """Bound in-memory paper-trading records while preserving all OPEN positions."""
        if len(self._mem_positions) > 1000:
            closed_ids = [
                pid
                for pid, p in sorted(
                    self._mem_positions.items(),
                    key=lambda kv: kv[1].closed_at or kv[1].opened_at,
                )
                if p.status == "CLOSED"
            ]
            excess = len(self._mem_positions) - 1000
            for pid in closed_ids[:excess]:
                self._mem_positions.pop(pid, None)
                self._position_qty_steps.pop(pid, None)
                self._position_last_bar_ts.pop(pid, None)
        if len(self._mem_orders) > 1000:
            old_order_ids = list(self._mem_orders.keys())[: len(self._mem_orders) - 1000]
            for oid in old_order_ids:
                self._mem_orders.pop(oid, None)
        if len(self._mem_fills) > 2000:
            self._mem_fills = self._mem_fills[:2000]
        if len(self._mem_idempotency) > 1000:
            old_keys = list(self._mem_idempotency.keys())[: len(self._mem_idempotency) - 1000]
            for k in old_keys:
                self._mem_idempotency.pop(k, None)

    def get_account_summary(self) -> PaperAccountSummary:
        now = _ensure_utc(self._utc_now())
        if not self._use_db():
            self._ensure_mem_account_day(now)
            open_pos = [p for p in self._mem_positions.values() if p.status == "OPEN"]
            unrealized = sum((p.unrealized_pnl for p in open_pos), _ZERO)
            self._mem_account.unrealized_pnl = unrealized
            self._mem_account.equity = self._mem_account.cash_balance + unrealized
            self._mem_account.open_positions_count = len(open_pos)
            self._mem_account.updated_at = now
            return self._mem_account

        assert self._db is not None
        with self._db.session() as session:
            acc = self._ensure_db_account(session, now)
            open_pos = list(
                session.scalars(
                    select(PaperPositionRecord).where(
                        PaperPositionRecord.account_id == acc.id,
                        PaperPositionRecord.status == "OPEN",
                    )
                )
            )
            unrealized = sum((p.unrealized_pnl for p in open_pos), _ZERO)
            return PaperAccountSummary(
                id=acc.id,
                account_key=acc.account_key,
                starting_balance=acc.starting_balance,
                cash_balance=acc.cash_balance,
                equity=acc.cash_balance + unrealized,
                realized_pnl=acc.realized_pnl,
                unrealized_pnl=unrealized,
                total_funding_pnl=acc.total_funding_pnl,
                total_fees_paid=acc.total_fees_paid,
                total_slippage_paid=acc.total_slippage_paid,
                daily_realized_pnl=acc.daily_realized_pnl,
                daily_utc_date=acc.daily_utc_date,
                open_positions_count=len(open_pos),
                last_trade_at=acc.last_trade_at,
                last_loss_at=acc.last_loss_at,
                lockout_until=acc.lockout_until,
                is_trading_paused=acc.is_trading_paused,
                updated_at=acc.updated_at,
            )

    def reset_account(self, *, starting_balance: Decimal | None = None) -> PaperAccountSummary:
        """Reset virtual balance and clear open paper positions (paper simulation only)."""
        with self._exec_lock:
            return self._reset_account_locked(starting_balance=starting_balance)

    def _reset_account_locked(
        self, *, starting_balance: Decimal | None = None
    ) -> PaperAccountSummary:
        now = _ensure_utc(self._utc_now())
        bal = starting_balance if starting_balance and starting_balance > _ZERO else self._paper_config.starting_balance
        if starting_balance and starting_balance > _ZERO:
            self._paper_config = self._paper_config.model_copy(update={"starting_balance": bal})

        if not self._use_db():
            self._mem_positions.clear()
            self._mem_orders.clear()
            self._mem_fills.clear()
            self._mem_idempotency.clear()
            self._position_qty_steps.clear()
            self._position_last_bar_ts.clear()
            self._mem_account = PaperAccountSummary(
                id="paper-account-default",
                account_key="default",
                starting_balance=bal,
                cash_balance=bal,
                equity=bal,
                realized_pnl=_ZERO,
                unrealized_pnl=_ZERO,
                total_funding_pnl=_ZERO,
                total_fees_paid=_ZERO,
                total_slippage_paid=_ZERO,
                daily_realized_pnl=_ZERO,
                daily_utc_date=now.date().isoformat(),
                open_positions_count=0,
                is_trading_paused=self._paper_config.is_trading_paused,
                updated_at=now,
            )
            return self._mem_account

        assert self._db is not None
        with self._db.session() as session:
            acc = self._ensure_db_account(session, now, for_update=True)
            open_pos = list(
                session.scalars(
                    select(PaperPositionRecord).where(
                        PaperPositionRecord.account_id == acc.id,
                        PaperPositionRecord.status == "OPEN",
                    )
                )
            )
            for pos in open_pos:
                pos.status = "CLOSED"
                pos.exit_reason = "ACCOUNT_RESET"
                pos.closed_at = now
                pos.unrealized_pnl = _ZERO
                if pos.journal_entry_id:
                    journal = session.scalar(
                        select(TradeJournalRecord).where(
                            TradeJournalRecord.id == pos.journal_entry_id
                        )
                    )
                    if journal is not None and journal.execution_status == "OPEN":
                        journal.execution_status = "CLOSED"
                        journal.outcome = "CLOSED"
                        journal.exit_reason = "ACCOUNT_RESET"
                        journal.exit_timestamp = now
            self._position_qty_steps.clear()
            self._position_last_bar_ts.clear()
            acc.starting_balance = bal
            acc.cash_balance = bal
            acc.realized_pnl = _ZERO
            acc.total_funding_pnl = _ZERO
            acc.total_fees_paid = _ZERO
            acc.total_slippage_paid = _ZERO
            acc.daily_realized_pnl = _ZERO
            acc.daily_utc_date = now.date().isoformat()
            acc.last_trade_at = None
            acc.last_loss_at = None
            acc.lockout_until = None
            acc.updated_at = now
            session.flush()
        return self.get_account_summary()

    def _record_risk_event(
        self,
        *,
        event_type: str,
        severity: str,
        symbol: str,
        evaluation_id: str | None,
        approved: bool,
        reason: str,
        details: dict[str, Any] | None,
        now: datetime,
        session: Session | None = None,
    ) -> None:
        ev = RiskEventItem(
            id=str(uuid.uuid4()),
            event_type=event_type,
            severity=severity,
            symbol=symbol,
            evaluation_id=evaluation_id,
            approved=approved,
            reason=reason,
            details=details,
            created_at=now,
        )
        self._mem_risk_events.insert(0, ev)
        if len(self._mem_risk_events) > 500:
            self._mem_risk_events = self._mem_risk_events[:500]

        if session is not None:
            session.add(
                RiskEventRecord(
                    event_type=event_type,
                    severity=severity,
                    symbol=symbol,
                    evaluation_id=evaluation_id,
                    approved=approved,
                    reason=reason,
                    details_json=details,
                    created_at=now,
                )
            )
        elif self._db is not None and self._db.enabled:
            try:
                if self._db.ensure_connected().connected:
                    with self._db.session() as db_sess:
                        db_sess.add(
                            RiskEventRecord(
                                event_type=event_type,
                                severity=severity,
                                symbol=symbol,
                                evaluation_id=evaluation_id,
                                approved=approved,
                                reason=reason,
                                details_json=details,
                                created_at=now,
                            )
                        )
            except (SQLAlchemyError, RuntimeError) as exc:
                logger.warning("Risk event DB insert skipped (%s)", type(exc).__name__)

        if not approved and session is None and self._alerts is not None:
            self._alerts.raise_alert(
                alert_key=f"risk:{symbol}:{event_type}",
                category="RISK",
                severity="WARNING",
                symbol=symbol,
                title=f"Risk Gate Blocked {symbol}",
                message=reason,
                metadata=details,
            )

    def _build_account_snapshot(
        self,
        *,
        session: Session | None,
        now: datetime,
    ) -> RiskAccountSnapshot:
        if session is None:
            self._ensure_mem_account_day(now)
            open_pos = [p for p in self._mem_positions.values() if p.status == "OPEN"]
            unrealized = sum((p.unrealized_pnl for p in open_pos), _ZERO)
            exposures = [
                OpenPositionExposure(
                    symbol=p.symbol,
                    underlying_symbol=p.underlying_symbol,
                    instrument_kind=InstrumentKind(p.instrument_kind)
                    if p.instrument_kind in {k.value for k in InstrumentKind}
                    else InstrumentKind.PERPETUAL,
                    notional_exposure=p.mark_price * p.remaining_quantity * p.contract_value,
                )
                for p in open_pos
            ]
            return RiskAccountSnapshot(
                equity=self._mem_account.cash_balance + unrealized,
                available_cash=self._mem_account.cash_balance,
                daily_realized_pnl=self._mem_account.daily_realized_pnl,
                open_positions=exposures,
                last_trade_at=self._mem_account.last_trade_at,
                last_loss_at=self._mem_account.last_loss_at,
                lockout_until=self._mem_account.lockout_until,
                utc_date=self._mem_account.daily_utc_date,
            )

        acc = self._ensure_db_account(session, now)
        open_pos = list(
            session.scalars(
                select(PaperPositionRecord).where(
                    PaperPositionRecord.account_id == acc.id,
                    PaperPositionRecord.status == "OPEN",
                )
            )
        )
        unrealized = sum((p.unrealized_pnl for p in open_pos), _ZERO)
        exposures = [
            OpenPositionExposure(
                symbol=p.symbol,
                underlying_symbol=p.underlying_symbol,
                instrument_kind=InstrumentKind(p.instrument_kind)
                if p.instrument_kind in {k.value for k in InstrumentKind}
                else InstrumentKind.PERPETUAL,
                notional_exposure=p.mark_price * p.remaining_quantity * p.contract_value,
            )
            for p in open_pos
        ]
        return RiskAccountSnapshot(
            equity=acc.cash_balance + unrealized,
            available_cash=acc.cash_balance,
            daily_realized_pnl=acc.daily_realized_pnl,
            open_positions=exposures,
            last_trade_at=acc.last_trade_at,
            last_loss_at=acc.last_loss_at,
            lockout_until=acc.lockout_until,
            utc_date=acc.daily_utc_date,
        )

    def execute_proposal(
        self,
        *,
        idempotency_key: str,
        symbol: str,
        direction: Literal["LONG", "SHORT"],
        entry_price: Decimal,
        stop_loss: Decimal,
        targets: list[dict[str, Any]],
        product: DeltaProduct | None = None,
        ticker: DeltaTicker | None = None,
        evaluation_id: str | None = None,
        setup: TradeSetup | None = None,
        requested_quantity: Decimal | None = None,
        fallback_kind: InstrumentKind = InstrumentKind.PERPETUAL,
        strategy_name: str = "tradosphere_mtf_liquidity_sweep",
        strategy_version: str = "1.0.0",
        strategy_config: StrategyConfig | None = None,
        market_price: Decimal | None = None,
    ) -> PaperExecutionOutcome:
        """Validate risk and simulate an idempotent virtual paper entry fill."""
        with self._exec_lock:
            return self._execute_proposal_locked(
                idempotency_key=idempotency_key,
                symbol=symbol,
                direction=direction,
                entry_price=entry_price,
                stop_loss=stop_loss,
                targets=targets,
                product=product,
                ticker=ticker,
                evaluation_id=evaluation_id,
                setup=setup,
                requested_quantity=requested_quantity,
                fallback_kind=fallback_kind,
                strategy_name=strategy_name,
                strategy_version=strategy_version,
                strategy_config=strategy_config,
                market_price=market_price,
            )

    def _execute_proposal_locked(
        self,
        *,
        idempotency_key: str,
        symbol: str,
        direction: Literal["LONG", "SHORT"],
        entry_price: Decimal,
        stop_loss: Decimal,
        targets: list[dict[str, Any]],
        product: DeltaProduct | None = None,
        ticker: DeltaTicker | None = None,
        evaluation_id: str | None = None,
        setup: TradeSetup | None = None,
        requested_quantity: Decimal | None = None,
        fallback_kind: InstrumentKind = InstrumentKind.PERPETUAL,
        strategy_name: str = "tradosphere_mtf_liquidity_sweep",
        strategy_version: str = "1.0.0",
        strategy_config: StrategyConfig | None = None,
        market_price: Decimal | None = None,
    ) -> PaperExecutionOutcome:
        clean_key = _bound_prefixed_key("", idempotency_key.strip(), max_len=128)
        clean_sym = symbol.strip()
        try:
            use_db = self._use_db()
            risk_cfg, paper_cfg = self.get_configs(fail_on_db_outage=True)
        except DatabaseUnavailableError as exc:
            decision = RiskDecision(
                approved=False,
                symbol=clean_sym,
                direction=direction,
                rejection_reasons=[
                    f"PostgreSQL unavailable; paper trading execution halted to prevent split-brain state ({type(exc).__name__})"
                ],
            )
            return PaperExecutionOutcome(
                executed=False,
                risk_decision=decision,
                message=decision.rejection_reasons[0],
            )
        now = _ensure_utc(self._utc_now())

        if not use_db and clean_key in self._mem_idempotency:
            prev = self._mem_idempotency[clean_key]
            return prev.model_copy(update={"idempotent_replay": True})

        if use_db:
            assert self._db is not None
            with self._db.session() as replay_session:
                existing_order = replay_session.scalar(
                    select(PaperOrderRecord).where(
                        PaperOrderRecord.idempotency_key == clean_key
                    )
                )
                if existing_order is not None:
                    pos_rec = (
                        replay_session.scalar(
                            select(PaperPositionRecord).where(
                                PaperPositionRecord.id == existing_order.position_id
                            )
                        )
                        if existing_order.position_id
                        else None
                    )
                    fill_recs = list(
                        replay_session.scalars(
                            select(PaperFillRecord)
                            .where(PaperFillRecord.order_id == existing_order.id)
                            .order_by(PaperFillRecord.fill_timestamp.asc())
                        )
                    )
                    return PaperExecutionOutcome(
                        executed=existing_order.status == "FILLED",
                        idempotent_replay=True,
                        risk_decision=RiskDecision(
                            approved=existing_order.status == "FILLED",
                            symbol=clean_sym,
                            direction=direction,
                            computed_quantity=existing_order.filled_quantity,
                            effective_entry_price=existing_order.avg_fill_price,
                            effective_stop_loss=existing_order.stop_loss,
                            rejection_reasons=(
                                [existing_order.rejection_reason]
                                if existing_order.rejection_reason
                                else []
                            ),
                        ),
                        order=self._order_from_record(existing_order),
                        position=self._position_from_record(pos_rec) if pos_rec else None,
                        fills=[self._fill_from_record(f) for f in fill_recs],
                        message="Idempotent replay of existing paper order",
                    )

        if paper_cfg.is_trading_paused:
            decision = RiskDecision(
                approved=False,
                symbol=clean_sym,
                direction=direction,
                rejection_reasons=["Paper trading execution is currently paused"],
            )
            return PaperExecutionOutcome(
                executed=False,
                risk_decision=decision,
                message="Paper trading is paused",
            )

        spec = _contract_spec_from_product(
            symbol=clean_sym,
            product=product,
        )
        opt_quote = (
            _option_quote_from_ticker(ticker)
            if spec is not None
            and spec.instrument_kind in {InstrumentKind.CALL_OPTION, InstrumentKind.PUT_OPTION}
            else None
        )
        planned_limit_price = entry_price
        is_option = spec is not None and spec.instrument_kind in {
            InstrumentKind.CALL_OPTION,
            InstrumentKind.PUT_OPTION,
        }
        if market_price is not None and not is_option:
            # Shared fill model (app.execution.fill_model): the entry is a limit order.
            # It fills only when the live executable price has reached the limit, and
            # then at that market price (never at a stale planned price).
            market_fill_base = marketable_limit_fill_price(
                direction, entry_price, _to_dec(market_price)
            )
            if market_fill_base is None:
                reason = (
                    f"Limit entry {entry_price} not reached: live {direction} executable "
                    f"price is {market_price}; no paper fill"
                )
                return PaperExecutionOutcome(
                    executed=False,
                    risk_decision=RiskDecision(
                        approved=False,
                        symbol=clean_sym,
                        direction=direction,
                        rejection_reasons=[reason],
                    ),
                    message=reason,
                )
            entry_price = market_fill_base
        first_target_price = _to_dec(targets[0]["price"]) if targets else None
        underlying_sym = (
            spec.underlying_symbol
            if spec is not None
            else (
                clean_sym.split("-")[1].strip().upper()
                if "-" in clean_sym
                else (clean_sym.replace("USD", "").replace("USDT", "") or clean_sym)
            )
        )
        proposal = RiskTradeProposal(
            symbol=clean_sym,
            underlying_symbol=underlying_sym,
            direction=direction,
            entry_price=entry_price,
            stop_loss=stop_loss,
            target_price=first_target_price,
            evaluation_time=now,
            contract_spec=spec,
            option_quote=opt_quote,
            requested_quantity=requested_quantity,
        )

        if not use_db:
            if clean_key in self._mem_idempotency:
                prev = self._mem_idempotency[clean_key]
                return prev.model_copy(update={"idempotent_replay": True})

            account_snap = self._build_account_snapshot(session=None, now=now)
            decision = evaluate_trade_risk(
                proposal=proposal, account=account_snap, config=risk_cfg
            )
            if decision.trigger_lockout:
                self._mem_account.lockout_until = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
            if not decision.approved:
                reason = "; ".join(decision.rejection_reasons)
                self._record_risk_event(
                    event_type="RISK_REJECTED",
                    severity="WARNING",
                    symbol=clean_sym,
                    evaluation_id=evaluation_id,
                    approved=False,
                    reason=reason,
                    details=decision.model_dump(mode="json"),
                    now=now,
                    session=None,
                )
                outcome = PaperExecutionOutcome(
                    executed=False,
                    risk_decision=decision,
                    message=reason,
                )
                self._mem_idempotency[clean_key] = outcome
                self._trim_mem_caches()
                return outcome

            assert decision.effective_entry_price is not None
            assert decision.effective_stop_loss is not None
            tick = spec.tick_size or Decimal("0.1")
            cval = spec.contract_value or Decimal("0.001")
            side_action: Literal["BUY", "SELL"] = "BUY" if direction == "LONG" else "SELL"
            fill_price, slip_per_unit = _apply_slippage(
                base_price=decision.effective_entry_price,
                trade_action=side_action,
                slippage_bps=paper_cfg.slippage_bps,
                tick_size=tick,
            )
            qty = decision.computed_quantity
            notional = fill_price * qty * cval
            fee_amount = notional * paper_cfg.fee_rate
            slip_amount = slip_per_unit * qty * cval

            self._mem_account.cash_balance -= fee_amount
            self._mem_account.realized_pnl -= fee_amount
            self._mem_account.daily_realized_pnl -= fee_amount
            self._mem_account.total_fees_paid += fee_amount
            self._mem_account.total_slippage_paid += slip_amount
            self._mem_account.last_trade_at = now
            self._mem_account.updated_at = now

            pos_id = str(uuid.uuid4())
            ord_id = str(uuid.uuid4())
            fill_id = str(uuid.uuid4())
            norm_targets = [
                PaperTargetItem(
                    label=str(t.get("label", f"tp_{idx + 1}")),
                    price=_to_dec(t["price"]),
                    risk_reward=_to_dec(t.get("risk_reward"))
                    if t.get("risk_reward") is not None
                    else None,
                    hit=False,
                )
                for idx, t in enumerate(targets)
            ]
            funding_interval = (
                extract_funding_interval_seconds(product.product_specs if product is not None else None)
                if spec.instrument_kind == InstrumentKind.PERPETUAL
                else 0
            )
            position = PaperPositionItem(
                id=pos_id,
                idempotency_key=clean_key,
                symbol=clean_sym,
                underlying_symbol=spec.underlying_symbol,
                instrument_kind=spec.instrument_kind.value,
                side=direction,
                status="OPEN",
                initial_quantity=qty,
                remaining_quantity=qty,
                contract_value=cval,
                tick_size=tick,
                entry_price=fill_price,
                mark_price=fill_price,
                stop_loss=decision.effective_stop_loss,
                targets=norm_targets,
                next_target_index=0,
                initial_risk_amount=decision.risk_amount,
                realized_pnl=-fee_amount,
                unrealized_pnl=_ZERO,
                funding_pnl=_ZERO,
                net_pnl=-fee_amount,
                fees_paid=fee_amount,
                slippage_paid=slip_amount,
                funding_interval_seconds=funding_interval,
                last_funding_at=now,
                opened_at=now,
            )
            order = PaperOrderItem(
                id=ord_id,
                idempotency_key=clean_key,
                position_id=pos_id,
                evaluation_id=evaluation_id,
                symbol=clean_sym,
                side=direction,
                order_type="SIMULATED_ENTRY",
                role="ENTRY",
                requested_quantity=qty,
                filled_quantity=qty,
                limit_price=planned_limit_price,
                avg_fill_price=fill_price,
                stop_loss=decision.effective_stop_loss,
                status="FILLED",
                created_at=now,
            )
            fill = PaperFillItem(
                id=fill_id,
                order_id=ord_id,
                position_id=pos_id,
                fill_role="ENTRY",
                side=side_action,
                base_price=decision.effective_entry_price,
                fill_price=fill_price,
                quantity=qty,
                fee_amount=fee_amount,
                slippage_amount=slip_amount,
                realized_pnl=_ZERO,
                reason="PAPER_ENTRY",
                fill_timestamp=now,
            )
            self._mem_positions[pos_id] = position
            self._position_qty_steps[pos_id] = spec.quantity_step if spec is not None else Decimal("1")
            self._mem_orders[ord_id] = order
            self._mem_fills.insert(0, fill)
            self._record_risk_event(
                event_type="RISK_APPROVED",
                severity="INFO",
                symbol=clean_sym,
                evaluation_id=evaluation_id,
                approved=True,
                reason=f"Approved {direction} {qty} {clean_sym} @ {fill_price}",
                details=decision.model_dump(mode="json"),
                now=now,
            )
            outcome = PaperExecutionOutcome(
                executed=True,
                risk_decision=decision,
                order=order,
                position=position,
                fills=[fill],
                message=f"Executed paper {direction} {qty} {clean_sym} @ {fill_price}",
            )
            self._mem_idempotency[clean_key] = outcome
            self._trim_mem_caches()
            return outcome

        assert self._db is not None
        with self._db.session() as session:
            acc = self._ensure_db_account(session, now, for_update=True)
            existing_order = session.scalar(
                select(PaperOrderRecord).where(
                    PaperOrderRecord.idempotency_key == clean_key
                )
            )
            if existing_order is not None:
                pos_rec = (
                    session.scalar(
                        select(PaperPositionRecord).where(
                            PaperPositionRecord.id == existing_order.position_id
                        )
                    )
                    if existing_order.position_id
                    else None
                )
                fill_recs = list(
                    session.scalars(
                        select(PaperFillRecord)
                        .where(PaperFillRecord.order_id == existing_order.id)
                        .order_by(PaperFillRecord.fill_timestamp.asc())
                    )
                )
                return PaperExecutionOutcome(
                    executed=existing_order.status == "FILLED",
                    idempotent_replay=True,
                    risk_decision=RiskDecision(
                        approved=existing_order.status == "FILLED",
                        symbol=clean_sym,
                        direction=direction,
                        computed_quantity=existing_order.filled_quantity,
                        effective_entry_price=existing_order.avg_fill_price,
                        effective_stop_loss=existing_order.stop_loss,
                        rejection_reasons=(
                            [existing_order.rejection_reason]
                            if existing_order.rejection_reason
                            else []
                        ),
                    ),
                    order=self._order_from_record(existing_order),
                    position=self._position_from_record(pos_rec) if pos_rec else None,
                    fills=[self._fill_from_record(f) for f in fill_recs],
                    message="Idempotent replay of existing paper order",
                )

            account_snap = self._build_account_snapshot(session=session, now=now)
            decision = evaluate_trade_risk(
                proposal=proposal, account=account_snap, config=risk_cfg
            )

            if decision.trigger_lockout:
                acc.lockout_until = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )

            if not decision.approved:
                reason = "; ".join(decision.rejection_reasons)
                rejected_order = PaperOrderRecord(
                    idempotency_key=clean_key,
                    account_id=acc.id,
                    evaluation_id=evaluation_id,
                    symbol=clean_sym,
                    side=direction,
                    order_type="SIMULATED_ENTRY",
                    role="ENTRY",
                    requested_quantity=requested_quantity or _ZERO,
                    filled_quantity=_ZERO,
                    limit_price=entry_price,
                    stop_loss=stop_loss,
                    targets_json=targets,
                    status="REJECTED",
                    rejection_reason=reason,
                    created_at=now,
                    updated_at=now,
                )
                session.add(rejected_order)
                session.flush()
                self._record_risk_event(
                    event_type="RISK_REJECTED",
                    severity="WARNING",
                    symbol=clean_sym,
                    evaluation_id=evaluation_id,
                    approved=False,
                    reason=reason,
                    details=decision.model_dump(mode="json"),
                    now=now,
                    session=session,
                )
                rejected_outcome = PaperExecutionOutcome(
                    executed=False,
                    risk_decision=decision,
                    order=self._order_from_record(rejected_order),
                    message=reason,
                )
            else:
                assert decision.effective_entry_price is not None
                assert decision.effective_stop_loss is not None
                tick = spec.tick_size or Decimal("0.1")
                cval = spec.contract_value or Decimal("0.001")
                side_action: Literal["BUY", "SELL"] = "BUY" if direction == "LONG" else "SELL"
                fill_price, slip_per_unit = _apply_slippage(
                    base_price=decision.effective_entry_price,
                    trade_action=side_action,
                    slippage_bps=paper_cfg.slippage_bps,
                    tick_size=tick,
                )
                qty = decision.computed_quantity
                notional = fill_price * qty * cval
                fee_amount = notional * paper_cfg.fee_rate
                slip_amount = slip_per_unit * qty * cval

                instrument = MarketDataRepository.upsert_instrument(
                    session,
                    symbol=clean_sym,
                    instrument_kind=spec.instrument_kind,
                    product=product,
                )
                strat_def, strat_cfg = StrategyRepository.ensure_strategy_and_config(
                    session,
                    name=strategy_name,
                    version=strategy_version,
                    config=strategy_config or StrategyConfig(),
                )
                resolved_eval_id = evaluation_id
                if resolved_eval_id is None and setup is not None:
                    ev_rec = StrategyRepository.record_evaluation(
                        session,
                        setup,
                        strategy_name=strategy_name,
                        strategy_version=strategy_version,
                        strategy_config=strategy_config,
                    )
                    resolved_eval_id = ev_rec.id
                elif resolved_eval_id is None:
                    manual_ev_rec = StrategyRepository.record_evaluation(
                        session,
                        TradeSetup(
                            instrument=clean_sym,
                            market_type=spec.instrument_kind,
                            is_underlying_only=spec.instrument_kind
                            not in {InstrumentKind.CALL_OPTION, InstrumentKind.PUT_OPTION},
                            direction=direction,
                            relevant_timeframe="15m",
                            setup_timestamp=now,
                            data_quality={
                                "is_valid": True,
                                "evaluation_time": now,
                                "rejection_reasons": [],
                            },
                            rejection_reasons=[],
                        ),
                        strategy_name="paper_manual",
                        strategy_version="1.0.0",
                        evaluation_key=_bound_prefixed_key("manual:", clean_key, 128),
                    )
                    resolved_eval_id = manual_ev_rec.id

                norm_targets = [
                    {
                        "label": str(t.get("label", f"tp_{idx + 1}")),
                        "price": str(_to_dec(t["price"])),
                        "risk_reward": str(t["risk_reward"])
                        if t.get("risk_reward") is not None
                        else None,
                        "hit": False,
                    }
                    for idx, t in enumerate(targets)
                ]

                first_tgt = norm_targets[0] if norm_targets else None
                journal = TradeJournalRecord(
                    idempotency_key=_bound_prefixed_key("paper:", clean_key, 128),
                    evaluation_id=resolved_eval_id,
                    strategy_id=strat_def.id,
                    strategy_config_id=strat_cfg.id,
                    instrument_id=instrument.id,
                    execution_mode="paper",
                    journal_code=f"PAPER-{clean_sym}-{int(now.timestamp())}",
                    timeframe=setup.relevant_timeframe if (setup and setup.relevant_timeframe) else "15m",
                    signal_timestamp=now,
                    direction=direction,
                    execution_status="OPEN",
                    outcome="OPEN",
                    entry_zone_low=decision.effective_entry_price,
                    entry_zone_high=decision.effective_entry_price,
                    planned_entry_price=decision.effective_entry_price,
                    stop_loss=decision.effective_stop_loss,
                    selected_target_label=first_tgt["label"] if first_tgt else None,
                    selected_target_price=_to_dec(first_tgt["price"]) if first_tgt else None,
                    planned_risk_reward=decision.planned_risk_reward,
                    entry_fill_timestamp=now,
                    entry_fill_price=fill_price,
                    quantity=qty,
                    fees=fee_amount,
                    slippage_cost=slip_amount,
                    gross_pnl=_ZERO,
                    net_pnl=-fee_amount,
                    rejection_reasons_json=[],
                    created_at=now,
                )
                session.add(journal)
                session.flush()
                session.add(
                    TradeFillRecord(
                        journal_entry_id=journal.id,
                        fill_role="ENTRY",
                        side=side_action,
                        fill_timestamp=now,
                        base_price=decision.effective_entry_price,
                        fill_price=fill_price,
                        quantity=qty,
                        fee_amount=fee_amount,
                        slippage_amount=slip_amount,
                        reason="PAPER_ENTRY",
                    )
                )

                funding_interval = (
                    extract_funding_interval_seconds(
                        product.product_specs if product is not None else None
                    )
                    if spec.instrument_kind == InstrumentKind.PERPETUAL
                    else 0
                )
                position = PaperPositionRecord(
                    idempotency_key=clean_key,
                    account_id=acc.id,
                    instrument_id=instrument.id,
                    evaluation_id=resolved_eval_id,
                    journal_entry_id=journal.id,
                    symbol=clean_sym,
                    underlying_symbol=spec.underlying_symbol,
                    instrument_kind=spec.instrument_kind.value,
                    side=direction,
                    status="OPEN",
                    initial_quantity=qty,
                    remaining_quantity=qty,
                    contract_value=cval,
                    tick_size=tick,
                    entry_price=fill_price,
                    mark_price=fill_price,
                    stop_loss=decision.effective_stop_loss,
                    targets_json=norm_targets,
                    next_target_index=0,
                    initial_risk_amount=decision.risk_amount,
                    realized_pnl=-fee_amount,
                    unrealized_pnl=_ZERO,
                    fees_paid=fee_amount,
                    slippage_paid=slip_amount,
                    funding_pnl=_ZERO,
                    funding_interval_seconds=funding_interval,
                    last_funding_at=now,
                    opened_at=now,
                    updated_at=now,
                )
                session.add(position)
                session.flush()

                order = PaperOrderRecord(
                    idempotency_key=clean_key,
                    account_id=acc.id,
                    position_id=position.id,
                    evaluation_id=resolved_eval_id,
                    symbol=clean_sym,
                    side=direction,
                    order_type="SIMULATED_ENTRY",
                    role="ENTRY",
                    requested_quantity=qty,
                    filled_quantity=qty,
                    limit_price=planned_limit_price,
                    avg_fill_price=fill_price,
                    stop_loss=decision.effective_stop_loss,
                    targets_json=norm_targets,
                    status="FILLED",
                    created_at=now,
                    updated_at=now,
                )
                session.add(order)
                session.flush()

                fill = PaperFillRecord(
                    order_id=order.id,
                    position_id=position.id,
                    fill_role="ENTRY",
                    side=side_action,
                    base_price=decision.effective_entry_price,
                    fill_price=fill_price,
                    quantity=qty,
                    fee_amount=fee_amount,
                    slippage_amount=slip_amount,
                    realized_pnl=_ZERO,
                    reason="PAPER_ENTRY",
                    fill_timestamp=now,
                )
                session.add(fill)

                acc.cash_balance -= fee_amount
                acc.realized_pnl -= fee_amount
                acc.daily_realized_pnl -= fee_amount
                acc.total_fees_paid += fee_amount
                acc.total_slippage_paid += slip_amount
                acc.last_trade_at = now
                acc.updated_at = now
                self._position_qty_steps[position.id] = (
                    spec.quantity_step if spec is not None else Decimal("1")
                )
                self._record_risk_event(
                    event_type="RISK_APPROVED",
                    severity="INFO",
                    symbol=clean_sym,
                    evaluation_id=evaluation_id,
                    approved=True,
                    reason=f"Approved {direction} {qty} {clean_sym} @ {fill_price}",
                    details=decision.model_dump(mode="json"),
                    now=now,
                    session=session,
                )
                session.flush()

                pos_item = self._position_from_record(position)
                ord_item = self._order_from_record(order)
                fill_item = self._fill_from_record(fill)
                rejected_outcome = None

        if rejected_outcome is not None:
            if self._alerts is not None:
                self._alerts.raise_alert(
                    alert_key=f"risk:{clean_sym}:RISK_REJECTED",
                    category="RISK",
                    severity="WARNING",
                    symbol=clean_sym,
                    title=f"Risk Gate Blocked {clean_sym}",
                    message=rejected_outcome.message,
                    metadata=decision.model_dump(mode="json"),
                )
            return rejected_outcome

        return PaperExecutionOutcome(
            executed=True,
            risk_decision=decision,
            order=ord_item,
            position=pos_item,
            fills=[fill_item],
            message=f"Executed paper {direction} {qty} {clean_sym} @ {fill_price}",
        )

    def _apply_exit_slice_mem(
        self,
        *,
        pos: PaperPositionItem,
        exit_qty: Decimal,
        base_price: Decimal,
        fill_role: str,
        reason: str,
        now: datetime,
        paper_cfg: PaperTradingConfig | None = None,
    ) -> PaperPositionItem:
        if paper_cfg is None:
            _, paper_cfg = self.get_configs()
        exit_action: Literal["BUY", "SELL"] = "SELL" if pos.side == "LONG" else "BUY"
        fill_price, slip_per_unit = _apply_slippage(
            base_price=base_price,
            trade_action=exit_action,
            slippage_bps=paper_cfg.slippage_bps,
            tick_size=pos.tick_size,
        )
        gross_slice = _compute_unrealized_pnl(
            side=pos.side,
            entry_price=pos.entry_price,
            mark_price=fill_price,
            quantity=exit_qty,
            contract_value=pos.contract_value,
        )
        fee_amount = fill_price * exit_qty * pos.contract_value * paper_cfg.fee_rate
        slip_amount = slip_per_unit * exit_qty * pos.contract_value
        net_slice = gross_slice - fee_amount

        remaining = pos.remaining_quantity - exit_qty
        closed = remaining <= _ZERO
        unrealized = (
            _ZERO
            if closed
            else _compute_unrealized_pnl(
                side=pos.side,
                entry_price=pos.entry_price,
                mark_price=fill_price,
                quantity=remaining,
                contract_value=pos.contract_value,
            )
        )
        new_realized = pos.realized_pnl + net_slice
        realized_r: Decimal | None = None
        if closed and pos.initial_risk_amount > _ZERO:
            realized_r = (new_realized / pos.initial_risk_amount).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )

        updated = pos.model_copy(
            update={
                "remaining_quantity": max(_ZERO, remaining),
                "mark_price": fill_price,
                "realized_pnl": new_realized,
                "unrealized_pnl": unrealized,
                "net_pnl": new_realized + unrealized,
                "realized_r": realized_r,
                "fees_paid": pos.fees_paid + fee_amount,
                "slippage_paid": pos.slippage_paid + slip_amount,
                "status": "CLOSED" if closed else "OPEN",
                "exit_reason": reason if closed else pos.exit_reason,
                "closed_at": now if closed else None,
            }
        )
        self._mem_positions[pos.id] = updated

        ord_id = str(uuid.uuid4())
        fill_id = str(uuid.uuid4())
        self._mem_orders[ord_id] = PaperOrderItem(
            id=ord_id,
            idempotency_key=f"exit:{pos.id}:{fill_role}:{int(now.timestamp() * 1000)}",
            position_id=pos.id,
            symbol=pos.symbol,
            side=exit_action,
            order_type="SIMULATED_EXIT",
            role=fill_role,
            requested_quantity=exit_qty,
            filled_quantity=exit_qty,
            limit_price=base_price,
            avg_fill_price=fill_price,
            status="FILLED",
            created_at=now,
        )
        self._mem_fills.insert(
            0,
            PaperFillItem(
                id=fill_id,
                order_id=ord_id,
                position_id=pos.id,
                fill_role=fill_role,
                side=exit_action,
                base_price=base_price,
                fill_price=fill_price,
                quantity=exit_qty,
                fee_amount=fee_amount,
                slippage_amount=slip_amount,
                realized_pnl=net_slice,
                reason=reason,
                fill_timestamp=now,
            ),
        )

        self._mem_account.cash_balance += gross_slice - fee_amount
        self._mem_account.realized_pnl += net_slice
        self._mem_account.daily_realized_pnl += net_slice
        self._mem_account.total_fees_paid += fee_amount
        self._mem_account.total_slippage_paid += slip_amount
        if net_slice < _ZERO:
            self._mem_account.last_loss_at = now
        return updated

    def _apply_exit_slice_db(
        self,
        session: Session,
        *,
        acc: PaperAccountRecord,
        pos: PaperPositionRecord,
        exit_qty: Decimal,
        base_price: Decimal,
        fill_role: str,
        reason: str,
        now: datetime,
        paper_cfg: PaperTradingConfig | None = None,
    ) -> None:
        if paper_cfg is None:
            _, paper_cfg = self.get_configs()
        exit_action: Literal["BUY", "SELL"] = "SELL" if pos.side == "LONG" else "BUY"
        fill_price, slip_per_unit = _apply_slippage(
            base_price=base_price,
            trade_action=exit_action,
            slippage_bps=paper_cfg.slippage_bps,
            tick_size=pos.tick_size,
        )
        gross_slice = _compute_unrealized_pnl(
            side=pos.side,
            entry_price=pos.entry_price,
            mark_price=fill_price,
            quantity=exit_qty,
            contract_value=pos.contract_value,
        )
        fee_amount = fill_price * exit_qty * pos.contract_value * paper_cfg.fee_rate
        slip_amount = slip_per_unit * exit_qty * pos.contract_value
        net_slice = gross_slice - fee_amount

        pos.remaining_quantity = max(_ZERO, pos.remaining_quantity - exit_qty)
        closed = pos.remaining_quantity <= _ZERO
        pos.mark_price = fill_price
        pos.realized_pnl += net_slice
        pos.fees_paid += fee_amount
        pos.slippage_paid += slip_amount
        pos.unrealized_pnl = (
            _ZERO
            if closed
            else _compute_unrealized_pnl(
                side=pos.side,
                entry_price=pos.entry_price,
                mark_price=fill_price,
                quantity=pos.remaining_quantity,
                contract_value=pos.contract_value,
            )
        )
        if closed:
            pos.status = "CLOSED"
            pos.exit_reason = reason
            pos.closed_at = now
        pos.updated_at = now

        order = PaperOrderRecord(
            idempotency_key=_bound_prefixed_key(
                "exit:", f"{pos.id}:{fill_role}:{int(now.timestamp())}:{uuid.uuid4().hex[:8]}", 128
            ),
            account_id=acc.id,
            position_id=pos.id,
            evaluation_id=pos.evaluation_id,
            symbol=pos.symbol,
            side=exit_action,
            order_type="SIMULATED_EXIT",
            role=fill_role,
            requested_quantity=exit_qty,
            filled_quantity=exit_qty,
            limit_price=base_price,
            avg_fill_price=fill_price,
            status="FILLED",
            created_at=now,
            updated_at=now,
        )
        session.add(order)
        session.flush()
        session.add(
            PaperFillRecord(
                order_id=order.id,
                position_id=pos.id,
                fill_role=fill_role,
                side=exit_action,
                base_price=base_price,
                fill_price=fill_price,
                quantity=exit_qty,
                fee_amount=fee_amount,
                slippage_amount=slip_amount,
                realized_pnl=net_slice,
                reason=reason,
                fill_timestamp=now,
            )
        )

        acc.cash_balance += gross_slice - fee_amount
        acc.realized_pnl += net_slice
        acc.daily_realized_pnl += net_slice
        acc.total_fees_paid += fee_amount
        acc.total_slippage_paid += slip_amount
        if net_slice < _ZERO:
            acc.last_loss_at = now
        acc.updated_at = now

        if pos.journal_entry_id:
            journal = session.scalar(
                select(TradeJournalRecord).where(
                    TradeJournalRecord.id == pos.journal_entry_id
                )
            )
            if journal is not None:
                journal.fees += fee_amount
                journal.slippage_cost += slip_amount
                journal.gross_pnl += gross_slice
                journal.net_pnl = pos.realized_pnl
                session.add(
                    TradeFillRecord(
                        journal_entry_id=journal.id,
                        fill_role=fill_role,
                        side=exit_action,
                        fill_timestamp=now,
                        base_price=base_price,
                        fill_price=fill_price,
                        quantity=exit_qty,
                        fee_amount=fee_amount,
                        slippage_amount=slip_amount,
                        reason=reason,
                    )
                )
                if closed:
                    journal.execution_status = "EXECUTED"
                    journal.exit_timestamp = now
                    journal.exit_price = fill_price
                    journal.exit_reason = reason
                    if pos.realized_pnl > _ZERO:
                        journal.outcome = "WIN"
                    elif pos.realized_pnl < _ZERO:
                        journal.outcome = "LOSS"
                    else:
                        journal.outcome = "BREAKEVEN"
                    if pos.initial_risk_amount > _ZERO:
                        journal.realized_r = (
                            pos.realized_pnl / pos.initial_risk_amount
                        ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    def _resolve_position_qty_step(
        self,
        *,
        session: Session | None,
        pos_id: str,
        instrument_id: str | None = None,
    ) -> Decimal:
        cached = self._position_qty_steps.get(pos_id)
        if cached is not None and cached > _ZERO:
            return cached
        if session is not None and instrument_id:
            inst = session.scalar(
                select(InstrumentRecord).where(InstrumentRecord.id == instrument_id)
            )
            if inst is not None and isinstance(inst.metadata_json, dict):
                _, step = _extract_product_step_limits(
                    inst.metadata_json.get("product_specs")
                )
                self._position_qty_steps[pos_id] = step
                return step
        return Decimal("1")

    def _check_position_bar_window(
        self,
        *,
        session: Session | None,
        pos_id: str,
        opened_at: datetime,
        bar_close: datetime,
        bar_open: datetime | None,
    ) -> tuple[bool, bool]:
        """Return (skip_completely, evaluate_exits) enforcing causal timestamps & bar dedup."""
        open_utc = _ensure_utc(opened_at)
        if bar_close <= open_utc:
            return True, False

        last_ts = self._position_last_bar_ts.get(pos_id)
        if last_ts is None and session is not None:
            latest_exit_ts = session.scalar(
                select(func.max(PaperFillRecord.fill_timestamp)).where(
                    PaperFillRecord.position_id == pos_id,
                    PaperFillRecord.fill_role != "ENTRY",
                )
            )
            if latest_exit_ts is not None:
                last_ts = _ensure_utc(latest_exit_ts)
                self._position_last_bar_ts[pos_id] = last_ts

        if last_ts is not None and bar_close <= _ensure_utc(last_ts):
            return True, False

        if bar_open is not None and _ensure_utc(bar_open) < open_utc:
            return False, False
        return False, True

    def _settle_funding_mem(
        self,
        *,
        pos: PaperPositionItem,
        now: datetime,
        funding_rate_pct: Decimal | None,
        funding_mark: Decimal,
        include_end: bool,
    ) -> PaperPositionItem:
        if (
            funding_rate_pct is None
            or pos.status != "OPEN"
            or pos.remaining_quantity <= _ZERO
            or pos.instrument_kind.strip().lower() != "perpetual"
        ):
            return pos
        interval = (
            pos.funding_interval_seconds
            if pos.funding_interval_seconds > 0
            else DEFAULT_FUNDING_INTERVAL_SECONDS
        )
        window_start = pos.last_funding_at or pos.opened_at
        boundaries = iter_funding_boundaries(
            window_start=window_start,
            window_end=now,
            interval_seconds=interval,
            include_end=include_end,
        )
        if not boundaries:
            return pos

        cur = pos
        for boundary in boundaries:
            cashflow = calculate_funding_cashflow(
                side=cur.side,
                instrument_kind=cur.instrument_kind,
                quantity=cur.remaining_quantity,
                contract_value=cur.contract_value,
                mark_price=funding_mark,
                funding_rate_pct=funding_rate_pct,
            )
            new_funding = cur.funding_pnl + cashflow
            new_realized = cur.realized_pnl + cashflow
            cur = cur.model_copy(
                update={
                    "funding_pnl": new_funding,
                    "realized_pnl": new_realized,
                    "net_pnl": new_realized + cur.unrealized_pnl,
                    "last_funding_at": boundary,
                }
            )
            self._mem_account.cash_balance += cashflow
            self._mem_account.realized_pnl += cashflow
            self._mem_account.daily_realized_pnl += cashflow
            self._mem_account.total_funding_pnl += cashflow
        self._mem_positions[cur.id] = cur
        return cur

    def _settle_funding_db(
        self,
        session: Session,
        *,
        acc: PaperAccountRecord,
        pos: PaperPositionRecord,
        now: datetime,
        funding_rate_pct: Decimal | None,
        funding_mark: Decimal,
        include_end: bool,
    ) -> None:
        if (
            funding_rate_pct is None
            or pos.status != "OPEN"
            or pos.remaining_quantity <= _ZERO
            or pos.instrument_kind.strip().lower() != "perpetual"
        ):
            return
        interval = (
            pos.funding_interval_seconds
            if pos.funding_interval_seconds > 0
            else DEFAULT_FUNDING_INTERVAL_SECONDS
        )
        window_start = pos.last_funding_at or pos.opened_at
        boundaries = iter_funding_boundaries(
            window_start=window_start,
            window_end=now,
            interval_seconds=interval,
            include_end=include_end,
        )
        if not boundaries:
            return

        for boundary in boundaries:
            cashflow = calculate_funding_cashflow(
                side=pos.side,  # type: ignore[arg-type]
                instrument_kind=pos.instrument_kind,
                quantity=pos.remaining_quantity,
                contract_value=pos.contract_value,
                mark_price=funding_mark,
                funding_rate_pct=funding_rate_pct,
            )
            pos.funding_pnl += cashflow
            pos.realized_pnl += cashflow
            pos.last_funding_at = boundary
            pos.updated_at = now
            acc.cash_balance += cashflow
            acc.realized_pnl += cashflow
            acc.daily_realized_pnl += cashflow
            acc.total_funding_pnl += cashflow
            acc.updated_at = now
            if pos.journal_entry_id:
                journal = session.scalar(
                    select(TradeJournalRecord).where(
                        TradeJournalRecord.id == pos.journal_entry_id
                    )
                )
                if journal is not None:
                    journal.funding_pnl += cashflow
                    journal.net_pnl = pos.realized_pnl

    def process_market_bar(
        self,
        *,
        symbol: str,
        high_price: Decimal,
        low_price: Decimal,
        close_price: Decimal,
        bar_timestamp: datetime | None = None,
        bar_open_time: datetime | None = None,
        open_price: Decimal | None = None,
        funding_rate_pct: Decimal | None = None,
        mark_price: Decimal | None = None,
    ) -> list[PaperPositionItem]:
        """Mark-to-market open positions and conservatively evaluate SL/TP/partial exits.

        With ``open_price`` a stop the bar gapped through exits at the open, as in the
        backtest engine; without it (legacy callers) the stop price is used.
        When ``funding_rate_pct`` (Delta percentage units, e.g. ``0.01`` = 0.01%) is
        supplied for perpetual instruments, UTC funding boundaries crossed during the
        bar are settled consistently with Delta Exchange rules.
        """
        with self._exec_lock:
            return self._process_market_bar_locked(
                symbol=symbol,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                bar_timestamp=bar_timestamp,
                bar_open_time=bar_open_time,
                open_price=open_price,
                funding_rate_pct=funding_rate_pct,
                mark_price=mark_price,
            )

    def _process_market_bar_locked(
        self,
        *,
        symbol: str,
        high_price: Decimal,
        low_price: Decimal,
        close_price: Decimal,
        bar_timestamp: datetime | None = None,
        bar_open_time: datetime | None = None,
        open_price: Decimal | None = None,
        funding_rate_pct: Decimal | None = None,
        mark_price: Decimal | None = None,
    ) -> list[PaperPositionItem]:
        now = _ensure_utc(bar_timestamp or self._utc_now())
        clean_sym = symbol.strip()
        funding_mark = mark_price if mark_price is not None and mark_price > _ZERO else close_price
        use_db = self._use_db()
        risk_cfg, paper_cfg = self.get_configs(fail_on_db_outage=True)
        updated_items: list[PaperPositionItem] = []

        if not use_db:
            open_pos = [
                p
                for p in self._mem_positions.values()
                if p.status == "OPEN" and p.symbol == clean_sym
            ]
            for pos in open_pos:
                skip_all, eval_exits = self._check_position_bar_window(
                    session=None,
                    pos_id=pos.id,
                    opened_at=pos.opened_at,
                    bar_close=now,
                    bar_open=bar_open_time,
                )
                if skip_all:
                    continue
                self._position_last_bar_ts[pos.id] = now

                pos = self._settle_funding_mem(
                    pos=pos,
                    now=now,
                    funding_rate_pct=funding_rate_pct,
                    funding_mark=funding_mark,
                    include_end=False,
                )

                if eval_exits:
                    sl_hit = (
                        low_price <= pos.stop_loss
                        if pos.side == "LONG"
                        else high_price >= pos.stop_loss
                    )
                    if sl_hit:
                        # Conservative: stop loss takes precedence if touched in the bar
                        updated = self._apply_exit_slice_mem(
                            pos=pos,
                            exit_qty=pos.remaining_quantity,
                            base_price=stop_exit_base_price(pos.side, pos.stop_loss, open_price),
                            fill_role="FINAL_EXIT",
                            reason="STOP_LOSS",
                            now=now,
                            paper_cfg=paper_cfg,
                        )
                        updated_items.append(updated)
                        continue

                cur = pos
                qty_step = self._resolve_position_qty_step(session=None, pos_id=pos.id)
                while eval_exits and cur.status == "OPEN" and cur.next_target_index < len(cur.targets):
                    tgt = cur.targets[cur.next_target_index]
                    tgt_hit = (
                        high_price >= tgt.price
                        if cur.side == "LONG"
                        else low_price <= tgt.price
                    )
                    if not tgt_hit:
                        break
                    is_last = cur.next_target_index >= len(cur.targets) - 1
                    if is_last or paper_cfg.partial_exit_ratio >= _ONE:
                        exit_qty = cur.remaining_quantity
                        role = "FINAL_EXIT"
                    else:
                        exit_qty = _quantize_partial_exit_qty(
                            cur.remaining_quantity,
                            paper_cfg.partial_exit_ratio,
                            qty_step,
                        )
                        if exit_qty <= _ZERO or exit_qty >= cur.remaining_quantity:
                            exit_qty = cur.remaining_quantity
                            role = "FINAL_EXIT"
                        else:
                            role = f"PARTIAL_EXIT_{cur.next_target_index + 1}"

                    new_targets = list(cur.targets)
                    new_targets[cur.next_target_index] = tgt.model_copy(update={"hit": True})
                    new_stop = cur.stop_loss
                    if (
                        not is_last
                        and cur.next_target_index == 0
                        and paper_cfg.move_stop_to_breakeven_after_tp1
                    ):
                        new_stop = cur.entry_price
                    cur = cur.model_copy(
                        update={
                            "targets": new_targets,
                            "next_target_index": cur.next_target_index + 1,
                            "stop_loss": new_stop,
                        }
                    )
                    cur = self._apply_exit_slice_mem(
                        pos=cur,
                        exit_qty=exit_qty,
                        base_price=target_exit_base_price(cur.side, tgt.price, open_price),
                        fill_role=role,
                        reason=f"TARGET_{tgt.label.upper()}",
                        now=now,
                        paper_cfg=paper_cfg,
                    )

                if cur.status == "OPEN":
                    cur = self._settle_funding_mem(
                        pos=cur,
                        now=now,
                        funding_rate_pct=funding_rate_pct,
                        funding_mark=funding_mark,
                        include_end=True,
                    )
                    unrealized = _compute_unrealized_pnl(
                        side=cur.side,
                        entry_price=cur.entry_price,
                        mark_price=close_price,
                        quantity=cur.remaining_quantity,
                        contract_value=cur.contract_value,
                    )
                    cur = cur.model_copy(
                        update={
                            "mark_price": close_price,
                            "unrealized_pnl": unrealized,
                            "net_pnl": cur.realized_pnl + unrealized,
                        }
                    )
                    self._mem_positions[cur.id] = cur
                updated_items.append(cur)

            self._ensure_mem_account_day(now)
            open_rem = [p for p in self._mem_positions.values() if p.status == "OPEN"]
            equity = self._mem_account.cash_balance + sum(
                (p.unrealized_pnl for p in open_rem), _ZERO
            )
            pct_limit = equity * risk_cfg.max_daily_loss_pct
            hit_abs = (
                risk_cfg.max_daily_loss_abs is not None
                and self._mem_account.daily_realized_pnl <= -risk_cfg.max_daily_loss_abs
            )
            if risk_cfg.daily_loss_lockout_enabled and (
                self._mem_account.daily_realized_pnl <= -pct_limit or hit_abs
            ):
                self._mem_account.lockout_until = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
            self._trim_mem_caches()
            return updated_items

        assert self._db is not None
        with self._db.session() as session:
            acc = self._ensure_db_account(session, now, for_update=True)
            open_pos = list(
                session.scalars(
                    select(PaperPositionRecord).where(
                        PaperPositionRecord.account_id == acc.id,
                        PaperPositionRecord.symbol == clean_sym,
                        PaperPositionRecord.status == "OPEN",
                    )
                )
            )
            for pos in open_pos:
                skip_all, eval_exits = self._check_position_bar_window(
                    session=session,
                    pos_id=pos.id,
                    opened_at=pos.opened_at,
                    bar_close=now,
                    bar_open=bar_open_time,
                )
                if skip_all:
                    continue
                self._position_last_bar_ts[pos.id] = now

                self._settle_funding_db(
                    session,
                    acc=acc,
                    pos=pos,
                    now=now,
                    funding_rate_pct=funding_rate_pct,
                    funding_mark=funding_mark,
                    include_end=False,
                )

                if eval_exits:
                    sl_hit = (
                        low_price <= pos.stop_loss
                        if pos.side == "LONG"
                        else high_price >= pos.stop_loss
                    )
                    if sl_hit:
                        self._apply_exit_slice_db(
                            session,
                            acc=acc,
                            pos=pos,
                            exit_qty=pos.remaining_quantity,
                            base_price=stop_exit_base_price(pos.side, pos.stop_loss, open_price),
                            fill_role="FINAL_EXIT",
                            reason="STOP_LOSS",
                            now=now,
                            paper_cfg=paper_cfg,
                        )
                        updated_items.append(self._position_from_record(pos))
                        continue

                targets = list(pos.targets_json or [])
                qty_step = self._resolve_position_qty_step(
                    session=session,
                    pos_id=pos.id,
                    instrument_id=pos.instrument_id,
                )
                while eval_exits and pos.status == "OPEN" and pos.next_target_index < len(targets):
                    tgt_dict = dict(targets[pos.next_target_index])
                    tgt_price = _to_dec(tgt_dict["price"])
                    tgt_hit = (
                        high_price >= tgt_price
                        if pos.side == "LONG"
                        else low_price <= tgt_price
                    )
                    if not tgt_hit:
                        break
                    is_last = pos.next_target_index >= len(targets) - 1
                    if is_last or paper_cfg.partial_exit_ratio >= _ONE:
                        exit_qty = pos.remaining_quantity
                        role = "FINAL_EXIT"
                    else:
                        exit_qty = _quantize_partial_exit_qty(
                            pos.remaining_quantity,
                            paper_cfg.partial_exit_ratio,
                            qty_step,
                        )
                        if exit_qty <= _ZERO or exit_qty >= pos.remaining_quantity:
                            exit_qty = pos.remaining_quantity
                            role = "FINAL_EXIT"
                        else:
                            role = f"PARTIAL_EXIT_{pos.next_target_index + 1}"

                    tgt_dict["hit"] = True
                    targets[pos.next_target_index] = tgt_dict
                    pos.targets_json = targets
                    if (
                        not is_last
                        and pos.next_target_index == 0
                        and paper_cfg.move_stop_to_breakeven_after_tp1
                    ):
                        pos.stop_loss = pos.entry_price
                    pos.next_target_index += 1
                    self._apply_exit_slice_db(
                        session,
                        acc=acc,
                        pos=pos,
                        exit_qty=exit_qty,
                        base_price=target_exit_base_price(pos.side, tgt_price, open_price),
                        fill_role=role,
                        reason=f"TARGET_{str(tgt_dict.get('label', 'TP')).upper()}",
                        now=now,
                        paper_cfg=paper_cfg,
                    )

                if pos.status == "OPEN":
                    self._settle_funding_db(
                        session,
                        acc=acc,
                        pos=pos,
                        now=now,
                        funding_rate_pct=funding_rate_pct,
                        funding_mark=funding_mark,
                        include_end=True,
                    )
                    pos.mark_price = close_price
                    pos.unrealized_pnl = _compute_unrealized_pnl(
                        side=pos.side,
                        entry_price=pos.entry_price,
                        mark_price=close_price,
                        quantity=pos.remaining_quantity,
                        contract_value=pos.contract_value,
                    )
                    pos.updated_at = now
                updated_items.append(self._position_from_record(pos))

            # Enforce daily loss lockout if triggered after exits
            open_rem = list(
                session.scalars(
                    select(PaperPositionRecord).where(
                        PaperPositionRecord.account_id == acc.id,
                        PaperPositionRecord.status == "OPEN",
                    )
                )
            )
            equity = acc.cash_balance + sum((p.unrealized_pnl for p in open_rem), _ZERO)
            pct_limit = equity * risk_cfg.max_daily_loss_pct
            hit_abs = (
                risk_cfg.max_daily_loss_abs is not None
                and acc.daily_realized_pnl <= -risk_cfg.max_daily_loss_abs
            )
            if risk_cfg.daily_loss_lockout_enabled and (
                acc.daily_realized_pnl <= -pct_limit or hit_abs
            ):
                acc.lockout_until = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
            session.flush()
        return updated_items

    def close_position(
        self,
        *,
        position_id: str,
        exit_price: Decimal | None = None,
        reason: str = "MANUAL_CLOSE",
    ) -> PaperPositionItem | None:
        """Close an open paper position at explicit exit_price or current mark_price."""
        with self._exec_lock:
            return self._close_position_locked(
                position_id=position_id,
                exit_price=exit_price,
                reason=reason,
            )

    def _close_position_locked(
        self,
        *,
        position_id: str,
        exit_price: Decimal | None = None,
        reason: str = "MANUAL_CLOSE",
    ) -> PaperPositionItem | None:
        now = _ensure_utc(self._utc_now())
        use_db = self._use_db()
        _, paper_cfg = self.get_configs(fail_on_db_outage=True)
        if not use_db:
            pos = self._mem_positions.get(position_id)
            if pos is None or pos.status != "OPEN":
                return pos
            px = exit_price if exit_price and exit_price > _ZERO else pos.mark_price
            return self._apply_exit_slice_mem(
                pos=pos,
                exit_qty=pos.remaining_quantity,
                base_price=px,
                fill_role="FINAL_EXIT",
                reason=reason,
                now=now,
                paper_cfg=paper_cfg,
            )

        assert self._db is not None
        with self._db.session() as session:
            acc = self._ensure_db_account(session, now, for_update=True)
            pos = session.scalar(
                select(PaperPositionRecord).where(PaperPositionRecord.id == position_id)
            )
            if pos is None:
                return None
            if pos.status != "OPEN":
                return self._position_from_record(pos)
            px = exit_price if exit_price and exit_price > _ZERO else pos.mark_price
            self._apply_exit_slice_db(
                session,
                acc=acc,
                pos=pos,
                exit_qty=pos.remaining_quantity,
                base_price=px,
                fill_role="FINAL_EXIT",
                reason=reason,
                now=now,
                paper_cfg=paper_cfg,
            )
            session.flush()
            return self._position_from_record(pos)

    def list_positions(
        self,
        *,
        status: Literal["OPEN", "CLOSED"] | None = None,
        symbol: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PaperPositionItem], int]:
        if not self._use_db():
            items = list(self._mem_positions.values())
            if status:
                items = [p for p in items if p.status == status]
            if symbol:
                items = [p for p in items if p.symbol == symbol.strip()]
            items.sort(key=lambda p: p.opened_at, reverse=True)
            return items[offset : offset + limit], len(items)

        assert self._db is not None
        with self._db.session() as session:
            filters: list[Any] = []
            if status:
                filters.append(PaperPositionRecord.status == status)
            if symbol:
                filters.append(PaperPositionRecord.symbol == symbol.strip())
            total = int(
                session.scalar(select(func.count(PaperPositionRecord.id)).where(*filters))
                or 0
            )
            rows = list(
                session.scalars(
                    select(PaperPositionRecord)
                    .where(*filters)
                    .order_by(desc(PaperPositionRecord.opened_at))
                    .limit(limit)
                    .offset(offset)
                )
            )
            return [self._position_from_record(r) for r in rows], total

    def list_orders(
        self,
        *,
        symbol: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PaperOrderItem], int]:
        clean_symbol = symbol.strip() if symbol else None
        clean_status = status.strip().upper() if status else None
        if not self._use_db():
            items = list(self._mem_orders.values())
            if clean_symbol:
                items = [o for o in items if o.symbol == clean_symbol]
            if clean_status:
                items = [o for o in items if o.status == clean_status]
            items.sort(key=lambda o: o.created_at, reverse=True)
            return items[offset : offset + limit], len(items)

        assert self._db is not None
        with self._db.session() as session:
            filters: list[Any] = []
            if clean_symbol:
                filters.append(PaperOrderRecord.symbol == clean_symbol)
            if clean_status:
                filters.append(PaperOrderRecord.status == clean_status)
            total = int(
                session.scalar(select(func.count(PaperOrderRecord.id)).where(*filters))
                or 0
            )
            rows = list(
                session.scalars(
                    select(PaperOrderRecord)
                    .where(*filters)
                    .order_by(desc(PaperOrderRecord.created_at))
                    .limit(limit)
                    .offset(offset)
                )
            )
            return [self._order_from_record(r) for r in rows], total

    def list_fills(self, *, limit: int = 50, offset: int = 0) -> tuple[list[PaperFillItem], int]:
        if not self._use_db():
            return self._mem_fills[offset : offset + limit], len(self._mem_fills)

        assert self._db is not None
        with self._db.session() as session:
            total = int(session.scalar(select(func.count(PaperFillRecord.id))) or 0)
            rows = list(
                session.scalars(
                    select(PaperFillRecord)
                    .order_by(desc(PaperFillRecord.fill_timestamp))
                    .limit(limit)
                    .offset(offset)
                )
            )
            return [self._fill_from_record(r) for r in rows], total

    def list_risk_events(
        self, *, symbol: str | None = None, limit: int = 50, offset: int = 0
    ) -> tuple[list[RiskEventItem], int]:
        if not self._use_db():
            items = self._mem_risk_events
            if symbol:
                items = [e for e in items if e.symbol == symbol.strip()]
            return items[offset : offset + limit], len(items)

        assert self._db is not None
        with self._db.session() as session:
            filters: list[Any] = []
            if symbol:
                filters.append(RiskEventRecord.symbol == symbol.strip())
            total = int(
                session.scalar(select(func.count(RiskEventRecord.id)).where(*filters)) or 0
            )
            rows = list(
                session.scalars(
                    select(RiskEventRecord)
                    .where(*filters)
                    .order_by(desc(RiskEventRecord.created_at))
                    .limit(limit)
                    .offset(offset)
                )
            )
            return [
                RiskEventItem(
                    id=r.id,
                    event_type=r.event_type,
                    severity=r.severity,
                    symbol=r.symbol,
                    evaluation_id=r.evaluation_id,
                    approved=r.approved,
                    reason=r.reason,
                    details=r.details_json,
                    created_at=r.created_at,
                )
                for r in rows
            ], total

    def get_performance_summary(
        self,
        *,
        execution_mode: Literal["all", "paper", "backtest"] = "all",
        symbol: str | None = None,
    ) -> PerformanceSummaryResponse:
        """Compute Decimal performance analytics across stored journal records."""
        if not self._use_db():
            if execution_mode == "backtest":
                return PerformanceSummaryResponse(
                    execution_mode_filter=execution_mode,
                    total_journal_entries=0,
                    accepted_signals=0,
                    rejected_signals=0,
                    executed_trades=0,
                    winning_trades=0,
                    losing_trades=0,
                    breakeven_trades=0,
                    gross_pnl=_ZERO,
                    net_pnl=_ZERO,
                    total_fees=_ZERO,
                    total_slippage=_ZERO,
                )

            clean_filter_sym = symbol.strip() if symbol else None
            all_pos = [
                p
                for p in self._mem_positions.values()
                if clean_filter_sym is None or p.symbol == clean_filter_sym
            ]
            closed_pos = [p for p in all_pos if p.status == "CLOSED"]
            rejected_cnt = sum(
                1
                for ev in self._mem_risk_events
                if not ev.approved
                and (clean_filter_sym is None or ev.symbol == clean_filter_sym)
            )
            wins = [p for p in closed_pos if p.realized_pnl > _ZERO]
            losses = [p for p in closed_pos if p.realized_pnl < _ZERO]
            be = [p for p in closed_pos if p.realized_pnl == _ZERO]
            net_pnl = sum((p.realized_pnl for p in closed_pos), _ZERO)
            funding_pnl = sum((p.funding_pnl for p in closed_pos), _ZERO)
            fees = sum((p.fees_paid for p in closed_pos), _ZERO)
            slip = sum((p.slippage_paid for p in closed_pos), _ZERO)
            gross_pnl = net_pnl + fees - funding_pnl
            win_rate = (
                (Decimal(len(wins)) / Decimal(len(closed_pos))) if closed_pos else None
            )
            gross_win = sum((p.realized_pnl for p in wins), _ZERO)
            gross_loss = abs(sum((p.realized_pnl for p in losses), _ZERO))
            pf = (gross_win / gross_loss) if gross_loss > _ZERO else None
            r_vals = [p.realized_r for p in closed_pos if p.realized_r is not None]
            avg_r = (sum(r_vals, _ZERO) / Decimal(len(r_vals))) if r_vals else None
            exp = (net_pnl / Decimal(len(closed_pos))) if closed_pos else None

            by_inst_groups: dict[str, list[PaperPositionItem]] = defaultdict(list)
            daily_groups: dict[str, list[PaperPositionItem]] = defaultdict(list)
            for p in closed_pos:
                by_inst_groups[p.symbol].append(p)
                day_key = (p.closed_at or p.opened_at).astimezone(timezone.utc).date().isoformat()
                daily_groups[day_key].append(p)

            by_inst: list[PerformanceBreakdownItem] = []
            for sym_k in sorted(by_inst_groups):
                grp = by_inst_groups[sym_k]
                g_wins_l = [item for item in grp if item.realized_pnl > _ZERO]
                g_losses_l = [item for item in grp if item.realized_pnl < _ZERO]
                g_be = sum(1 for item in grp if item.realized_pnl == _ZERO)
                g_net = sum((item.realized_pnl for item in grp), _ZERO)
                g_funding = sum((item.funding_pnl for item in grp), _ZERO)
                g_fees = sum((item.fees_paid for item in grp), _ZERO)
                g_slip = sum((item.slippage_paid for item in grp), _ZERO)
                g_gross_win = sum((item.realized_pnl for item in g_wins_l), _ZERO)
                g_gross_loss = abs(sum((item.realized_pnl for item in g_losses_l), _ZERO))
                g_pf = (g_gross_win / g_gross_loss) if g_gross_loss > _ZERO else None
                g_rs = [item.realized_r for item in grp if item.realized_r is not None]
                by_inst.append(
                    PerformanceBreakdownItem(
                        key=sym_k,
                        trades=len(grp),
                        wins=len(g_wins_l),
                        losses=len(g_losses_l),
                        breakevens=g_be,
                        win_rate=(Decimal(len(g_wins_l)) / Decimal(len(grp))) if grp else None,
                        gross_pnl=g_net + g_fees - g_funding,
                        net_pnl=g_net,
                        total_fees=g_fees,
                        total_slippage=g_slip,
                        profit_factor=g_pf,
                        average_r=(sum(g_rs, _ZERO) / Decimal(len(g_rs))) if g_rs else None,
                    )
                )

            daily_series: list[DailyPerformancePoint] = []
            cum_pnl = _ZERO
            for day_k in sorted(daily_groups):
                grp = daily_groups[day_k]
                d_net = sum((item.realized_pnl for item in grp), _ZERO)
                cum_pnl += d_net
                daily_series.append(
                    DailyPerformancePoint(
                        utc_date=day_k,
                        trades=len(grp),
                        net_pnl=d_net,
                        cumulative_net_pnl=cum_pnl,
                    )
                )

            return PerformanceSummaryResponse(
                execution_mode_filter=execution_mode,
                total_journal_entries=len(all_pos) + rejected_cnt,
                accepted_signals=len(all_pos),
                rejected_signals=rejected_cnt,
                executed_trades=len(closed_pos),
                winning_trades=len(wins),
                losing_trades=len(losses),
                breakeven_trades=len(be),
                win_rate=win_rate,
                gross_pnl=gross_pnl,
                net_pnl=net_pnl,
                total_funding_pnl=funding_pnl,
                total_fees=fees,
                total_slippage=slip,
                profit_factor=pf,
                average_realized_r=avg_r,
                expectancy=exp,
                by_instrument=by_inst,
                daily_series=daily_series,
            )

        assert self._db is not None
        from app.database.models import InstrumentRecord, StrategyDefinitionRecord

        with self._db.session() as session:
            stmt = (
                select(
                    TradeJournalRecord,
                    InstrumentRecord.symbol,
                    StrategyDefinitionRecord.name,
                )
                .join(
                    InstrumentRecord,
                    TradeJournalRecord.instrument_id == InstrumentRecord.id,
                )
                .join(
                    StrategyDefinitionRecord,
                    TradeJournalRecord.strategy_id == StrategyDefinitionRecord.id,
                )
            )
            if execution_mode != "all":
                stmt = stmt.where(TradeJournalRecord.execution_mode == execution_mode)
            if symbol:
                stmt = stmt.where(InstrumentRecord.symbol == symbol.strip())
            rows = list(session.execute(stmt).all())

        accepted = sum(1 for rec, _, _ in rows if rec.direction in ("LONG", "SHORT"))
        rejected = sum(1 for rec, _, _ in rows if rec.direction == "NO_TRADE")
        executed_rows = [
            (rec, sym, s_name)
            for rec, sym, s_name in rows
            if rec.execution_status == "EXECUTED"
        ]

        def _agg(subset: list[tuple[TradeJournalRecord, str, str]], key: str) -> PerformanceBreakdownItem:
            wins = [r for r, _, _ in subset if r.outcome == "WIN"]
            losses = [r for r, _, _ in subset if r.outcome == "LOSS"]
            bes = [r for r, _, _ in subset if r.outcome == "BREAKEVEN"]
            g_pnl = sum((r.gross_pnl for r, _, _ in subset), _ZERO)
            n_pnl = sum((r.net_pnl for r, _, _ in subset), _ZERO)
            t_fees = sum((r.fees for r, _, _ in subset), _ZERO)
            t_slip = sum((r.slippage_cost for r, _, _ in subset), _ZERO)
            g_win = sum((r.net_pnl for r in wins), _ZERO)
            g_loss = abs(sum((r.net_pnl for r in losses), _ZERO))
            r_vals = [r.realized_r for r, _, _ in subset if r.realized_r is not None]
            return PerformanceBreakdownItem(
                key=key,
                trades=len(subset),
                wins=len(wins),
                losses=len(losses),
                breakevens=len(bes),
                win_rate=(Decimal(len(wins)) / Decimal(len(subset))) if subset else None,
                gross_pnl=g_pnl,
                net_pnl=n_pnl,
                total_fees=t_fees,
                total_slippage=t_slip,
                profit_factor=(g_win / g_loss) if g_loss > _ZERO else None,
                average_r=(sum(r_vals, _ZERO) / Decimal(len(r_vals))) if r_vals else None,
            )

        overall = _agg(executed_rows, "overall")
        by_inst_map: dict[str, list[tuple[TradeJournalRecord, str, str]]] = defaultdict(list)
        by_strat_map: dict[str, list[tuple[TradeJournalRecord, str, str]]] = defaultdict(list)
        daily_map: dict[str, list[TradeJournalRecord]] = defaultdict(list)

        for rec, sym, s_name in executed_rows:
            by_inst_map[sym].append((rec, sym, s_name))
            by_strat_map[s_name].append((rec, sym, s_name))
            dt_key = (rec.exit_timestamp or rec.signal_timestamp).date().isoformat()
            daily_map[dt_key].append(rec)

        daily_series: list[DailyPerformancePoint] = []
        cum_pnl = _ZERO
        for day_key in sorted(daily_map):
            day_recs = daily_map[day_key]
            day_net = sum((r.net_pnl for r in day_recs), _ZERO)
            cum_pnl += day_net
            daily_series.append(
                DailyPerformancePoint(
                    utc_date=day_key,
                    trades=len(day_recs),
                    net_pnl=day_net,
                    cumulative_net_pnl=cum_pnl,
                )
            )

        expectancy = (
            (overall.net_pnl / Decimal(overall.trades)) if overall.trades > 0 else None
        )
        return PerformanceSummaryResponse(
            execution_mode_filter=execution_mode,
            total_journal_entries=len(rows),
            accepted_signals=accepted,
            rejected_signals=rejected,
            executed_trades=overall.trades,
            winning_trades=overall.wins,
            losing_trades=overall.losses,
            breakeven_trades=overall.breakevens,
            win_rate=overall.win_rate,
            gross_pnl=overall.gross_pnl,
            net_pnl=overall.net_pnl,
            total_funding_pnl=sum((r.funding_pnl for r, _, _ in executed_rows), _ZERO),
            total_fees=overall.total_fees,
            total_slippage=overall.total_slippage,
            profit_factor=overall.profit_factor,
            average_realized_r=overall.average_r,
            expectancy=expectancy,
            by_instrument=[_agg(v, k) for k, v in sorted(by_inst_map.items())],
            by_strategy=[_agg(v, k) for k, v in sorted(by_strat_map.items())],
            daily_series=daily_series,
        )
