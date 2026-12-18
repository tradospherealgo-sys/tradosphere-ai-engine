"""Deterministic performance analytics, drawdown, and grouped breakdowns."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from decimal import Decimal, InvalidOperation

from app.backtesting.schemas import (
    BacktestConfig,
    BacktestMetrics,
    BreakdownMetrics,
    EquityPoint,
    TradeJournalEntry,
)

_ZERO = Decimal("0")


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


def _compute_subset_stats(entries: Sequence[TradeJournalEntry]) -> dict[str, object]:
    actionable = [e for e in entries if e.direction in ("LONG", "SHORT")]
    executed = [e for e in actionable if e.execution_status == "EXECUTED"]
    unfilled = len(actionable) - len(executed)

    wins = [e for e in executed if e.outcome == "WIN"]
    losses = [e for e in executed if e.outcome == "LOSS"]
    breakevens = [e for e in executed if e.outcome == "BREAKEVEN"]

    executed_count = len(executed)
    win_rate = float(Decimal(len(wins)) / Decimal(executed_count)) if executed_count > 0 else None

    gross_pnl_d = sum((_to_dec(e.gross_pnl) for e in executed), _ZERO)
    net_pnl_d = sum((_to_dec(e.net_pnl) for e in executed), _ZERO)
    total_funding_pnl_d = sum((_to_dec(e.funding_pnl) for e in executed), _ZERO)
    total_fees_d = sum((_to_dec(e.fees) for e in executed), _ZERO)
    total_slippage_d = sum((_to_dec(e.slippage_cost) for e in executed), _ZERO)

    gross_profit_d = sum((_to_dec(e.net_pnl) for e in wins), _ZERO)
    gross_loss_abs_d = abs(sum((_to_dec(e.net_pnl) for e in losses), _ZERO))
    profit_factor = (
        float(gross_profit_d / gross_loss_abs_d) if gross_loss_abs_d > _ZERO else None
    )

    average_win = float(gross_profit_d / Decimal(len(wins))) if wins else None
    average_loss = (
        float(sum((_to_dec(e.net_pnl) for e in losses), _ZERO) / Decimal(len(losses)))
        if losses
        else None
    )
    expectancy = float(net_pnl_d / Decimal(executed_count)) if executed_count > 0 else None

    r_values_d = [_to_dec(e.realized_r) for e in executed if e.realized_r is not None]
    average_realized_r = (
        float(sum(r_values_d, _ZERO) / Decimal(len(r_values_d))) if r_values_d else None
    )

    return {
        "total_signals": len(actionable),
        "executed_trades": executed_count,
        "unfilled_signals": unfilled,
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "breakeven_trades": len(breakevens),
        "win_rate": win_rate,
        "gross_pnl": float(gross_pnl_d),
        "net_pnl": float(net_pnl_d),
        "total_funding_pnl": float(total_funding_pnl_d),
        "total_fees": float(total_fees_d),
        "total_slippage": float(total_slippage_d),
        "profit_factor": profit_factor,
        "average_win": average_win,
        "average_loss": average_loss,
        "expectancy": expectancy,
        "average_realized_r": average_realized_r,
    }


def _compute_breakdown(
    entries: Sequence[TradeJournalEntry],
    *,
    key_fn: Callable[[TradeJournalEntry], str],
    include_non_signals: bool = False,
) -> dict[str, BreakdownMetrics]:
    grouped: dict[str, list[TradeJournalEntry]] = defaultdict(list)
    for entry in entries:
        if not include_non_signals and entry.direction not in ("LONG", "SHORT"):
            continue
        grouped[key_fn(entry)].append(entry)

    result: dict[str, BreakdownMetrics] = {}
    for key in sorted(grouped):
        stats = _compute_subset_stats(grouped[key])
        result[key] = BreakdownMetrics(key=key, **stats)  # type: ignore[arg-type]
    return result


def compute_backtest_metrics(
    journal: Sequence[TradeJournalEntry],
    config: BacktestConfig,
) -> BacktestMetrics:
    """Compute portfolio analytics, drawdown, and breakdowns from trade journal."""
    total_evaluations = len(journal)
    rejected_evaluations = sum(
        1 for e in journal if e.execution_status == "REJECTED_BY_STRATEGY"
    )
    overall = _compute_subset_stats(journal)

    executed = [e for e in journal if e.execution_status == "EXECUTED"]
    executed_sorted = sorted(
        executed,
        key=lambda e: (
            e.exit_timestamp or e.signal_timestamp,
            e.signal_timestamp,
            e.journal_id,
        ),
    )

    equity_d = _to_dec(config.initial_capital)
    peak_d = equity_d
    max_dd_d = _ZERO
    max_dd_pct_d = _ZERO
    equity_curve: list[EquityPoint] = []

    for trade in executed_sorted:
        equity_d += _to_dec(trade.net_pnl)
        if equity_d > peak_d:
            peak_d = equity_d
        dd_d = max(_ZERO, peak_d - equity_d)
        dd_pct_d = (dd_d / peak_d) if peak_d > _ZERO else _ZERO
        if dd_d > max_dd_d:
            max_dd_d = dd_d
        if dd_pct_d > max_dd_pct_d:
            max_dd_pct_d = dd_pct_d
        equity_curve.append(
            EquityPoint(
                timestamp=trade.exit_timestamp or trade.signal_timestamp,
                equity=float(equity_d),
                drawdown=float(dd_d),
                drawdown_pct=float(dd_pct_d),
            )
        )

    equity = float(equity_d)
    max_dd = float(max_dd_d)
    max_dd_pct = float(max_dd_pct_d)

    executed_count = int(overall["executed_trades"])  # type: ignore[arg-type]
    sample_warning: str | None = None
    if executed_count == 0:
        sample_warning = (
            "Zero executed trades in backtest window; performance statistics are undefined."
        )
    elif executed_count < config.min_reliable_sample_size:
        sample_warning = (
            f"Insufficient sample size ({executed_count} < {config.min_reliable_sample_size} "
            "executed trades); metrics are statistically unreliable and do not validate live edge."
        )

    return BacktestMetrics(
        total_evaluations=total_evaluations,
        total_signals=int(overall["total_signals"]),  # type: ignore[arg-type]
        executed_trades=executed_count,
        unfilled_signals=int(overall["unfilled_signals"]),  # type: ignore[arg-type]
        rejected_evaluations=rejected_evaluations,
        winning_trades=int(overall["winning_trades"]),  # type: ignore[arg-type]
        losing_trades=int(overall["losing_trades"]),  # type: ignore[arg-type]
        breakeven_trades=int(overall["breakeven_trades"]),  # type: ignore[arg-type]
        win_rate=overall["win_rate"],  # type: ignore[arg-type]
        gross_pnl=float(overall["gross_pnl"]),  # type: ignore[arg-type]
        net_pnl=float(overall["net_pnl"]),  # type: ignore[arg-type]
        total_funding_pnl=float(overall["total_funding_pnl"]),  # type: ignore[arg-type]
        total_fees=float(overall["total_fees"]),  # type: ignore[arg-type]
        total_slippage=float(overall["total_slippage"]),  # type: ignore[arg-type]
        profit_factor=overall["profit_factor"],  # type: ignore[arg-type]
        average_win=overall["average_win"],  # type: ignore[arg-type]
        average_loss=overall["average_loss"],  # type: ignore[arg-type]
        expectancy=overall["expectancy"],  # type: ignore[arg-type]
        average_realized_r=overall["average_realized_r"],  # type: ignore[arg-type]
        initial_capital=config.initial_capital,
        final_equity=equity,
        max_drawdown=max_dd,
        max_drawdown_pct=max_dd_pct,
        equity_curve=equity_curve,
        by_instrument=_compute_breakdown(journal, key_fn=lambda e: e.instrument),
        by_direction=_compute_breakdown(journal, key_fn=lambda e: e.direction),
        by_timeframe=_compute_breakdown(journal, key_fn=lambda e: e.timeframe),
        sample_size_warning=sample_warning,
    )
