"""Chronological zero-look-ahead backtesting simulation engine."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
from typing import Literal

from app.backtesting.analytics import compute_backtest_metrics
from app.backtesting.historical_data import validate_historical_dataset
from app.execution.fill_model import (
    bar_limit_fill_price,
    select_planned_entry_price,
    stop_exit_base_price,
    target_exit_base_price,
)
from app.execution.funding import (
    calculate_funding_cashflow,
    iter_funding_boundaries,
)
from app.backtesting.schemas import (
    BacktestConfig,
    BacktestResult,
    FundingRatePoint,
    HistoricalDataset,
    JournalExecutionStatus,
    TradeJournalEntry,
    TradeOutcome,
)
from app.exchange.schemas import InstrumentKind
from app.market_data.normalizer import (
    NormalizedCandle,
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
    SupportedResolution,
)
from app.risk.engine import quantize_to_step, snap_price_to_tick
from app.strategy.data_quality import coerce_utc_datetime
from app.strategy.schemas import (
    DailyCandle,
    REQUIRED_EMA_TIMEFRAMES,
    StrategyConfig,
    TradeSetup,
)
from app.strategy.setup_generator import evaluate_trade_setup

SignalEvaluator = Callable[..., TradeSetup]

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TEN_THOUSAND = Decimal("10000")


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


def _apply_backtest_slippage(
    *,
    base_price: Decimal,
    trade_action: Literal["BUY", "SELL"],
    slippage_bps: Decimal,
    tick_size: Decimal | None,
) -> tuple[Decimal, Decimal]:
    if slippage_bps <= _ZERO:
        fill_price = (
            snap_price_to_tick(base_price, tick_size)
            if tick_size is not None and tick_size > _ZERO
            else base_price
        )
        return fill_price, abs(fill_price - base_price)
    slip_fraction = slippage_bps / _TEN_THOUSAND
    raw_price = (
        base_price * (_ONE + slip_fraction)
        if trade_action == "BUY"
        else base_price * (_ONE - slip_fraction)
    )
    fill_price = (
        snap_price_to_tick(raw_price, tick_size)
        if tick_size is not None and tick_size > _ZERO
        else raw_price
    )
    if fill_price <= _ZERO:
        fill_price = base_price
    return fill_price, abs(fill_price - base_price)


@dataclass
class _PendingOrder:
    journal_id: str
    setup: TradeSetup
    planned_entry_price: float
    stop_loss: float
    target_label: str
    target_price: float
    bars_waited: int = 0


@dataclass
class _OpenPosition:
    journal_id: str
    setup: TradeSetup
    planned_entry_price: float
    entry_fill_timestamp: datetime
    entry_fill_price: Decimal
    stop_loss: float
    target_label: str
    target_price: float
    quantity: Decimal
    entry_fee: Decimal
    entry_slippage_cost: Decimal
    initial_risk_amount: Decimal
    bars_held: int = 1
    funding_pnl: Decimal = _ZERO
    last_funding_at: datetime | None = None


@dataclass
class _CausalSliceIndex:
    symbol: str
    series_candles: dict[SupportedResolution, list[NormalizedCandle]] = field(default_factory=dict)
    series_close_times: dict[SupportedResolution, list[datetime]] = field(default_factory=dict)
    series_missing: dict[SupportedResolution, list[datetime]] = field(default_factory=dict)
    daily_candles: list[DailyCandle] = field(default_factory=list)
    daily_close_times: list[datetime] = field(default_factory=list)
    funding_rates: list[FundingRatePoint] = field(default_factory=list)
    funding_timestamps: list[datetime] = field(default_factory=list)

    @classmethod
    def from_dataset(cls, dataset: HistoricalDataset) -> _CausalSliceIndex:
        index = cls(symbol=dataset.symbol)
        for res in REQUIRED_EMA_TIMEFRAMES:
            series = dataset.series_by_resolution.get(res)
            if series is None:
                continue
            candles = sorted(series.candles, key=lambda c: c.timestamp)
            index.series_candles[res] = candles
            index.series_close_times[res] = [c.close_time for c in candles]
            interval_s = RESOLUTION_SECONDS[res]
            # Filter missing timestamps strictly by their close_time <= eval_time later
            index.series_missing[res] = sorted(series.missing_timestamps)

        daily = sorted(dataset.daily_candles, key=lambda d: d.timestamp)
        index.daily_candles = daily
        index.daily_close_times = [d.close_time for d in daily]
        funding = sorted(dataset.funding_rates, key=lambda f: f.timestamp)
        index.funding_rates = funding
        index.funding_timestamps = [f.timestamp for f in funding]
        return index

    def funding_as_of(self, eval_time: datetime) -> FundingRatePoint | None:
        if not self.funding_timestamps:
            return None
        idx = bisect_right(self.funding_timestamps, eval_time)
        if idx <= 0:
            return None
        return self.funding_rates[idx - 1]

    def slice_as_of(
        self, eval_time: datetime
    ) -> tuple[dict[SupportedResolution, NormalizedCandleSeries], list[DailyCandle]]:
        sliced_series: dict[SupportedResolution, NormalizedCandleSeries] = {}
        for res, candles in self.series_candles.items():
            end_idx = bisect_right(self.series_close_times[res], eval_time)
            interval_s = RESOLUTION_SECONDS[res]
            missing = [
                ts
                for ts in self.series_missing[res]
                if int(ts.timestamp()) + interval_s <= int(eval_time.timestamp())
            ]
            sliced_series[res] = NormalizedCandleSeries(
                symbol=self.symbol,
                resolution=res,
                candles=candles[:end_idx],
                missing_timestamps=missing,
            )

        daily_end = bisect_right(self.daily_close_times, eval_time)
        return sliced_series, self.daily_candles[:daily_end]


def compute_config_hash(config: BacktestConfig) -> str:
    """Compute a deterministic SHA-256 hash of BacktestConfig for reproducibility."""
    return hashlib.sha256(config.model_dump_json().encode("utf-8")).hexdigest()


def _select_planned_entry_price(setup: TradeSetup, config: BacktestConfig) -> float:
    return select_planned_entry_price(setup, config.entry_price_mode)


def _make_non_executed_entry(
    *,
    journal_id: str,
    setup: TradeSetup,
    fallback_timeframe: SupportedResolution,
    execution_status: JournalExecutionStatus,
    outcome: TradeOutcome,
    extra_rejection_reason: str | None = None,
    planned_entry_price: float | None = None,
    target_label: str | None = None,
    target_price: float | None = None,
) -> TradeJournalEntry:
    reasons = list(setup.rejection_reasons)
    if extra_rejection_reason:
        reasons.append(extra_rejection_reason)
    return TradeJournalEntry(
        journal_id=journal_id,
        instrument=setup.instrument,
        market_type=setup.market_type,
        timeframe=setup.relevant_timeframe or fallback_timeframe,
        signal_timestamp=setup.setup_timestamp,
        direction=setup.direction,
        execution_status=execution_status,
        outcome=outcome,
        entry_zone=setup.entry_zone,
        planned_entry_price=planned_entry_price,
        stop_loss=setup.stop_loss,
        targets=list(setup.targets),
        selected_target_label=target_label,
        selected_target_price=target_price,
        planned_risk_reward=setup.risk_reward,
        evidence=setup.evidence,
        rejection_reasons=reasons,
    )


def _close_position(
    pos: _OpenPosition,
    *,
    exit_timestamp: datetime,
    base_exit_price: float,
    exit_reason: str,
    apply_slippage: bool,
    both_sl_tp_touched: bool,
    config: BacktestConfig,
) -> TradeJournalEntry:
    slip_bps_d = _to_dec(config.slippage_bps) if apply_slippage else _ZERO
    tick_d = _to_dec(config.tick_size) if config.tick_size is not None else None
    cval_d = _to_dec(config.contract_value, _ONE)
    fee_rate_d = _to_dec(config.fee_rate)
    base_exit_d = _to_dec(base_exit_price)
    exit_action: Literal["BUY", "SELL"] = "SELL" if pos.setup.direction == "LONG" else "BUY"

    exit_fill_d, exit_slip_per_unit_d = _apply_backtest_slippage(
        base_price=base_exit_d,
        trade_action=exit_action,
        slippage_bps=slip_bps_d,
        tick_size=tick_d,
    )
    if pos.setup.direction == "LONG":
        gross_pnl_d = pos.quantity * (exit_fill_d - pos.entry_fill_price) * cval_d
    else:
        gross_pnl_d = pos.quantity * (pos.entry_fill_price - exit_fill_d) * cval_d

    exit_fee_d = pos.quantity * exit_fill_d * cval_d * fee_rate_d
    total_fees_d = pos.entry_fee + exit_fee_d
    exit_slip_cost_d = pos.quantity * exit_slip_per_unit_d * cval_d
    total_slip_cost_d = pos.entry_slippage_cost + exit_slip_cost_d
    net_pnl_d = gross_pnl_d - total_fees_d + pos.funding_pnl
    realized_r_d = (
        (net_pnl_d / pos.initial_risk_amount)
        if pos.initial_risk_amount > _ZERO
        else None
    )

    if net_pnl_d > _ZERO:
        outcome: TradeOutcome = "WIN"
    elif net_pnl_d < _ZERO:
        outcome = "LOSS"
    else:
        outcome = "BREAKEVEN"

    return TradeJournalEntry(
        journal_id=pos.journal_id,
        instrument=pos.setup.instrument,
        market_type=pos.setup.market_type,
        timeframe=pos.setup.relevant_timeframe or config.trigger_timeframe,
        signal_timestamp=pos.setup.setup_timestamp,
        direction=pos.setup.direction,
        execution_status="EXECUTED",
        outcome=outcome,
        entry_zone=pos.setup.entry_zone,
        planned_entry_price=pos.planned_entry_price,
        stop_loss=pos.stop_loss,
        targets=list(pos.setup.targets),
        selected_target_label=pos.target_label,
        selected_target_price=pos.target_price,
        planned_risk_reward=pos.setup.risk_reward,
        entry_fill_timestamp=pos.entry_fill_timestamp,
        entry_fill_price=float(pos.entry_fill_price),
        exit_timestamp=exit_timestamp,
        exit_price=float(exit_fill_d),
        exit_reason=exit_reason,
        both_sl_tp_touched=both_sl_tp_touched,
        bars_held=pos.bars_held,
        quantity=float(pos.quantity),
        fees=float(total_fees_d),
        slippage_cost=float(total_slip_cost_d),
        entry_fee=float(pos.entry_fee),
        exit_fee=float(exit_fee_d),
        entry_slippage_cost=float(pos.entry_slippage_cost),
        exit_slippage_cost=float(exit_slip_cost_d),
        exit_base_price=base_exit_price,
        gross_pnl=float(gross_pnl_d),
        funding_pnl=float(pos.funding_pnl),
        net_pnl=float(net_pnl_d),
        realized_r=float(realized_r_d) if realized_r_d is not None else None,
        evidence=pos.setup.evidence,
        rejection_reasons=[],
    )


def _settle_backtest_funding(
    pos: _OpenPosition,
    bar: NormalizedCandle,
    *,
    slicer: _CausalSliceIndex,
    config: BacktestConfig,
    include_end: bool,
) -> None:
    if not config.apply_funding or pos.setup.market_type != InstrumentKind.PERPETUAL:
        return
    if not slicer.funding_timestamps:
        return
    window_start = pos.last_funding_at or pos.entry_fill_timestamp
    boundaries = iter_funding_boundaries(
        window_start=window_start,
        window_end=bar.close_time,
        interval_seconds=config.funding_interval_seconds,
        include_end=include_end,
    )
    if not boundaries:
        return
    cval_d = _to_dec(config.contract_value, _ONE)
    for boundary in boundaries:
        pt = slicer.funding_as_of(boundary)
        if pt is None:
            continue
        mark_d = _to_dec(pt.mark_price) if pt.mark_price is not None else _to_dec(bar.close)
        cashflow = calculate_funding_cashflow(
            side=pos.setup.direction,  # type: ignore[arg-type]
            instrument_kind=pos.setup.market_type.value,
            quantity=pos.quantity,
            contract_value=cval_d,
            mark_price=mark_d,
            funding_rate_pct=_to_dec(pt.rate_pct),
        )
        pos.funding_pnl += cashflow
        pos.last_funding_at = boundary


def _evaluate_open_position_bar(
    pos: _OpenPosition,
    bar: NormalizedCandle,
    *,
    is_entry_bar: bool,
    config: BacktestConfig,
    slicer: _CausalSliceIndex | None = None,
) -> TradeJournalEntry | None:
    if slicer is not None:
        _settle_backtest_funding(pos, bar, slicer=slicer, config=config, include_end=False)
    is_long = pos.setup.direction == "LONG"
    direction = "LONG" if is_long else "SHORT"
    if is_long:
        sl_hit = bar.low <= pos.stop_loss
        tp_hit = bar.high >= pos.target_price
    else:
        sl_hit = bar.high >= pos.stop_loss
        tp_hit = bar.low <= pos.target_price
    # Same gap-through pricing as paper trading (app.execution.fill_model, P2-04).
    sl_base = stop_exit_base_price(direction, pos.stop_loss, bar.open)  # type: ignore[arg-type]
    tp_base = target_exit_base_price(direction, pos.target_price, bar.open)  # type: ignore[arg-type]

    both_hit = sl_hit and tp_hit

    if sl_hit:
        if is_entry_bar:
            reason = "STOP_LOSS_SAME_BAR_AS_ENTRY"
        elif both_hit:
            reason = "STOP_LOSS_AMBIGUOUS_BAR"
        else:
            reason = "STOP_LOSS"
        return _close_position(
            pos,
            exit_timestamp=bar.close_time,
            base_exit_price=sl_base,
            exit_reason=reason,
            apply_slippage=True,
            both_sl_tp_touched=both_hit,
            config=config,
        )

    if tp_hit and (not is_entry_bar or config.allow_same_bar_entry_and_tp):
        return _close_position(
            pos,
            exit_timestamp=bar.close_time,
            base_exit_price=tp_base,
            exit_reason="TAKE_PROFIT",
            apply_slippage=config.apply_slippage_to_targets,
            both_sl_tp_touched=False,
            config=config,
        )

    if pos.bars_held >= config.max_holding_bars:
        if slicer is not None:
            _settle_backtest_funding(pos, bar, slicer=slicer, config=config, include_end=True)
        return _close_position(
            pos,
            exit_timestamp=bar.close_time,
            base_exit_price=bar.close,
            exit_reason="MAX_HOLDING_BARS",
            apply_slippage=True,
            both_sl_tp_touched=False,
            config=config,
        )

    if slicer is not None:
        _settle_backtest_funding(pos, bar, slicer=slicer, config=config, include_end=True)
    return None


def _process_pending_order_bar(
    order: _PendingOrder,
    bar: NormalizedCandle,
    *,
    config: BacktestConfig,
    slicer: _CausalSliceIndex | None = None,
) -> tuple[_PendingOrder | None, _OpenPosition | None, TradeJournalEntry | None]:
    """Process one subsequent trigger candle for an unfilled pending order."""
    order.bars_waited += 1
    is_long = order.setup.direction == "LONG"

    # Reject if opening price gapped directly through stop-loss before limit rested.
    if (is_long and bar.open <= order.stop_loss) or (
        not is_long and bar.open >= order.stop_loss
    ):
        return (
            None,
            None,
            _make_non_executed_entry(
                journal_id=order.journal_id,
                setup=order.setup,
                fallback_timeframe=config.trigger_timeframe,
                execution_status="INVALIDATED_BEFORE_FILL",
                outcome="NO_FILL",
                extra_rejection_reason="Price gapped through stop-loss prior to limit fill",
                planned_entry_price=order.planned_entry_price,
                target_label=order.target_label,
                target_price=order.target_price,
            ),
        )

    direction: Literal["LONG", "SHORT"] = "LONG" if is_long else "SHORT"
    base_fill_candidate = bar_limit_fill_price(
        direction,
        _to_dec(order.planned_entry_price),
        bar_open=_to_dec(bar.open),
        bar_low=_to_dec(bar.low),
        bar_high=_to_dec(bar.high),
    )

    if base_fill_candidate is None:
        if config.expire_if_target_touched_before_fill and (
            (is_long and bar.high >= order.target_price)
            or (not is_long and bar.low <= order.target_price)
        ):
            return (
                None,
                None,
                _make_non_executed_entry(
                    journal_id=order.journal_id,
                    setup=order.setup,
                    fallback_timeframe=config.trigger_timeframe,
                    execution_status="EXPIRED_TARGET_MISSED",
                    outcome="NO_FILL",
                    extra_rejection_reason="Target reached before limit entry fill",
                    planned_entry_price=order.planned_entry_price,
                    target_label=order.target_label,
                    target_price=order.target_price,
                ),
            )
        if order.bars_waited >= config.entry_expiry_bars:
            return (
                None,
                None,
                _make_non_executed_entry(
                    journal_id=order.journal_id,
                    setup=order.setup,
                    fallback_timeframe=config.trigger_timeframe,
                    execution_status="EXPIRED",
                    outcome="NO_FILL",
                    extra_rejection_reason="Entry zone not touched within entry_expiry_bars",
                    planned_entry_price=order.planned_entry_price,
                    target_label=order.target_label,
                    target_price=order.target_price,
                ),
            )
        return order, None, None

    slip_bps_d = _to_dec(config.slippage_bps)
    tick_d = _to_dec(config.tick_size) if config.tick_size is not None else None
    step_d = _to_dec(config.quantity_step) if config.quantity_step is not None else None
    cval_d = _to_dec(config.contract_value, _ONE)
    fee_rate_d = _to_dec(config.fee_rate)
    notional_d = _to_dec(config.position_notional)
    # Shared fill model: a gap through the limit fills at the open, else at the limit.
    base_fill_d = base_fill_candidate
    entry_action: Literal["BUY", "SELL"] = "BUY" if is_long else "SELL"

    entry_fill_d, entry_slip_per_unit_d = _apply_backtest_slippage(
        base_price=base_fill_d,
        trade_action=entry_action,
        slippage_bps=slip_bps_d,
        tick_size=tick_d,
    )
    stop_loss_d = _to_dec(order.stop_loss)
    target_price_d = _to_dec(order.target_price)

    valid_risk = (
        (entry_fill_d > stop_loss_d and entry_fill_d < target_price_d)
        if is_long
        else (entry_fill_d < stop_loss_d and entry_fill_d > target_price_d)
    )
    if not valid_risk or entry_fill_d <= _ZERO:
        return (
            None,
            None,
            _make_non_executed_entry(
                journal_id=order.journal_id,
                setup=order.setup,
                fallback_timeframe=config.trigger_timeframe,
                execution_status="REJECTED_INVALID_FILL",
                outcome="NO_FILL",
                extra_rejection_reason="Post-slippage entry fill invalidates stop or target ordering",
                planned_entry_price=order.planned_entry_price,
                target_label=order.target_label,
                target_price=order.target_price,
            ),
        )

    raw_qty_d = notional_d / (entry_fill_d * cval_d)
    quantity_d = (
        quantize_to_step(raw_qty_d, step_d)
        if step_d is not None and step_d > _ZERO
        else raw_qty_d
    )
    if quantity_d <= _ZERO:
        return (
            None,
            None,
            _make_non_executed_entry(
                journal_id=order.journal_id,
                setup=order.setup,
                fallback_timeframe=config.trigger_timeframe,
                execution_status="REJECTED_INVALID_FILL",
                outcome="NO_FILL",
                extra_rejection_reason="Quantized backtest quantity is <= 0 for configured quantity_step",
                planned_entry_price=order.planned_entry_price,
                target_label=order.target_label,
                target_price=order.target_price,
            ),
        )

    entry_fee_d = quantity_d * entry_fill_d * cval_d * fee_rate_d
    entry_slip_d = quantity_d * entry_slip_per_unit_d * cval_d
    initial_risk_d = quantity_d * abs(entry_fill_d - stop_loss_d) * cval_d

    position = _OpenPosition(
        journal_id=order.journal_id,
        setup=order.setup,
        planned_entry_price=order.planned_entry_price,
        entry_fill_timestamp=bar.timestamp,
        entry_fill_price=entry_fill_d,
        stop_loss=order.stop_loss,
        target_label=order.target_label,
        target_price=order.target_price,
        quantity=quantity_d,
        entry_fee=entry_fee_d,
        entry_slippage_cost=entry_slip_d,
        initial_risk_amount=initial_risk_d,
        bars_held=1,
        last_funding_at=bar.timestamp,
    )

    closed = _evaluate_open_position_bar(
        position, bar, is_entry_bar=True, config=config, slicer=slicer
    )
    if closed is not None:
        return None, None, closed
    return None, position, None


def run_backtest(
    dataset: HistoricalDataset,
    *,
    config: BacktestConfig | None = None,
    evaluation_start: datetime | None = None,
    evaluation_end: datetime | None = None,
    is_tradable: bool = True,
    signal_evaluator: SignalEvaluator | None = None,
) -> BacktestResult:
    """Run a strict chronological, causal historical backtest over a dataset."""
    cfg = config or BacktestConfig()
    evaluator = signal_evaluator or evaluate_trade_setup

    validation = validate_historical_dataset(dataset)
    trigger_series = dataset.series_by_resolution.get(cfg.trigger_timeframe)
    if trigger_series is None or not trigger_series.candles:
        raise ValueError(
            f"Historical dataset has no candles for trigger timeframe {cfg.trigger_timeframe!r}"
        )

    trigger_candles = sorted(trigger_series.candles, key=lambda c: c.timestamp)
    eval_start_utc = (
        trigger_candles[0].close_time
        if evaluation_start is None
        else coerce_utc_datetime(evaluation_start)
    )
    eval_end_utc = (
        trigger_candles[-1].close_time
        if evaluation_end is None
        else coerce_utc_datetime(evaluation_end)
    )
    if eval_start_utc > eval_end_utc:
        raise ValueError("evaluation_start must be <= evaluation_end")

    eval_bars = [
        bar
        for bar in trigger_candles
        if bar.is_complete
        and not bar.is_future
        and eval_start_utc <= bar.close_time <= eval_end_utc
    ]
    if not eval_bars:
        raise ValueError("No completed trigger candles inside [evaluation_start, evaluation_end]")

    slicer = _CausalSliceIndex.from_dataset(dataset)
    journal: list[TradeJournalEntry] = []
    pending_orders: list[_PendingOrder] = []
    open_positions: list[_OpenPosition] = []
    seq = 0

    for bar in eval_bars:
        # Step A: Process previously opened positions & pending orders against this bar.
        next_open: list[_OpenPosition] = []
        for pos in open_positions:
            pos.bars_held += 1
            closed = _evaluate_open_position_bar(
                pos, bar, is_entry_bar=False, config=cfg, slicer=slicer
            )
            if closed is not None:
                journal.append(closed)
            else:
                next_open.append(pos)
        open_positions = next_open

        next_pending: list[_PendingOrder] = []
        for order in pending_orders:
            still_pending, new_pos, closed_entry = _process_pending_order_bar(
                order, bar, config=cfg, slicer=slicer
            )
            if closed_entry is not None:
                journal.append(closed_entry)
            if still_pending is not None:
                next_pending.append(still_pending)
            if new_pos is not None:
                open_positions.append(new_pos)
        pending_orders = next_pending

        # Step B: Generate setup using strictly causal slices (close_time <= bar.close_time).
        eval_time = bar.close_time
        sliced_series, sliced_daily = slicer.slice_as_of(eval_time)
        setup = evaluator(
            instrument=dataset.symbol,
            market_type=dataset.market_type,
            series_by_resolution=sliced_series,
            daily_candles=sliced_daily,
            evaluation_time=eval_time,
            trigger_timeframe=cfg.trigger_timeframe,
            config=cfg.strategy_config,
            is_tradable=is_tradable,
        )

        seq += 1
        journal_id = f"{dataset.symbol}-{cfg.trigger_timeframe}-{seq:05d}"

        if setup.direction == "NO_TRADE":
            journal.append(
                _make_non_executed_entry(
                    journal_id=journal_id,
                    setup=setup,
                    fallback_timeframe=cfg.trigger_timeframe,
                    execution_status="REJECTED_BY_STRATEGY",
                    outcome="NO_TRADE",
                )
            )
            continue

        if (
            setup.entry_zone is None
            or setup.stop_loss is None
            or cfg.target_index >= len(setup.targets)
        ):
            journal.append(
                _make_non_executed_entry(
                    journal_id=journal_id,
                    setup=setup,
                    fallback_timeframe=cfg.trigger_timeframe,
                    execution_status="REJECTED_INVALID_FILL",
                    outcome="NO_FILL",
                    extra_rejection_reason="Missing entry zone, stop loss, or selected target",
                )
            )
            continue

        planned_entry = _select_planned_entry_price(setup, cfg)
        selected_target = setup.targets[cfg.target_index]

        if not cfg.allow_overlapping_positions and (open_positions or pending_orders):
            journal.append(
                _make_non_executed_entry(
                    journal_id=journal_id,
                    setup=setup,
                    fallback_timeframe=cfg.trigger_timeframe,
                    execution_status="SKIPPED_ACTIVE_TRADE",
                    outcome="NO_FILL",
                    extra_rejection_reason="Skipped while active position or pending order is open",
                    planned_entry_price=planned_entry,
                    target_label=selected_target.label,
                    target_price=selected_target.price,
                )
            )
            continue

        pending_orders.append(
            _PendingOrder(
                journal_id=journal_id,
                setup=setup,
                planned_entry_price=planned_entry,
                stop_loss=setup.stop_loss,
                target_label=selected_target.label,
                target_price=selected_target.price,
            )
        )

    # Settle remaining open positions and pending orders at end of evaluation window.
    final_bar = eval_bars[-1]
    for pos in open_positions:
        journal.append(
            _close_position(
                pos,
                exit_timestamp=final_bar.close_time,
                base_exit_price=final_bar.close,
                exit_reason="END_OF_DATA",
                apply_slippage=True,
                both_sl_tp_touched=False,
                config=cfg,
            )
        )
    for order in pending_orders:
        journal.append(
            _make_non_executed_entry(
                journal_id=order.journal_id,
                setup=order.setup,
                fallback_timeframe=cfg.trigger_timeframe,
                execution_status="EXPIRED",
                outcome="NO_FILL",
                extra_rejection_reason="Evaluation window ended before limit entry fill",
                planned_entry_price=order.planned_entry_price,
                target_label=order.target_label,
                target_price=order.target_price,
            )
        )

    journal.sort(key=lambda e: (e.signal_timestamp, e.journal_id))
    metrics = compute_backtest_metrics(journal, cfg)

    assumptions = [
        "No look-ahead: setups evaluated at trigger bar close_time using only candles with close_time <= eval_time.",
        f"Limit entry mode '{cfg.entry_price_mode}' begins checking on the trigger candle strictly after setup_timestamp.",
        "Conservative ambiguous-bar rule: when both stop-loss and target fall inside the same bar range, stop-loss executes.",
        f"Same-bar entry and take-profit allowed: {cfg.allow_same_bar_entry_and_tp} (stop-loss always checked on entry bar).",
        f"Trading fee rate={cfg.fee_rate:.6f} per side; adverse slippage={cfg.slippage_bps:.2f} bps (targets slippage={cfg.apply_slippage_to_targets}).",
        f"Perpetual funding accounting enabled={cfg.apply_funding} (interval={cfg.funding_interval_seconds}s, Delta percentage rate / 100 on mark notional; +LONG pays/-SHORT receives).",
        "Missing historical candles are never fabricated and cause affected strategy evaluations to reject as NO_TRADE.",
        "Disclaimer: Historical or synthetic backtest profitability does not guarantee future performance.",
    ]

    return BacktestResult(
        symbol=dataset.symbol,
        market_type=dataset.market_type,
        evaluation_start=eval_bars[0].close_time,
        evaluation_end=eval_bars[-1].close_time,
        config=cfg,
        config_hash=compute_config_hash(cfg),
        data_validation=validation,
        journal=journal,
        metrics=metrics,
        assumptions=assumptions,
    )
