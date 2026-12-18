"""Fail-closed deterministic risk management engine using explicit Decimal arithmetic."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP

from app.exchange.schemas import InstrumentKind
from app.risk.schemas import (
    ContractSpec,
    OptionQuoteSnapshot,
    RiskAccountSnapshot,
    RiskCheckItem,
    RiskConfig,
    RiskDecision,
    RiskTradeProposal,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def quantize_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round value down to an exact multiple of positive step."""
    if step <= _ZERO:
        raise ValueError("step must be positive")
    steps = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return steps * step


def is_tick_aligned(price: Decimal, tick_size: Decimal, *, tolerance: Decimal = Decimal("1e-9")) -> bool:
    """Return True when price is aligned with tick_size within tiny rounding tolerance."""
    if tick_size <= _ZERO:
        return False
    ratio = price / tick_size
    nearest = ratio.to_integral_value(rounding=ROUND_HALF_UP)
    diff = abs(price - nearest * tick_size)
    return diff <= tolerance


def snap_price_to_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    """Align price cleanly to exchange tick_size."""
    if tick_size <= _ZERO:
        return price
    steps = (price / tick_size).to_integral_value(rounding=ROUND_HALF_UP)
    return steps * tick_size


def _evaluate_option_risk(
    *,
    config: RiskConfig,
    spec: ContractSpec,
    quote: OptionQuoteSnapshot | None,
    eval_time: datetime,
    checks: list[RiskCheckItem],
    reasons: list[str],
) -> None:
    if quote is None:
        msg = "Option quote snapshot is missing (fail-closed)"
        checks.append(RiskCheckItem(check_name="option_quote", passed=False, detail=msg))
        reasons.append(msg)
        return

    if not quote.is_tradable or quote.reduce_only:
        msg = "Option contract is non-tradable or restricted to reduce-only"
        checks.append(RiskCheckItem(check_name="option_tradable", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(check_name="option_tradable", passed=True, detail="Tradable")
        )

    if spec.settlement_time is None:
        msg = "Option expiry/settlement_time is missing"
        checks.append(RiskCheckItem(check_name="option_expiry", passed=False, detail=msg))
        reasons.append(msg)
    else:
        hours_left = Decimal(
            str((_ensure_utc(spec.settlement_time) - eval_time).total_seconds() / 3600.0)
        )
        if hours_left <= _ZERO:
            msg = "Option contract is expired"
            checks.append(RiskCheckItem(check_name="option_expiry", passed=False, detail=msg))
            reasons.append(msg)
        elif hours_left < config.options_min_expiry_hours:
            msg = (
                f"Option time to expiry {hours_left:.2f}h < minimum "
                f"{config.options_min_expiry_hours}h"
            )
            checks.append(RiskCheckItem(check_name="option_expiry", passed=False, detail=msg))
            reasons.append(msg)
        else:
            checks.append(
                RiskCheckItem(
                    check_name="option_expiry",
                    passed=True,
                    detail=f"{hours_left:.2f}h remaining",
                )
            )

    if quote.quote_timestamp is None:
        msg = "Option quote timestamp missing"
        checks.append(RiskCheckItem(check_name="option_freshness", passed=False, detail=msg))
        reasons.append(msg)
    else:
        age_sec = (eval_time - _ensure_utc(quote.quote_timestamp)).total_seconds()
        if age_sec > config.options_max_quote_age_seconds:
            msg = f"Option quote stale ({age_sec:.1f}s > {config.options_max_quote_age_seconds}s)"
            checks.append(
                RiskCheckItem(check_name="option_freshness", passed=False, detail=msg)
            )
            reasons.append(msg)
        elif age_sec < -60.0:
            msg = f"Option quote timestamp is in the future ({age_sec:.1f}s)"
            checks.append(
                RiskCheckItem(check_name="option_freshness", passed=False, detail=msg)
            )
            reasons.append(msg)
        else:
            checks.append(
                RiskCheckItem(
                    check_name="option_freshness",
                    passed=True,
                    detail=f"Quote age {age_sec:.1f}s",
                )
            )

    if (
        quote.best_bid is None
        or quote.best_ask is None
        or quote.best_bid <= _ZERO
        or quote.best_ask <= _ZERO
        or quote.best_ask < quote.best_bid
    ):
        msg = "Incomplete or inverted two-sided option bid/ask quote"
        checks.append(RiskCheckItem(check_name="option_spread", passed=False, detail=msg))
        reasons.append(msg)
    else:
        mid = (quote.best_bid + quote.best_ask) / Decimal("2")
        spread_pct = (quote.best_ask - quote.best_bid) / mid
        if spread_pct > config.options_max_spread_pct:
            msg = (
                f"Option spread {(spread_pct * _HUNDRED):.2f}% exceeds max "
                f"{(config.options_max_spread_pct * _HUNDRED):.2f}%"
            )
            checks.append(RiskCheckItem(check_name="option_spread", passed=False, detail=msg))
            reasons.append(msg)
        else:
            checks.append(
                RiskCheckItem(
                    check_name="option_spread",
                    passed=True,
                    detail=f"Spread {(spread_pct * _HUNDRED):.2f}%",
                )
            )

    if quote.oi_contracts is None or quote.oi_contracts < config.options_min_oi_contracts:
        msg = (
            f"Option open interest {quote.oi_contracts} < minimum "
            f"{config.options_min_oi_contracts}"
        )
        checks.append(RiskCheckItem(check_name="option_liquidity", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(
                check_name="option_liquidity",
                passed=True,
                detail=f"OI={quote.oi_contracts}",
            )
        )


def evaluate_trade_risk(
    *,
    proposal: RiskTradeProposal,
    account: RiskAccountSnapshot,
    config: RiskConfig,
) -> RiskDecision:
    """Validate proposed trade against all deterministic risk limits (fail-closed)."""
    eval_utc = _ensure_utc(proposal.evaluation_time)
    checks: list[RiskCheckItem] = []
    reasons: list[str] = []
    trigger_lockout = False

    # 1. Account & equity availability
    if account.equity <= _ZERO or account.available_cash <= _ZERO:
        msg = "Account equity or available cash is non-positive or unavailable"
        checks.append(RiskCheckItem(check_name="account_equity", passed=False, detail=msg))
        reasons.append(msg)
        return RiskDecision(
            approved=False,
            symbol=proposal.symbol,
            direction=proposal.direction,
            checks=checks,
            rejection_reasons=reasons,
        )
    checks.append(
        RiskCheckItem(
            check_name="account_equity",
            passed=True,
            detail=f"Equity={account.equity}, Cash={account.available_cash}",
        )
    )

    # 2. Daily loss lockout & limit
    daily_loss_limit = account.equity * config.max_daily_loss_pct
    if config.max_daily_loss_abs is not None:
        daily_loss_limit = min(daily_loss_limit, config.max_daily_loss_abs)

    if account.lockout_until is not None and _ensure_utc(account.lockout_until) > eval_utc:
        msg = f"Account in daily loss lockout until {_ensure_utc(account.lockout_until).isoformat()}"
        checks.append(RiskCheckItem(check_name="daily_loss_lockout", passed=False, detail=msg))
        reasons.append(msg)
    elif config.daily_loss_lockout_enabled and account.daily_realized_pnl <= -daily_loss_limit:
        trigger_lockout = True
        msg = (
            f"Daily realized P&L ({account.daily_realized_pnl}) breached daily loss limit "
            f"(-{daily_loss_limit})"
        )
        checks.append(RiskCheckItem(check_name="daily_loss_limit", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(
                check_name="daily_loss_limit",
                passed=True,
                detail=f"Daily PnL {account.daily_realized_pnl} within -{daily_loss_limit}",
            )
        )

    # 3. Cooldown controls
    if account.last_loss_at is not None and config.cooldown_minutes_after_loss > 0:
        loss_unlock = _ensure_utc(account.last_loss_at) + timedelta(
            minutes=config.cooldown_minutes_after_loss
        )
        if eval_utc < loss_unlock:
            msg = f"Post-loss cooldown active until {loss_unlock.isoformat()}"
            checks.append(RiskCheckItem(check_name="loss_cooldown", passed=False, detail=msg))
            reasons.append(msg)
        else:
            checks.append(RiskCheckItem(check_name="loss_cooldown", passed=True, detail="Clear"))
    if account.last_trade_at is not None and config.cooldown_minutes_between_trades > 0:
        trade_unlock = _ensure_utc(account.last_trade_at) + timedelta(
            minutes=config.cooldown_minutes_between_trades
        )
        if eval_utc < trade_unlock:
            msg = f"Trade cooldown active until {trade_unlock.isoformat()}"
            checks.append(RiskCheckItem(check_name="trade_cooldown", passed=False, detail=msg))
            reasons.append(msg)
        else:
            checks.append(RiskCheckItem(check_name="trade_cooldown", passed=True, detail="Clear"))

    # 4. Max open positions
    open_count = len(account.open_positions)
    if open_count >= config.max_open_positions:
        msg = f"Max open positions reached ({open_count} >= {config.max_open_positions})"
        checks.append(RiskCheckItem(check_name="max_open_positions", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(
                check_name="max_open_positions",
                passed=True,
                detail=f"{open_count} / {config.max_open_positions}",
            )
        )

    # 5. Contract spec validation (fail-closed)
    spec = proposal.contract_spec
    if spec is None:
        msg = "Exchange contract specification missing (fail-closed)"
        checks.append(RiskCheckItem(check_name="contract_spec", passed=False, detail=msg))
        reasons.append(msg)
        return RiskDecision(
            approved=False,
            symbol=proposal.symbol,
            direction=proposal.direction,
            checks=checks,
            rejection_reasons=reasons,
            trigger_lockout=trigger_lockout,
        )

    if not spec.is_tradable or spec.reduce_only:
        msg = f"Contract {spec.symbol} is non-tradable or reduce-only"
        checks.append(RiskCheckItem(check_name="contract_tradable", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(RiskCheckItem(check_name="contract_tradable", passed=True, detail="OK"))

    if spec.tick_size is None or spec.tick_size <= _ZERO:
        msg = f"Contract {spec.symbol} missing valid positive tick_size"
        checks.append(RiskCheckItem(check_name="tick_size", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(check_name="tick_size", passed=True, detail=f"{spec.tick_size}")
        )

    if spec.contract_value is None or spec.contract_value <= _ZERO:
        msg = f"Contract {spec.symbol} missing valid positive contract_value"
        checks.append(RiskCheckItem(check_name="contract_value", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(
                check_name="contract_value", passed=True, detail=f"{spec.contract_value}"
            )
        )

    is_option = spec.instrument_kind in {
        InstrumentKind.CALL_OPTION,
        InstrumentKind.PUT_OPTION,
    }
    if is_option:
        _evaluate_option_risk(
            config=config,
            spec=spec,
            quote=proposal.option_quote,
            eval_time=eval_utc,
            checks=checks,
            reasons=reasons,
        )

    # 6. Entry, stop-loss, and target validation
    entry = proposal.entry_price
    stop = proposal.stop_loss
    target = proposal.target_price
    if entry is None or stop is None or target is None or entry <= _ZERO or stop <= _ZERO or target <= _ZERO:
        msg = "Missing or non-positive entry, stop_loss, or target_price"
        checks.append(RiskCheckItem(check_name="price_levels", passed=False, detail=msg))
        reasons.append(msg)
        return RiskDecision(
            approved=False,
            symbol=proposal.symbol,
            direction=proposal.direction,
            checks=checks,
            rejection_reasons=reasons,
            trigger_lockout=trigger_lockout,
        )

    if spec.tick_size is not None and spec.tick_size > _ZERO:
        entry = snap_price_to_tick(entry, spec.tick_size)
        stop = snap_price_to_tick(stop, spec.tick_size)
        target = snap_price_to_tick(target, spec.tick_size)

    if proposal.direction == "LONG":
        if not (stop < entry < target):
            msg = f"Invalid LONG levels: stop={stop}, entry={entry}, target={target}"
            checks.append(RiskCheckItem(check_name="level_ordering", passed=False, detail=msg))
            reasons.append(msg)
            return RiskDecision(
                approved=False,
                symbol=proposal.symbol,
                direction=proposal.direction,
                effective_entry_price=entry,
                effective_stop_loss=stop,
                checks=checks,
                rejection_reasons=reasons,
                trigger_lockout=trigger_lockout,
            )
        stop_dist = entry - stop
        reward_dist = target - entry
    else:
        if not (target < entry < stop):
            msg = f"Invalid SHORT levels: target={target}, entry={entry}, stop={stop}"
            checks.append(RiskCheckItem(check_name="level_ordering", passed=False, detail=msg))
            reasons.append(msg)
            return RiskDecision(
                approved=False,
                symbol=proposal.symbol,
                direction=proposal.direction,
                effective_entry_price=entry,
                effective_stop_loss=stop,
                checks=checks,
                rejection_reasons=reasons,
                trigger_lockout=trigger_lockout,
            )
        stop_dist = stop - entry
        reward_dist = entry - target

    stop_dist_pct = stop_dist / entry
    if stop_dist_pct < config.min_stop_distance_pct:
        msg = (
            f"Stop distance {(stop_dist_pct * _HUNDRED):.3f}% < min "
            f"{(config.min_stop_distance_pct * _HUNDRED):.3f}%"
        )
        checks.append(RiskCheckItem(check_name="stop_distance", passed=False, detail=msg))
        reasons.append(msg)
    elif stop_dist_pct > config.max_stop_distance_pct:
        msg = (
            f"Stop distance {(stop_dist_pct * _HUNDRED):.3f}% > max "
            f"{(config.max_stop_distance_pct * _HUNDRED):.3f}%"
        )
        checks.append(RiskCheckItem(check_name="stop_distance", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(
                check_name="stop_distance",
                passed=True,
                detail=f"{(stop_dist_pct * _HUNDRED):.3f}%",
            )
        )

    planned_rr = reward_dist / stop_dist if stop_dist > _ZERO else _ZERO
    if planned_rr < config.min_risk_reward:
        msg = f"Planned R:R {planned_rr:.2f} < minimum {config.min_risk_reward}"
        checks.append(RiskCheckItem(check_name="min_risk_reward", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(
                check_name="min_risk_reward", passed=True, detail=f"{planned_rr:.2f}R"
            )
        )

    # 7. Position sizing & exposure caps
    if spec.contract_value is None or spec.contract_value <= _ZERO:
        return RiskDecision(
            approved=False,
            symbol=proposal.symbol,
            direction=proposal.direction,
            effective_entry_price=entry,
            effective_stop_loss=stop,
            stop_distance_pct=stop_dist_pct,
            planned_risk_reward=planned_rr,
            checks=checks,
            rejection_reasons=reasons,
            trigger_lockout=trigger_lockout,
        )

    risk_budget_pct = (
        min(config.risk_per_trade_pct, config.options_max_premium_risk_pct)
        if is_option
        else config.risk_per_trade_pct
    )
    max_risk_amount = account.equity * risk_budget_pct

    # Exposure capacities
    current_total_exp = sum(
        (p.notional_exposure for p in account.open_positions), _ZERO
    )
    current_inst_exp = sum(
        (p.notional_exposure for p in account.open_positions if p.symbol == proposal.symbol),
        _ZERO,
    )
    current_und_exp = sum(
        (
            p.notional_exposure
            for p in account.open_positions
            if p.underlying_symbol == proposal.underlying_symbol
        ),
        _ZERO,
    )

    cap_total = account.equity * config.max_total_exposure_pct - current_total_exp
    cap_inst = account.equity * config.max_exposure_per_instrument_pct - current_inst_exp
    cap_und = account.equity * config.max_exposure_per_underlying_pct - current_und_exp
    cap_cash = account.available_cash
    allowed_notional = min(cap_total, cap_inst, cap_und, cap_cash)

    if allowed_notional <= _ZERO:
        msg = "Remaining exposure or available cash capacity is <= 0"
        checks.append(RiskCheckItem(check_name="exposure_caps", passed=False, detail=msg))
        reasons.append(msg)
        return RiskDecision(
            approved=False,
            symbol=proposal.symbol,
            direction=proposal.direction,
            effective_entry_price=entry,
            effective_stop_loss=stop,
            stop_distance_pct=stop_dist_pct,
            planned_risk_reward=planned_rr,
            checks=checks,
            rejection_reasons=reasons,
            trigger_lockout=trigger_lockout,
        )

    # Risk per unit quantity = stop_distance * contract_value (or option premium * contract_value)
    risk_per_unit = stop_dist * spec.contract_value
    notional_per_unit = entry * spec.contract_value
    if risk_per_unit <= _ZERO or notional_per_unit <= _ZERO:
        msg = "Computed unit risk or notional is non-positive"
        checks.append(RiskCheckItem(check_name="position_sizing", passed=False, detail=msg))
        reasons.append(msg)
        return RiskDecision(
            approved=False,
            symbol=proposal.symbol,
            direction=proposal.direction,
            effective_entry_price=entry,
            effective_stop_loss=stop,
            stop_distance_pct=stop_dist_pct,
            planned_risk_reward=planned_rr,
            checks=checks,
            rejection_reasons=reasons,
            trigger_lockout=trigger_lockout,
        )

    qty_by_risk = max_risk_amount / risk_per_unit
    qty_by_exposure = allowed_notional / notional_per_unit
    raw_qty = min(qty_by_risk, qty_by_exposure)

    if proposal.requested_quantity is not None:
        if proposal.requested_quantity <= _ZERO:
            msg = "Requested quantity must be positive"
            checks.append(RiskCheckItem(check_name="quantity", passed=False, detail=msg))
            reasons.append(msg)
            raw_qty = _ZERO
        elif proposal.requested_quantity > raw_qty:
            msg = (
                f"Requested quantity {proposal.requested_quantity} exceeds risk/exposure "
                f"ceiling {raw_qty:.6f}"
            )
            checks.append(RiskCheckItem(check_name="quantity", passed=False, detail=msg))
            reasons.append(msg)
        else:
            raw_qty = proposal.requested_quantity

    try:
        quantized_qty = quantize_to_step(raw_qty, spec.quantity_step)
    except (InvalidOperation, ValueError):
        quantized_qty = _ZERO

    if quantized_qty < spec.min_quantity:
        msg = (
            f"Sized quantity {quantized_qty} < minimum contract quantity "
            f"{spec.min_quantity} (step={spec.quantity_step})"
        )
        checks.append(RiskCheckItem(check_name="quantity_step", passed=False, detail=msg))
        reasons.append(msg)
    else:
        checks.append(
            RiskCheckItem(
                check_name="quantity_step",
                passed=True,
                detail=f"Qty={quantized_qty} (step={spec.quantity_step})",
            )
        )

    notional_exposure = quantized_qty * notional_per_unit
    risk_amount = quantized_qty * risk_per_unit

    if not reasons:
        checks.append(
            RiskCheckItem(
                check_name="exposure_caps",
                passed=True,
                detail=f"Notional={notional_exposure:.2f}, Risk={risk_amount:.2f}",
            )
        )

    approved = len(reasons) == 0 and quantized_qty >= spec.min_quantity
    return RiskDecision(
        approved=approved,
        symbol=proposal.symbol,
        direction=proposal.direction,
        computed_quantity=quantized_qty if approved else _ZERO,
        effective_entry_price=entry,
        effective_stop_loss=stop,
        stop_distance_pct=stop_dist_pct,
        planned_risk_reward=planned_rr,
        risk_amount=risk_amount if approved else _ZERO,
        notional_exposure=notional_exposure if approved else _ZERO,
        checks=checks,
        rejection_reasons=reasons,
        trigger_lockout=trigger_lockout,
    )
