"""Delta Exchange India public market-data feed: trades + L2 order book.

This is a focused async client separate from :mod:`app.exchange.delta_ws`
(the candles client) so that trade / book ingestion can scale and fail
independently.  It uses only PUBLIC channels on
``wss://socket.india.delta.exchange``:

* ``all_trades``          — individual taker prints (one trade per frame)
* ``all_trades_snapshot`` — initial burst of recent prints on subscribe
* ``l2_orderbook``        — FULL top-N buy/sell snapshot on every update

Delta's India public feed delivers the L2 book as a full snapshot on every
tick rather than incremental deltas, so there is no sequence number to
reconcile.  The feed client therefore treats each ``l2_orderbook`` frame
as authoritative and the book is replaced atomically.  Sequence-gap logic
on the trade stream uses the exchange's microsecond ``timestamp`` as the
monotone key.

Aggressor rule:  the exchange tags prints with ``buyer_role`` and
``seller_role`` of either ``taker`` or ``maker``.  The taker is the
aggressor, so ``buyer_role == "taker"`` → ``side = "buy"``, otherwise
``side = "sell"``.  Frames that do not carry a role pair are classified
as ``unknown`` and flagged.

The client exposes:

* :meth:`DeltaMarketFeedClient.run` — managed run loop with exponential
  backoff + jitter reconnection and subscription restoration.
* :meth:`DeltaMarketFeedClient.next_event` — async iterator for
  normalized :class:`TradeEvent` and :class:`BookEvent` values.
* :meth:`DeltaMarketFeedClient.health` — independent per-feed health,
  since an open WebSocket does not mean market data is healthy.

Secrets are never read or logged here: only PUBLIC channels are used,
no API key is involved, and malformed frames are dropped with a count
rather than echoed to logs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

logger = logging.getLogger(__name__)

DEFAULT_INDIA_PUBLIC_WS_URL = "wss://socket.india.delta.exchange"

TRADE_CHANNEL = "all_trades"
BOOK_CHANNEL = "l2_orderbook"


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TradeEvent:
    """A single public print, normalized."""

    symbol: str
    price: float
    size: float
    side: Literal["buy", "sell", "unknown"]
    exchange_timestamp: datetime
    received_at: datetime
    trade_id: str


@dataclass(frozen=True, slots=True)
class BookLevelEvent:
    price: float
    size: float


@dataclass(frozen=True, slots=True)
class BookEvent:
    """Full top-N L2 snapshot."""

    symbol: str
    bids: tuple[BookLevelEvent, ...]  # sorted descending
    asks: tuple[BookLevelEvent, ...]  # sorted ascending
    exchange_timestamp: datetime
    received_at: datetime


@dataclass(frozen=True, slots=True)
class FeedAckEvent:
    channel: str
    symbols: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FeedReconnectedEvent:
    attempt: int


FeedEvent = TradeEvent | BookEvent | FeedAckEvent | FeedReconnectedEvent


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@dataclass
class FeedHealth:
    """Independent liveness snapshot for the trade and book streams."""

    connected: bool = False
    trade_last_at: float | None = None
    book_last_at: float | None = None
    trade_count: int = 0
    book_count: int = 0
    trade_duplicates: int = 0
    trade_out_of_order: int = 0
    malformed_dropped: int = 0
    unknown_side: int = 0
    reconnects: int = 0
    # Task 27A lifecycle diagnostics (no secrets: exception *type names* only).
    last_message_at: float | None = None  # any parsed frame (trade/book/ack), monotonic
    sessions_started: int = 0
    sessions_recovered: int = 0  # sessions that met the "stable recovery" definition
    consecutive_failures: int = 0  # current retry-budget usage
    last_error_type: str | None = None
    budget_exhausted: bool = False
    recovery_cycles: int = 0  # automatic recovery cycles consumed since last stable session
    recovery_exhausted: bool = False  # terminal: all cycles used, manual start() required


@dataclass
class _SymbolTradeState:
    last_ts_us: int = 0
    seen_ids: set[str] = field(default_factory=set)
    # Bounded recent-id window; prevents unbounded memory.
    id_fifo: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


class FeedParseError(Exception):
    """Raised for malformed / unexpected payloads.  Non-fatal; frames are dropped."""


def _classify_side(payload: dict[str, Any]) -> Literal["buy", "sell", "unknown"]:
    buyer = payload.get("buyer_role")
    seller = payload.get("seller_role")
    if buyer == "taker" and seller == "maker":
        return "buy"
    if seller == "taker" and buyer == "maker":
        return "sell"
    return "unknown"


def _to_dt(ts_us: int | float | str) -> datetime:
    """Convert Delta's microsecond timestamp into a UTC datetime."""
    val = int(ts_us)
    return datetime.fromtimestamp(val / 1_000_000.0, tz=timezone.utc)


