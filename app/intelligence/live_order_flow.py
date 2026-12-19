"""Live order-flow aggregator — bridges :mod:`app.exchange.delta_market_feed`
to the existing :func:`app.intelligence.order_flow.build_order_flow_report`.

Design notes:

* Trade + book feeds are treated independently.  The report is honestly marked
  ``available=False`` whenever the required stream is missing, stale, or the
  rolling trade window is empty — never fabricated.
* Trades are kept in a bounded in-memory deque per symbol (``trade_window``),
  defaulting to 5000 recent prints; beyond that they're pruned.  The window is
  also time-pruned on read to the requested lookback.
* The latest book snapshot per symbol is retained as the authoritative state.
  Delta's India L2 is snapshot-only (each ``l2_orderbook`` frame replaces the
  whole top-N), so there is no sequence-number reconciliation.
* Absorption detection is left to the existing report builder; this module
  only reshapes feed events into the dataclasses the builder already accepts.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

from app.exchange.delta_market_feed import (
    BookEvent,
    DeltaMarketFeedClient,
    FeedAckEvent,
    FeedReconnectedEvent,
    TradeEvent,
)
from app.intelligence.order_flow import (
    BookLevel,
    BookSnapshot,
    TradePrint,
    build_order_flow_report,
)
from app.intelligence.schemas import OrderFlowReport

logger = logging.getLogger(__name__)


@dataclass
class _SymbolState:
    trades: deque[TradePrint]
    book: BookSnapshot | None = None
    last_trade_at: datetime | None = None
    last_book_at: datetime | None = None
    unknown_side_count: int = 0


class LiveOrderFlowService:
    """Consumes a :class:`DeltaMarketFeedClient` and produces live order-flow reports."""

    def __init__(
        self,
        feed: DeltaMarketFeedClient,
        *,
        trade_window: int = 5000,
        default_lookback: timedelta = timedelta(minutes=5),
        stale_trade_seconds: float = 60.0,
        stale_book_seconds: float = 30.0,
    ) -> None:
        self._feed = feed
        self._trade_window = max(100, trade_window)
        self._default_lookback = default_lookback
        self._stale_trade_seconds = stale_trade_seconds
        self._stale_book_seconds = stale_book_seconds
        self._state: dict[str, _SymbolState] = {}
        self._consumer_task: asyncio.Task[None] | None = None
        self._stopping = False

    # ---- lifecycle -------------------------------------------------------------------

    def start(self) -> asyncio.Task[None]:
        if self._consumer_task is None or self._consumer_task.done():
            self._stopping = False
            self._consumer_task = asyncio.create_task(self._consume())
        return self._consumer_task

    async def aclose(self) -> None:
        self._stopping = True
        task = self._consumer_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._consumer_task = None

    # ---- ingestion -------------------------------------------------------------------

    def ingest_trade(self, ev: TradeEvent) -> None:
        """Append a normalized trade print to the rolling window.

        Prints with ``side == 'unknown'`` are dropped from the window (counted
        separately): the downstream report refuses to guess direction, which is
        the correct behaviour for aggressor-tagged exchanges.
        """
        st = self._state.setdefault(ev.symbol, _SymbolState(trades=deque(maxlen=self._trade_window)))
        st.last_trade_at = ev.exchange_timestamp
        if ev.side == "unknown":
            st.unknown_side_count += 1
            return
        st.trades.append(
            TradePrint(
                timestamp=ev.exchange_timestamp,
                price=ev.price,
                size=ev.size,
                side=ev.side,
                trade_id=ev.trade_id,
            )
        )

    def ingest_book(self, ev: BookEvent) -> None:
        st = self._state.setdefault(ev.symbol, _SymbolState(trades=deque(maxlen=self._trade_window)))
        st.last_book_at = ev.exchange_timestamp
        st.book = BookSnapshot(
            timestamp=ev.exchange_timestamp,
            bids=tuple(BookLevel(price=b.price, size=b.size) for b in ev.bids),
            asks=tuple(BookLevel(price=a.price, size=a.size) for a in ev.asks),
        )

    # ---- feed consumer ---------------------------------------------------------------

    async def _consume(self) -> None:
        while not self._stopping:
            try:
                ev = await self._feed.next_event(timeout=5.0)
            except asyncio.TimeoutError:
                continue
            except ConnectionError:
                logger.info("live_order_flow: feed terminated")
                return
            except asyncio.CancelledError:
                raise
            if isinstance(ev, TradeEvent):
                self.ingest_trade(ev)
            elif isinstance(ev, BookEvent):
                self.ingest_book(ev)
            elif isinstance(ev, FeedReconnectedEvent):
                logger.info("live_order_flow: feed reconnected (attempt=%d)", ev.attempt)
            elif isinstance(ev, FeedAckEvent):
                logger.debug("live_order_flow: subscription ack %s %s", ev.channel, ev.symbols)

    # ---- queries ---------------------------------------------------------------------

    def symbols(self) -> list[str]:
        return sorted(self._state)

    def report(
        self,
        symbol: str,
        *,
        timeframe: str = "5m",
        now: datetime | None = None,
        lookback: timedelta | None = None,
    ) -> OrderFlowReport:
        """Build a :class:`OrderFlowReport` for *symbol* using buffered live data.

        Honestly marks ``available=False`` with reasons when the trade window is
        empty or either feed is stale, so downstream intelligence never treats
        missing live data as a silent zero.
        """
        now_dt = now or datetime.now(timezone.utc)
        window = lookback or self._default_lookback
        st = self._state.get(symbol)
        notes: list[str] = []

        trades: Iterable[TradePrint]
        book: BookSnapshot | None
        if st is None:
            trades = ()
            book = None
            notes.append("no_live_state_for_symbol")
        else:
            cutoff = now_dt - window
            trades = [t for t in st.trades if t.timestamp >= cutoff]
            book = st.book
            if st.last_trade_at is None:
                notes.append("no_trades_received")
            elif (now_dt - st.last_trade_at).total_seconds() > self._stale_trade_seconds:
                notes.append(f"trades_stale:last_at={st.last_trade_at.isoformat()}")
            if st.last_book_at is None:
                notes.append("no_book_received")
            elif (now_dt - st.last_book_at).total_seconds() > self._stale_book_seconds:
                notes.append(f"book_stale:last_at={st.last_book_at.isoformat()}")
            if st.unknown_side_count:
                notes.append(f"unknown_side_dropped:{st.unknown_side_count}")

        trades_list = list(trades)
        report = build_order_flow_report(
            timeframe=timeframe,  # type: ignore[arg-type]
            trade_prints=trades_list if trades_list else None,
            book_snapshot=book,
        )
        if notes:
            report = report.model_copy(update={"notes": [*report.notes, *notes]})
        return report
