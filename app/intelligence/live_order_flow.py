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


# Task 27A: each supported timeframe is analysed over its OWN trailing window
# [now - window, now] (start and end inclusive).  Previously every timeframe
# silently reused one 5-minute window (audit RT-C2).
TIMEFRAME_WINDOWS: dict[str, timedelta] = {
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
}
_MAX_WINDOW = max(TIMEFRAME_WINDOWS.values())
_RETENTION = _MAX_WINDOW + timedelta(minutes=1)


@dataclass
class _SymbolState:
    trades: deque[TradePrint]
    book: BookSnapshot | None = None
    last_trade_at: datetime | None = None
    last_book_at: datetime | None = None
    unknown_side_count: int = 0
    # Trades at/before this instant were evicted by capacity pressure.
    evicted_through: datetime | None = None


class LiveOrderFlowService:
    """Consumes a :class:`DeltaMarketFeedClient` and produces live order-flow reports."""

    def __init__(
        self,
        feed: DeltaMarketFeedClient,
        *,
        trade_window: int = 200_000,
        default_lookback: timedelta | None = None,
        timeframe_windows: dict[str, timedelta] | None = None,
        stale_trade_seconds: float = 60.0,
        stale_book_seconds: float = 30.0,
    ) -> None:
        self._feed = feed
        self._trade_window = max(100, trade_window)
        # ``default_lookback`` is kept for backwards compatibility: when given it
        # is only used for timeframes with no configured window.
        self._default_lookback = default_lookback
        self._windows = dict(timeframe_windows or TIMEFRAME_WINDOWS)
        self._retention = max(self._windows.values(), default=_MAX_WINDOW) + timedelta(minutes=1)
        self._stale_trade_seconds = stale_trade_seconds
        self._stale_book_seconds = stale_book_seconds
        self._state: dict[str, _SymbolState] = {}
        self._consumer_task: asyncio.Task[None] | None = None
        self._stopping = False
        # Coverage tracking is armed by start() / mark_observation_start(): from
        # then on a window reaching back before observation began (or before a
        # feed gap ended) is reported as insufficient history.  Un-armed
        # services (unit tests feeding synthetic prints) assume full coverage.
        self._observation_start: datetime | None = None
        self._gap_end: datetime | None = None

    # ---- lifecycle -------------------------------------------------------------------

    def start(self) -> asyncio.Task[None]:
        if self._consumer_task is None or self._consumer_task.done():
            self._stopping = False
            if self._observation_start is None:
                self._observation_start = datetime.now(timezone.utc)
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
        if len(st.trades) == st.trades.maxlen:
            # Capacity eviction: data older than the oldest retained print is gone.
            st.evicted_through = st.trades[0].timestamp
        retention_cutoff = ev.exchange_timestamp - self._retention
        while st.trades and st.trades[0].timestamp < retention_cutoff:
            st.trades.popleft()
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
                self.note_feed_gap_ended()
                logger.info("live_order_flow: feed reconnected (attempt=%d)", ev.attempt)
            elif isinstance(ev, FeedAckEvent):
                logger.debug("live_order_flow: subscription ack %s %s", ev.channel, ev.symbols)

    def note_feed_gap_ended(self, at: datetime | None = None) -> None:
        """Record that the feed was interrupted: trades before *at* are not
        completely observed, so windows reaching back past it are partial."""
        at = at or datetime.now(timezone.utc)
        self._gap_end = max(self._gap_end or at, at)

    def mark_observation_start(self, at: datetime) -> None:
        self._observation_start = at

    def _coverage_start(self, st: _SymbolState) -> datetime | None:
        if self._observation_start is None:
            return None
        cands = [self._observation_start, self._gap_end, st.evicted_through]
        return max(c for c in cands if c is not None)

    # ---- warm-up ---------------------------------------------------------------------

    def warmup_status(self, now: datetime | None = None) -> dict:
        """Per-timeframe readiness of the order-flow windows (Task 27A-F policy).

        Historical backfill is impossible (the exchange exposes only the latest
        ~50 prints) and persisting aggregates is deliberately out of scope, so
        after (re)start every window must be observed live.  This reports, per
        timeframe, how much of the window has been covered and when it will be
        ready, so a cold 4h window is a *visible, expected* state — not an
        unexplained gap.  Un-armed services (no observation start) report ready.
        """
        now_dt = now or datetime.now(timezone.utc)
        out: dict[str, dict] = {}
        for tf, win in self._windows.items():
            need = win.total_seconds()
            if self._observation_start is None:
                out[tf] = {"ready": True, "coverage_seconds": need, "eta_seconds": 0, "window_seconds": need}
                continue
            base = max(x for x in (self._observation_start, self._gap_end) if x is not None)
            start = max([base] + [c for c in (self._coverage_start(st) for st in self._state.values()) if c])
            have = max(0.0, (now_dt - start).total_seconds())
            out[tf] = {
                "ready": have >= need,
                "coverage_seconds": round(min(have, need), 1),
                "eta_seconds": round(max(0.0, need - have), 1),
                "window_seconds": need,
            }
        return out

    # ---- health ----------------------------------------------------------------------

    def health_snapshot(self) -> dict:
        """Non-blocking, secret-free operational status of the live order-flow path."""
        feed_state = "unknown"
        feed: dict = {}
        snap_fn = getattr(self._feed, "status_snapshot", None)
        if callable(snap_fn):
            feed = snap_fn()
            feed_state = feed.get("state", "unknown")
        consumer_alive = self._consumer_task is not None and not self._consumer_task.done()
        state = feed_state
        if state in ("healthy", "degraded", "connecting", "reconnecting") and not consumer_alive:
            # Feed may be fine but nobody is consuming it: data is not flowing to reports.
            state = "failed" if self._consumer_task is not None else "disconnected"
        return {
            "state": state,
            "feed_state": feed_state,
            "consumer_alive": consumer_alive,
            "symbols": self.symbols(),
            "feed": feed,
            "stale_after_seconds": self._stale_trade_seconds,
            "warmup": self.warmup_status(),
        }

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
        window = lookback or self._windows.get(timeframe) or self._default_lookback
        if window is None:
            raise ValueError(f"unsupported order-flow timeframe: {timeframe!r}")
        st = self._state.get(symbol)
        notes: list[str] = [f"window_seconds={int(window.total_seconds())}"]

        trades: Iterable[TradePrint] | None
        book: BookSnapshot | None
        if st is None:
            trades = None
            book = None
            notes.append("no_live_state_for_symbol")
        else:
            cutoff = now_dt - window
            book = st.book
            cov = self._coverage_start(st)
            if cov is not None and cov > cutoff:
                # Not enough observed history for this timeframe: report it
                # explicitly instead of presenting a shorter window's numbers.
                trades = None
                have = max(0.0, (now_dt - cov).total_seconds())
                notes.append(
                    f"insufficient_history[{timeframe}]:have={int(have)}s:need={int(window.total_seconds())}s"
                )
            else:
                trades = [t for t in st.trades if cutoff <= t.timestamp <= now_dt]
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

        trades_list = list(trades) if trades is not None else []
        report = build_order_flow_report(
            timeframe=timeframe,  # type: ignore[arg-type]
            trade_prints=trades_list if trades_list else None,
            book_snapshot=book,
        )
        if notes:
            report = report.model_copy(update={"notes": [*report.notes, *notes]})
        return report