def _parse_trade_record(symbol: str, rec: dict[str, Any], received_at: datetime) -> TradeEvent:
    try:
        price = float(rec["price"])
        size = float(rec["size"])
        ts_us = int(rec["timestamp"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedParseError(f"bad trade record: {exc}") from exc
    side = _classify_side(rec)
    trade_id = str(rec.get("id") or f"{symbol}:{ts_us}:{price}:{size}:{side}")
    return TradeEvent(
        symbol=symbol,
        price=price,
        size=size,
        side=side,
        exchange_timestamp=_to_dt(ts_us),
        received_at=received_at,
        trade_id=trade_id,
    )


def _parse_book_side(items: Any) -> tuple[BookLevelEvent, ...]:
    if not isinstance(items, list):
        raise FeedParseError("book side not a list")
    out: list[BookLevelEvent] = []
    for lvl in items:
        if not isinstance(lvl, dict):
            raise FeedParseError("book level not a dict")
        try:
            price = float(lvl["limit_price"])
            size = float(lvl["size"])
        except (KeyError, TypeError, ValueError) as exc:
            raise FeedParseError(f"bad book level: {exc}") from exc
        out.append(BookLevelEvent(price=price, size=size))
    return tuple(out)


def parse_frame(
    raw: str | bytes,
    *,
    received_at: datetime,
) -> list[TradeEvent] | BookEvent | FeedAckEvent | None:
    """Parse one Delta WS frame into zero or more normalized events.

    Returns ``None`` for heartbeats or unrecognized but well-formed frames.
    Raises :class:`FeedParseError` for malformed JSON / schema.
    """
    if isinstance(raw, bytes):
        raise FeedParseError("binary frame")
    try:
        msg = json.loads(raw)
    except ValueError as exc:
        raise FeedParseError(f"bad json: {exc}") from exc
    if not isinstance(msg, dict):
        raise FeedParseError("top-level not an object")

    mtype = msg.get("type")
    if mtype == "subscriptions":
        channels = msg.get("channels", [])
        if not isinstance(channels, list):
            raise FeedParseError("subscriptions.channels not a list")
        # Return a single ack event for each channel in the list by collapsing.
        # For simplicity emit one ack per channel.name with aggregated symbols.
        return FeedAckEvent(
            channel=",".join(sorted({str(c.get("name", "")) for c in channels if isinstance(c, dict)})),
            symbols=tuple(sorted({s for c in channels if isinstance(c, dict) for s in c.get("symbols", []) if isinstance(s, str)})),
        )
    if mtype == "pong" or mtype is None:
        return None

    if mtype == "all_trades":
        symbol = msg.get("symbol")
        if not isinstance(symbol, str):
            raise FeedParseError("all_trades missing symbol")
        return [_parse_trade_record(symbol, msg, received_at)]

    if mtype == "all_trades_snapshot":
        symbol = msg.get("symbol")
        trades = msg.get("trades", [])
        if not isinstance(symbol, str) or not isinstance(trades, list):
            raise FeedParseError("all_trades_snapshot malformed")
        out: list[TradeEvent] = []
        for rec in trades:
            if isinstance(rec, dict):
                out.append(_parse_trade_record(symbol, rec, received_at))
        # Delta sends snapshot bursts newest-first; emit oldest-first so
        # downstream CVD computations see chronological order (Task 25A).
        out.sort(key=lambda e: e.exchange_timestamp)
        return out

    if mtype == "l2_orderbook":
        symbol = msg.get("symbol")
        if not isinstance(symbol, str):
            raise FeedParseError("l2_orderbook missing symbol")
        bids = _parse_book_side(msg.get("buy", []))
        asks = _parse_book_side(msg.get("sell", []))
        ts_us = msg.get("timestamp") or msg.get("last_updated_at")
        if ts_us is None:
            exch_ts = received_at
        else:
            try:
                exch_ts = _to_dt(ts_us)
            except (TypeError, ValueError):
                exch_ts = received_at
        # Sort defensively — Delta sends bids desc / asks asc, but enforce invariants.
        bids_sorted = tuple(sorted(bids, key=lambda b: -b.price))
        asks_sorted = tuple(sorted(asks, key=lambda a: a.price))
        if bids_sorted and asks_sorted and bids_sorted[0].price >= asks_sorted[0].price:
            raise FeedParseError(
                f"crossed book: best_bid={bids_sorted[0].price} best_ask={asks_sorted[0].price}"
            )
        return BookEvent(
            symbol=symbol,
            bids=bids_sorted,
            asks=asks_sorted,
            exchange_timestamp=exch_ts,
            received_at=received_at,
        )

    # error / ignored frame
    if mtype == "error":
        detail = msg.get("message") or msg.get("error") or "unknown error"
        raise FeedParseError(f"server error frame: {detail}")

    return None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class _WsConn(Protocol):
    async def send(self, msg: str | bytes) -> Any: ...
    async def recv(self) -> str | bytes: ...
    async def close(self, code: int = 1000, reason: str = "") -> Any: ...


class DeltaMarketFeedClient:
    """Public trade + L2 book client for Delta Exchange India."""

    def __init__(
        self,
        *,
        symbols: Sequence[str],
        channels: Sequence[str] = (TRADE_CHANNEL, BOOK_CHANNEL),
        url: str = DEFAULT_INDIA_PUBLIC_WS_URL,
        open_timeout: float = 10.0,
        stale_trade_seconds: float = 60.0,
        stale_book_seconds: float = 30.0,
        max_reconnect_attempts: int = 10,
        reconnect_backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 30.0,
        jitter_factor: float = 0.25,
        max_queue_size: int = 4096,
        trade_id_memory: int = 4096,
        stable_session_seconds: float = 5.0,
        stale_message_seconds: float = 60.0,
        max_recovery_cycles: int = 5,
        recovery_cooldown_seconds: float = 60.0,
        max_recovery_cooldown_seconds: float = 900.0,
        connect_fn: Callable[[str], Awaitable[_WsConn]] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        clean = [s.strip() for s in symbols if s and s.strip()]
        if not clean:
            raise ValueError("at least one symbol required")
        allowed_channels = {TRADE_CHANNEL, BOOK_CHANNEL}
        bad = set(channels) - allowed_channels
        if bad:
            raise ValueError(f"unsupported channels: {sorted(bad)}")
        if max_reconnect_attempts < 0:
            raise ValueError("max_reconnect_attempts must be >= 0")
        if trade_id_memory <= 0:
            raise ValueError("trade_id_memory must be > 0")

        self.url = url
        self.symbols = tuple(clean)
        self.channels = tuple(channels)
        self.open_timeout = open_timeout
        self.stale_trade_seconds = stale_trade_seconds
        self.stale_book_seconds = stale_book_seconds
        self.max_reconnect_attempts = max_reconnect_attempts
        self.reconnect_backoff_seconds = reconnect_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.jitter_factor = jitter_factor
        self.trade_id_memory = trade_id_memory
        # A session counts as a *recovered* session (and refunds the retry
        # budget) only after it has delivered at least one data frame AND stayed
        # up this long.  Without the duration condition a server that accepts the
        # socket, emits one frame and drops would keep the budget permanently
        # refilled and the loop would never terminate.
        self.stable_session_seconds = stable_session_seconds
        self.stale_message_seconds = stale_message_seconds
        # Bounded automatic recovery from ``failed``: after the retry budget is
        # exhausted the run loop cools down (60 s, doubling, capped) and starts a
        # fresh budget, at most ``max_recovery_cycles`` times in a row.  A stable
        # session resets the cycle count.  0 disables auto-recovery.
        self.max_recovery_cycles = max(0, max_recovery_cycles)
        self.recovery_cooldown_seconds = recovery_cooldown_seconds
        self.max_recovery_cooldown_seconds = max_recovery_cooldown_seconds

        self._connect_fn = connect_fn or self._default_connect
        self._clock = clock_fn or time.monotonic
        self._events: asyncio.Queue[FeedEvent] = asyncio.Queue(maxsize=max_queue_size)
        self._stopping = False
        self._terminated = asyncio.Event()
        self._health = FeedHealth()
        self._states: dict[str, _SymbolTradeState] = {s: _SymbolTradeState() for s in self.symbols}
        self._ws: _WsConn | None = None
        self._runner: asyncio.Task[None] | None = None
        self._connecting = False
        self._started = False
        self._failed = False
        self._session_started_at: float | None = None
        self._session_got_data = False
        self._next_recovery_at: float | None = None
        self._attempt = 0  # consecutive failures consumed from the retry budget
        self._runner_exception_type: str | None = None

    async def _default_connect(self, uri: str) -> _WsConn:
        return await websockets.connect(uri, open_timeout=self.open_timeout, ping_interval=20, ping_timeout=10, max_queue=256)

    # ---- properties / public surface -------------------------------------------------

    @property
    def health(self) -> FeedHealth:
        return self._health

    @property
    def is_trade_stale(self) -> bool:
        if self._health.trade_last_at is None:
            return not self._health.connected
        return (self._clock() - self._health.trade_last_at) >= self.stale_trade_seconds

    @property
    def is_book_stale(self) -> bool:
        if self._health.book_last_at is None:
            return not self._health.connected
        return (self._clock() - self._health.book_last_at) >= self.stale_book_seconds

    @property
    def state(self) -> str:
        """Operational state: connecting | healthy | reconnecting | degraded |
        disconnected | failed.

        * ``failed``       — retry budget exhausted or the run loop crashed; the
          feed will not recover without an explicit :meth:`start`.
        * ``disconnected`` — not started, or stopped on request.
        * ``connecting``   — first connection attempt in progress / awaiting first frame.
        * ``reconnecting`` — a previously used connection was lost; retrying.
        * ``degraded``     — socket is up but no frame has arrived within
          ``stale_message_seconds`` (silent/stale feed).
        * ``healthy``      — socket up and frames are flowing.
        """
        if self._failed:
            return "failed"
        if not self._started or self._stopping:
            return "disconnected"
        if self._health.connected:
            last = self._health.last_message_at
            if last is None:
                return "connecting" if self._health.sessions_recovered == 0 and self._health.reconnects == 0 else "reconnecting"
            if (self._clock() - last) >= self.stale_message_seconds:
                return "degraded"
            return "healthy"
        if self._health.reconnects > 0 or self._health.consecutive_failures > 0:
            return "reconnecting"
        return "connecting"

    def status_snapshot(self) -> dict[str, Any]:
        """Secret-free, non-blocking diagnostics for health endpoints."""
        h = self._health
        now = self._clock()

        def age(v: float | None) -> float | None:
            return None if v is None else round(max(0.0, now - v), 3)

        return {
            "state": self.state,
            "connected": h.connected,
            "symbols": list(self.symbols),
            "last_message_age_seconds": age(h.last_message_at),
            "last_trade_age_seconds": age(h.trade_last_at),
            "last_book_age_seconds": age(h.book_last_at),
            "reconnects_total": h.reconnects,
            "consecutive_failures": h.consecutive_failures,
            "max_reconnect_attempts": self.max_reconnect_attempts,
            "sessions_started": h.sessions_started,
            "sessions_recovered": h.sessions_recovered,
            "budget_exhausted": h.budget_exhausted,
            "recovery_cycles": h.recovery_cycles,
            "max_recovery_cycles": self.max_recovery_cycles,
            "recovery_exhausted": h.recovery_exhausted,
            "next_recovery_in_seconds": (
                None if self._next_recovery_at is None else round(max(0.0, self._next_recovery_at - now), 3)
            ),
            "last_error_type": h.last_error_type,
            "trade_count": h.trade_count,
            "book_count": h.book_count,
            "malformed_dropped": h.malformed_dropped,
            "runner_alive": self._runner is not None and not self._runner.done(),
        }

    # ---- lifecycle -------------------------------------------------------------------

    def start(self) -> asyncio.Task[None]:
        if self._runner is None or self._runner.done():
            self._stopping = False
            self._failed = False
            self._started = True
            self._next_recovery_at = None
            self._health.recovery_cycles = 0
            self._health.recovery_exhausted = False
            self._health.budget_exhausted = False
            self._health.consecutive_failures = 0
            self._terminated.clear()
            self._runner = asyncio.create_task(self.run())
        return self._runner

    async def aclose(self) -> None:
        self._stopping = True
        self._failed = False  # an intentional stop is "disconnected", not "failed"
        self._next_recovery_at = None
        self._terminated.set()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                logger.debug("ignore close exception", exc_info=True)
            self._ws = None
        if self._runner is not None and not self._runner.done():
            self._runner.cancel()
            try:
                await self._runner
            except asyncio.CancelledError:
                pass
        self._runner = None

    # ---- event queue -----------------------------------------------------------------

    async def next_event(self, timeout: float | None = None) -> FeedEvent:
        if not self._events.empty():
            return self._events.get_nowait()
        if self._terminated.is_set() and self._events.empty():
            raise ConnectionError("feed terminated")
        get_task = asyncio.create_task(self._events.get())
        term_task = asyncio.create_task(self._terminated.wait())
        try:
            done, pending = await asyncio.wait(
                {get_task, term_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            if not done:
                raise asyncio.TimeoutError()
            if get_task in done:
                return get_task.result()
            if not self._events.empty():
                return self._events.get_nowait()
            raise ConnectionError("feed terminated")
        finally:
            for t in (get_task, term_task):
                if not t.done():
                    t.cancel()

    def _enqueue(self, event: FeedEvent) -> None:
        try:
            self._events.put_nowait(event)
        except asyncio.QueueFull:
            # Backpressure: drop the oldest to keep latest.
            try:
                self._events.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._events.put_nowait(event)
            except asyncio.QueueFull:
                self._health.malformed_dropped += 1

    # ---- dedup / ordering ------------------------------------------------------------

    def _accept_trade(self, ev: TradeEvent) -> bool:
        st = self._states.setdefault(ev.symbol, _SymbolTradeState())
        if ev.trade_id in st.seen_ids:
            self._health.trade_duplicates += 1
            return False
        ts_us = int(ev.exchange_timestamp.timestamp() * 1_000_000)
        if ts_us < st.last_ts_us:
            # Allow slightly-out-of-order snapshot ticks but count them.
            self._health.trade_out_of_order += 1
        st.last_ts_us = max(st.last_ts_us, ts_us)
        st.seen_ids.add(ev.trade_id)
        st.id_fifo.append(ev.trade_id)
        if len(st.id_fifo) > self.trade_id_memory:
            drop = st.id_fifo.pop(0)
            st.seen_ids.discard(drop)
        return True

    # ---- run loop --------------------------------------------------------------------

    def _subscribe_payload(self) -> dict[str, Any]:
        return {
            "type": "subscribe",
            "payload": {
                "channels": [
                    {"name": ch, "symbols": list(self.symbols)} for ch in self.channels
                ]
            },
        }

    async def _run_session(self, ws: _WsConn, *, is_reconnect: bool, attempt: int) -> None:
        await ws.send(json.dumps(self._subscribe_payload()))
        logger.info("delta_feed: subscribed channels=%s symbols=%s", list(self.channels), list(self.symbols))
        self._health.connected = True
        self._health.sessions_started += 1
        self._session_started_at = self._clock()
        self._session_got_data = False
        if is_reconnect:
            self._enqueue(FeedReconnectedEvent(attempt=attempt))

        while not self._stopping:
            raw = await ws.recv()
            now_mono = self._clock()
            now_dt = datetime.now(timezone.utc)
            try:
                parsed = parse_frame(raw, received_at=now_dt)
            except FeedParseError as exc:
                self._health.malformed_dropped += 1
                logger.debug("delta_feed: dropped malformed frame: %s", exc)
                continue

            if parsed is None:
                continue
            self._health.last_message_at = now_mono
            if not isinstance(parsed, FeedAckEvent):
                self._session_got_data = True
                self._refund_budget_if_stable()
            if isinstance(parsed, FeedAckEvent):
                self._enqueue(parsed)
                continue
            if isinstance(parsed, BookEvent):
                self._health.book_last_at = now_mono
                self._health.book_count += 1
                self._enqueue(parsed)
                continue
            # list[TradeEvent]
            for tev in parsed:
                if tev.side == "unknown":
                    self._health.unknown_side += 1
                if self._accept_trade(tev):
                    self._health.trade_last_at = now_mono
                    self._health.trade_count += 1
                    self._enqueue(tev)

    def _backoff(self, attempt: int) -> float:
        base = min(self.max_backoff_seconds, self.reconnect_backoff_seconds * (2 ** max(0, attempt - 1)))
        jitter = random.uniform(0.0, base * self.jitter_factor) if base > 0 else 0.0
        return base + jitter

    def _refund_budget_if_stable(self) -> None:
        """Restore the retry budget as soon as the live session proves stable."""
        if self._health.recovery_cycles and self._session_was_stable():
            self._health.recovery_cycles = 0  # genuine recovery: next failure starts afresh
        if self._attempt > 0 and self._session_was_stable():
            logger.info("delta_feed: session stable; retry budget restored (was %d)", self._attempt)
            self._attempt = 0
            self._health.consecutive_failures = 0
            self._health.sessions_recovered += 1

    def _session_was_stable(self) -> bool:
        """True when the session that just ended counts as a successful recovery."""
        if not self._session_got_data or self._session_started_at is None:
            return False
        return (self._clock() - self._session_started_at) >= self.stable_session_seconds

    async def run(self) -> None:
        """Connect/stream/reconnect loop.

        Retry budget semantics (Task 27A): ``attempt`` counts *consecutive*
        failures.  It is refunded when the session that just ended was stable
        (delivered data and lasted ``stable_session_seconds``), so ordinary
        drops over weeks of uptime never exhaust it, while a connection that
        flaps without being useful, or never connects at all, still hits
        ``max_reconnect_attempts`` and ends in the visible ``failed`` state.
        """
        self._attempt = 0
        try:
            while not self._stopping:
                is_reconnect = self._attempt > 0 or self._health.sessions_started > 0
                self._session_got_data = False
                self._session_started_at = None
                failure: BaseException | None = None
                try:
                    self._connecting = True
                    ws = await self._connect_fn(self.url)
                    self._connecting = False
                    self._ws = ws
                    try:
                        await self._run_session(ws, is_reconnect=is_reconnect, attempt=self._attempt)
                    finally:
                        self._health.connected = False
                        try:
                            await ws.close()
                        except Exception:
                            pass
                        self._ws = None
                except asyncio.CancelledError:
                    raise
                except (ConnectionClosed, WebSocketException, OSError, asyncio.TimeoutError) as exc:
                    failure = exc
                except Exception as exc:  # defensive — never let the task die silently
                    logger.exception("delta_feed: unexpected error: %s", type(exc).__name__)
                    failure = exc
                finally:
                    self._connecting = False

                if failure is None:
                    # Session returned cleanly (only happens on shutdown).
                    self._attempt = 0
                    self._health.consecutive_failures = 0
                    continue
                if self._stopping:
                    break
                # A session that was stable but ended without a frame arriving
                # after the stability threshold (e.g. quiet market) still counts.
                if self._session_was_stable():
                    if self._attempt > 0:
                        self._health.sessions_recovered += 1
                    self._attempt = 0
                self._attempt += 1
                attempt = self._attempt
                self._health.reconnects += 1
                self._health.consecutive_failures = attempt
                self._health.last_error_type = type(failure).__name__
                if attempt > self.max_reconnect_attempts:
                    self._failed = True
                    self._health.budget_exhausted = True
                    logger.error(
                        "delta_feed: FAILED — reconnect budget exhausted after %d consecutive failures (last=%s)",
                        attempt - 1,
                        type(failure).__name__,
                    )
                    if self._health.recovery_cycles >= self.max_recovery_cycles:
                        self._health.recovery_exhausted = True
                        logger.error(
                            "delta_feed: automatic recovery exhausted (%d cycles); manual start() required",
                            self._health.recovery_cycles,
                        )
                        break
                    cooldown = min(
                        self.max_recovery_cooldown_seconds,
                        self.recovery_cooldown_seconds * (2 ** self._health.recovery_cycles),
                    )
                    self._health.recovery_cycles += 1
                    self._next_recovery_at = self._clock() + cooldown
                    logger.warning(
                        "delta_feed: failed; automatic recovery %d/%d in %.0fs",
                        self._health.recovery_cycles, self.max_recovery_cycles, cooldown,
                    )
                    await asyncio.sleep(cooldown)  # cancellable; stays visibly `failed` meanwhile
                    if self._stopping:
                        break
                    self._next_recovery_at = None
                    self._failed = False
                    self._health.budget_exhausted = False
                    self._health.consecutive_failures = 0
                    self._attempt = 0
                    continue
                delay = self._backoff(attempt)
                logger.warning(
                    "delta_feed: disconnected (%s); reconnect %d/%d in %.2fs",
                    type(failure).__name__, attempt, self.max_reconnect_attempts, delay,
                )
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - last-resort visibility
            self._failed = True
            self._runner_exception_type = type(exc).__name__
            self._health.last_error_type = type(exc).__name__
            logger.exception("delta_feed: run loop crashed")
        finally:
            self._terminated.set()
            self._health.connected = False
