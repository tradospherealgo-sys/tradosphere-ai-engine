"""Single limit-entry fill model shared by paper trading and backtesting.

Both engines treat a strategy entry as a resting LIMIT order at the planned
entry price:

* A LONG limit fills only once the market trades at or below the limit; a SHORT
  limit fills only once the market trades at or above it.
* When the market is already through the limit (a gap, or a marketable order),
  the fill happens at the market price, never at the stale limit price.
* Slippage is applied afterwards by the caller, always adversely.

Paper trading passes the live executable price (best ask for a buy, best bid
for a sell, falling back to last trade). Backtesting passes the bar open (a gap
through the limit fills at the open) and otherwise fills at the limit when the
bar's range touches it.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from app.strategy.schemas import TradeSetup

EntryPriceMode = Literal["midpoint", "near_edge"]
Direction = Literal["LONG", "SHORT"]

DEFAULT_ENTRY_PRICE_MODE: EntryPriceMode = "midpoint"


def select_planned_entry_price(setup: TradeSetup, mode: EntryPriceMode = DEFAULT_ENTRY_PRICE_MODE) -> float:
    """Return the limit price for a setup's entry zone (identical in paper and backtest)."""
    if setup.entry_zone is None:
        raise ValueError("setup has no entry zone")
    if mode == "midpoint":
        return setup.entry_zone.midpoint
    if setup.direction == "LONG":
        return setup.entry_zone.high
    return setup.entry_zone.low


def is_limit_marketable(direction: Direction, limit_price: Decimal, market_price: Decimal) -> bool:
    """True when a limit order would execute immediately against ``market_price``."""
    if direction == "LONG":
        return market_price <= limit_price
    return market_price >= limit_price


def marketable_limit_fill_price(
    direction: Direction, limit_price: Decimal, market_price: Decimal
) -> Decimal | None:
    """Fill base price for a limit order checked against a point-in-time market price.

    Returns ``None`` when the limit is not reached. When it is reached the fill is
    at the market price, which is the limit price or better.
    """
    if limit_price <= 0 or market_price <= 0:
        return None
    if not is_limit_marketable(direction, limit_price, market_price):
        return None
    return market_price


def bar_limit_fill_price(
    direction: Direction,
    limit_price: Decimal,
    *,
    bar_open: Decimal,
    bar_low: Decimal,
    bar_high: Decimal,
) -> Decimal | None:
    """Fill base price for a resting limit order processed against one OHLC bar.

    A gap through the limit fills at the open; otherwise the limit fills at its
    own price if the bar's range touches it. ``None`` means no fill on this bar.
    """
    gap_fill = marketable_limit_fill_price(direction, limit_price, bar_open)
    if gap_fill is not None:
        return gap_fill
    touched = bar_low <= limit_price if direction == "LONG" else bar_high >= limit_price
    return limit_price if touched else None


def executable_reference_price(
    direction: Direction,
    *,
    best_bid: float | None,
    best_ask: float | None,
    last_price: float | None,
) -> Decimal | None:
    """Price a market participant could actually trade at: ask to buy, bid to sell."""
    side_quote = best_ask if direction == "LONG" else best_bid
    for candidate in (side_quote, last_price):
        if candidate is not None and candidate > 0:
            return Decimal(str(candidate))
    return None


def stop_exit_base_price(direction: Direction, stop: Decimal, bar_open: Decimal | None) -> Decimal:
    """Price a triggered stop: at the stop, or at the open when the bar gapped through it.

    A long stopped by a bar that opens below the stop cannot exit at the stop; it exits
    at the open (worse). Shared by the backtest and paper engines (P2-04).
    """
    if bar_open is None:
        return stop
    return min(bar_open, stop) if direction == "LONG" else max(bar_open, stop)


def target_exit_base_price(direction: Direction, target: Decimal, bar_open: Decimal | None) -> Decimal:
    """Price a reached target: at the target, or at the open when the bar gapped past it."""
    if bar_open is None:
        return target
    return max(bar_open, target) if direction == "LONG" else min(bar_open, target)
