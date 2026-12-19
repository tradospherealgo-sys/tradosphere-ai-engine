"""Order-flow adapter.

Clean interface for ingesting trade prints and order-book snapshots so that
CVD / delta / imbalance / absorption signals can be computed when (and ONLY
when) genuine data is available.

Current state of Delta Exchange India integration in this repo:
    - `app/exchange/delta_ws.py` subscribes to candlestick channels only.
    - Public trade prints and L2 book depth channels are NOT subscribed and
      NOT persisted.
    - Historical trade tape is NOT available.
Consequence: by default, `build_order_flow_report()` returns a report with
`availability.trade_prints = False`, numeric fields None, missing channels
listed. Callers (fusion, API) treat order-flow signals as unavailable and
MUST NOT fabricate them from OHLCV.

Integrity rules (H7):
    - Trade prints are chronologically sorted and de-duplicated by
      `trade_id` when provided. When `trade_id` is None, prints with
      identical (timestamp, price, size, side) within the same window are
      treated as duplicates.
    - Out-of-order prints (timestamp less than the previous accepted print)
      are DROPPED, counted in `out_of_order_dropped`, and surfaced in notes.
    - CVD is a running sum from `cvd_seed`; session rollover is the caller's
      responsibility.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from app.intelligence.schemas import OrderFlowAvailability, OrderFlowReport
from app.market_data.normalizer import SupportedResolution


@dataclass(frozen=True)
class TradePrint:
    timestamp: datetime
    price: float
    size: float
    side: Literal["buy", "sell"]
    trade_id: str | None = None


@dataclass(frozen=True)
class BookLevel:
    price: float
    size: float


@dataclass(frozen=True)
class BookSnapshot:
    timestamp: datetime
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]


def classify_tick_rule(prints: Sequence[TradePrint]) -> list[TradePrint]:
    """Re-classify prints using the tick rule: buy on uptick, sell on downtick,
    carry-forward on ties."""
    out: list[TradePrint] = []
    prev_price: float | None = None
    prev_side: Literal["buy", "sell"] = "buy"
    for p in prints:
        if prev_price is None:
            out.append(p)
            prev_price = p.price
            prev_side = p.side
            continue
        side: Literal["buy", "sell"]
        if p.price > prev_price:
            side = "buy"
        elif p.price < prev_price:
            side = "sell"
        else:
            side = prev_side
        out.append(
            TradePrint(
                timestamp=p.timestamp,
                price=p.price,
                size=p.size,
                side=side,
                trade_id=p.trade_id,
            )
        )
        prev_price = p.price
        prev_side = side
    return out


def _dedupe_and_order(
    prints: Sequence[TradePrint],
) -> tuple[list[TradePrint], int, int]:
    """Return (accepted, duplicates_dropped, out_of_order_dropped)."""
    seen_ids: set[str] = set()
    seen_fingerprints: set[tuple[datetime, float, float, str]] = set()
    accepted: list[TradePrint] = []
    last_ts: datetime | None = None
    dup = 0
    ooo = 0
    for p in prints:
        if p.trade_id is not None:
            if p.trade_id in seen_ids:
                dup += 1
                continue
            seen_ids.add(p.trade_id)
        else:
            fp = (p.timestamp, p.price, p.size, p.side)
            if fp in seen_fingerprints:
                dup += 1
                continue
            seen_fingerprints.add(fp)
        if last_ts is not None and p.timestamp < last_ts:
            ooo += 1
            continue
        accepted.append(p)
        last_ts = p.timestamp
    return accepted, dup, ooo


def compute_from_trades(
    prints: Sequence[TradePrint],
    *,
    timeframe: SupportedResolution,
    cvd_seed: float = 0.0,
    absorption_price_tolerance: float = 0.0,
    absorption_min_volume: float = 0.0,
) -> OrderFlowReport:
    """Compute buy/sell/delta/CVD and absorption from real prints (H7)."""
    accepted, dup, ooo = _dedupe_and_order(prints)
    availability = OrderFlowAvailability(
        trade_prints=True,
        historical_trades=False,
        missing_channels=["l2_book_snapshot", "historical_trade_tape"],
    )
    notes = [
        "trade_prints_source:live_adapter",
        "absorption_params_default_zero_means_feature_disabled",
        "cvd_session_rollover_is_callers_responsibility",
    ]
    if dup:
        notes.append(f"duplicates_dropped={dup}")
    if ooo:
        notes.append(f"out_of_order_dropped={ooo}")
    if not accepted:
        return OrderFlowReport(
            timeframe=timeframe,
            availability=availability,
            duplicates_dropped=dup,
            out_of_order_dropped=ooo,
            notes=notes + ["empty_trade_window"],
        )

    buy_volume = sum(p.size for p in accepted if p.side == "buy")
    sell_volume = sum(p.size for p in accepted if p.side == "sell")
    delta = buy_volume - sell_volume
    running = cvd_seed
    for p in accepted:
        running += p.size if p.side == "buy" else -p.size
    cvd = running

    pressure: Literal["buy", "sell", "balanced", "unknown"]
    if sell_volume == 0 and buy_volume > 0:
        pressure = "buy"
    elif buy_volume == 0 and sell_volume > 0:
        pressure = "sell"
    elif buy_volume > sell_volume * 1.1:
        pressure = "buy"
    elif sell_volume > buy_volume * 1.1:
        pressure = "sell"
    else:
        pressure = "balanced"

    absorption: list[datetime] = []
    if absorption_price_tolerance > 0 and absorption_min_volume > 0:
        i = 0
        while i < len(accepted):
            anchor = accepted[i]
            j = i + 1
            cum = anchor.size
            while (
                j < len(accepted)
                and abs(accepted[j].price - anchor.price) <= absorption_price_tolerance
            ):
                cum += accepted[j].size
                j += 1
            if cum >= absorption_min_volume and j - i >= 3:
                absorption.append(anchor.timestamp)
            i = j if j > i + 1 else i + 1

    return OrderFlowReport(
        timeframe=timeframe,
        availability=availability,
        buy_volume=buy_volume,
        sell_volume=sell_volume,
        delta=delta,
        cvd=cvd,
        absorption_candidates=absorption,
        aggressive_pressure=pressure,
        duplicates_dropped=dup,
        out_of_order_dropped=ooo,
        notes=notes,
    )


def compute_book_imbalance(snapshot: BookSnapshot, *, depth: int = 5) -> float | None:
    if not snapshot.bids or not snapshot.asks:
        return None
    bids = sum(b.size for b in snapshot.bids[:depth])
    asks = sum(a.size for a in snapshot.asks[:depth])
    total = bids + asks
    if total <= 0:
        return None
    return (bids - asks) / total


def build_order_flow_report(
    *,
    timeframe: SupportedResolution,
    trade_prints: Sequence[TradePrint] | None = None,
    book_snapshot: BookSnapshot | None = None,
) -> OrderFlowReport:
    """Build the per-timeframe order-flow report based on what is available."""
    missing: list[str] = []
    if trade_prints is None:
        missing.append("public_trade_prints")
    if book_snapshot is None:
        missing.append("l2_book_snapshot")
    missing.append("historical_trade_tape")

    if trade_prints is None and book_snapshot is None:
        return OrderFlowReport(
            timeframe=timeframe,
            availability=OrderFlowAvailability(
                trade_prints=False,
                book_l2_snapshot=False,
                book_l2_updates=False,
                historical_trades=False,
                missing_channels=missing,
            ),
            notes=[
                "order_flow_unavailable:no_trade_or_book_feed_wired",
                "do_not_infer_order_flow_from_ohlcv_candles",
            ],
        )

    base = (
        compute_from_trades(trade_prints, timeframe=timeframe)
        if trade_prints is not None
        else OrderFlowReport(
            timeframe=timeframe,
            availability=OrderFlowAvailability(
                trade_prints=False,
                book_l2_snapshot=book_snapshot is not None,
                missing_channels=missing,
            ),
        )
    )
    book_imb = compute_book_imbalance(book_snapshot) if book_snapshot is not None else None
    availability = OrderFlowAvailability(
        trade_prints=trade_prints is not None,
        book_l2_snapshot=book_snapshot is not None,
        book_l2_updates=False,
        historical_trades=False,
        missing_channels=missing,
    )
    return base.model_copy(update={"availability": availability, "book_imbalance": book_imb})
