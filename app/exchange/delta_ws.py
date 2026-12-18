"""Async public WebSocket market-data client for Delta Exchange India."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import json
import logging
import random
import time
from typing import Any, Protocol

from pydantic import ValidationError
import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

from app.exchange.schemas import (
    RawWsCandle,
    WsPongMessage,
    WsSubscriptionsAck,
)
from app.market_data.normalizer import (
    MalformedCandleError,
    NormalizedWsCandle,
    RESOLUTION_SECONDS,
    SupportedResolution,
    normalize_ws_candle,
)

logger = logging.getLogger(__name__)

DEFAULT_INDIA_PUBLIC_WS_URL = "wss://public-socket.india.delta.exchange"


class DeltaWsError(Exception):
    """Base exception for Delta public WebSocket failures."""


class DeltaWsClosedError(DeltaWsError):
    """Raised when an operation is attempted on a closed WebSocket client."""


class DeltaWsMalformedMessageError(DeltaWsError):
    """Raised when a received WebSocket frame fails JSON or schema validation."""


class DeltaWsProtocolError(DeltaWsError):
    """Raised when the exchange returns a WebSocket error frame."""


class DeltaWsStaleFeedError(DeltaWsError):
    """Raised internally when pong or market-data feed becomes stale."""


class DeltaWsReconnectExhaustedError(DeltaWsError):
    """Raised when bounded reconnection attempts are exhausted."""


class DeltaWsBufferOverflowError(DeltaWsError):
    """Raised when the bounded consumer event queue is full."""


class WsConnectionProtocol(Protocol):
    """Minimal async WebSocket connection interface for runtime and tests."""

    async def send(self, message: str | bytes) -> Any: ...

    async def recv(self) -> str | bytes: ...

    async def close(self, code: int = 1000, reason: str = "") -> Any: ...


@dataclass(frozen=True, slots=True)
class WsCandleEvent:
    """Normalized provisional candle update emitted by the WebSocket client."""

    candle: NormalizedWsCandle


@dataclass(frozen=True, slots=True)
class WsAckEvent:
    """Subscription acknowledgement event."""

    ack: WsSubscriptionsAck


@dataclass(frozen=True, slots=True)
class WsReconnectedEvent:
    """Emitted after an automatic reconnection and subscription restoration."""

    attempt: int


@dataclass(frozen=True, slots=True)
class SubscriptionFeedStatus:
    """Per-(symbol, resolution) market-data liveness snapshot."""

    symbol: str
    resolution: SupportedResolution
    subscribed_at: float
    last_candle_at: float | None
    grace_until: float
    is_quiet: bool
    is_stale: bool


@dataclass
class _FeedTracker:
    subscribed_at: float
    grace_until: float
    last_candle_at: float | None = None
    # P2-02: escalation state for a single stale feed while others still flow.
    stale_strikes: int = 0
    resubscribed_at: float | None = None
    reconnected_for: bool = False


WsClientEvent = WsCandleEvent | WsAckEvent | WsReconnectedEvent


def parse_ws_message(
    raw: str | bytes,
) -> RawWsCandle | WsSubscriptionsAck | WsPongMessage:
    """Parse and strictly validate a raw Delta public WebSocket frame.

    Fails closed by raising DeltaWsMalformedMessageError or DeltaWsProtocolError
    on binary frames, invalid JSON, unknown message types, or invalid fields.
    """
    if not isinstance(raw, str):
        raise DeltaWsMalformedMessageError(
            f"Expected text JSON WebSocket frame, got {type(raw).__name__}"
        )

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise DeltaWsMalformedMessageError("Malformed JSON WebSocket frame") from exc

    if not isinstance(payload, dict):
        raise DeltaWsMalformedMessageError("WebSocket JSON payload must be an object")

    msg_type = payload.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        raise DeltaWsMalformedMessageError("WebSocket message missing 'type' field")

    if msg_type == "subscriptions":
        try:
            return WsSubscriptionsAck.model_validate(payload)
        except ValidationError as exc:
            raise DeltaWsMalformedMessageError(
                "Malformed WebSocket subscriptions acknowledgement"
            ) from exc

    if msg_type == "pong":
        try:
            return WsPongMessage.model_validate(payload)
        except ValidationError as exc:
            raise DeltaWsMalformedMessageError("Malformed WebSocket pong frame") from exc

    if msg_type == "error":
        detail = payload.get("message") or payload.get("error") or "unknown error"
        raise DeltaWsProtocolError(f"Delta WebSocket error frame: {detail}")

    if msg_type.startswith("candlestick_"):
        try:
            return RawWsCandle.model_validate(payload)
        except ValidationError as exc:
            raise DeltaWsMalformedMessageError(
                f"Malformed WebSocket candlestick frame ({msg_type})"
            ) from exc

    raise DeltaWsMalformedMessageError(f"Unsupported WebSocket message type: {msg_type!r}")


class DeltaPublicWsClient:
    """Managed async public WebSocket client for Delta Exchange India."""

    def __init__(
        self,
        *,
        url: str = DEFAULT_INDIA_PUBLIC_WS_URL,
        open_timeout: float = 10.0,
        close_timeout: float = 3.0,
        heartbeat_interval: float = 20.0,
        pong_timeout: float = 10.0,
        stale_feed_timeout: float | None = None,
        initial_feed_grace_period: float | None = None,
        quiet_symbols: Sequence[str] | None = None,
        max_reconnect_attempts: int = 5,
        reconnect_backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 30.0,
        jitter_factor: float = 0.25,
        jitter_fn: Callable[[float], float] | None = None,
        max_queue_size: int = 1000,
        connect_fn: Callable[[str], Awaitable[WsConnectionProtocol]] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        if open_timeout <= 0 or close_timeout <= 0:
            raise ValueError("open_timeout and close_timeout must be positive")
        if heartbeat_interval <= 0 or pong_timeout <= 0:
            raise ValueError("heartbeat_interval and pong_timeout must be positive")
        if stale_feed_timeout is not None:
            if stale_feed_timeout <= 0:
                raise ValueError("stale_feed_timeout must be positive when configured")
            if stale_feed_timeout <= heartbeat_interval:
                raise ValueError(
                    "stale_feed_timeout must exceed heartbeat_interval so transport heartbeats can run"
                )
        if initial_feed_grace_period is not None and initial_feed_grace_period < 0:
            raise ValueError("initial_feed_grace_period cannot be negative")
        if max_reconnect_attempts < 0:
            raise ValueError("max_reconnect_attempts cannot be negative")
        if reconnect_backoff_seconds < 0 or max_backoff_seconds < 0:
            raise ValueError("backoff seconds cannot be negative")
        if not 0.0 <= jitter_factor <= 1.0:
            raise ValueError("jitter_factor must be between 0.0 and 1.0")
        if max_queue_size <= 0:
            raise ValueError("max_queue_size must be positive")

        self.url = url
        self.open_timeout = open_timeout
        self.close_timeout = close_timeout
        self.heartbeat_interval = heartbeat_interval
        self.pong_timeout = pong_timeout
        self.stale_feed_timeout = stale_feed_timeout
        self.initial_feed_grace_period = initial_feed_grace_period
        self.quiet_symbols: frozenset[str] = frozenset(
            s.strip() for s in (quiet_symbols or ()) if s.strip()
        )
        self.max_reconnect_attempts = max_reconnect_attempts
        self.reconnect_backoff_seconds = reconnect_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.jitter_factor = jitter_factor
        self._jitter_fn = jitter_fn or (lambda max_j: random.uniform(0.0, max_j))
        self._clock = clock_fn or time.monotonic

        self._connect_fn = connect_fn or self._default_connect

        self._events: asyncio.Queue[WsClientEvent] = asyncio.Queue(maxsize=max_queue_size)
        self._desired_subscriptions: dict[str, set[str]] = {}
        self._acknowledged_subscriptions: dict[str, set[str]] = {}
        self._feed_trackers: dict[tuple[str, SupportedResolution], _FeedTracker] = {}
        self._sub_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()

        self._ws: WsConnectionProtocol | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._closed = False
        self._terminated_event = asyncio.Event()
        self._terminal_error: BaseException | None = None

        self._reconnect_count = 0
        self._consecutive_reconnects = 0
        self._last_transport_rx_at = self._clock()
        self._last_pong_at: float | None = None
        self._last_candle_rx_at: float | None = None

    async def _default_connect(self, uri: str) -> WsConnectionProtocol:
        return await websockets.connect(
            uri,
            open_timeout=self.open_timeout,
            close_timeout=self.close_timeout,
            ping_interval=None,
            max_queue=16,
        )

    @property
    def is_closed(self) -> bool:
        """Return True once client has been permanently closed."""
        return self._closed

    @property
    def desired_subscriptions(self) -> dict[str, list[str]]:
        """Return sorted snapshot of currently desired channel subscriptions."""
        return {ch: sorted(syms) for ch, syms in self._desired_subscriptions.items() if syms}

    @property
    def acknowledged_subscriptions(self) -> dict[str, list[str]]:
        """Return sorted snapshot of subscriptions acknowledged by the server."""
        return {
            ch: sorted(syms) for ch, syms in self._acknowledged_subscriptions.items() if syms
        }

    @property
    def reconnect_count(self) -> int:
        """Total reconnection attempts triggered."""
        return self._reconnect_count

    @property
    def last_pong_at(self) -> float | None:
        """Monotonic clock timestamp of the most recent pong received."""
        return self._last_pong_at

    @property
    def last_candle_at(self) -> float | None:
        """Monotonic clock timestamp of the most recent valid candle frame received."""
        return self._last_candle_rx_at

    @property
    def is_connected(self) -> bool:
        """Return True when an active WebSocket session is open."""
        return self._ws is not None and not self._stopping and not self._closed

    @property
    def is_running(self) -> bool:
        """Return True while the managed runner task is active."""
        return self._runner_task is not None and not self._runner_task.done()

    @property
    def terminal_error(self) -> BaseException | None:
        """Return fatal error that stopped the runner, if any."""
        return self._terminal_error

    def _effective_grace_period(self) -> float:
        if self.initial_feed_grace_period is not None:
            return self.initial_feed_grace_period
        if self.stale_feed_timeout is not None:
            return self.stale_feed_timeout
        return 0.0

    def _is_tracker_stale(
        self, symbol: str, tracker: _FeedTracker, now: float
    ) -> bool:
        if self.stale_feed_timeout is None or symbol in self.quiet_symbols:
            return False
        if tracker.last_candle_at is None and now < tracker.grace_until:
            return False
        ref = (
            tracker.last_candle_at
            if tracker.last_candle_at is not None
            else tracker.subscribed_at
        )
        return (now - ref) >= self.stale_feed_timeout

    def get_feed_statuses(
        self,
    ) -> dict[tuple[str, SupportedResolution], SubscriptionFeedStatus]:
        """Return per-(symbol, resolution) liveness and staleness diagnostics."""
        now = self._clock()
        return {
            key: SubscriptionFeedStatus(
                symbol=key[0],
                resolution=key[1],
                subscribed_at=tracker.subscribed_at,
                last_candle_at=tracker.last_candle_at,
                grace_until=tracker.grace_until,
                is_quiet=key[0] in self.quiet_symbols,
                is_stale=self._is_tracker_stale(key[0], tracker, now),
            )
            for key, tracker in self._feed_trackers.items()
        }

    def get_stale_feeds(self) -> list[tuple[str, SupportedResolution]]:
        """Return all currently stale (symbol, resolution) feeds."""
        now = self._clock()
        return [
            key
            for key, tracker in self._feed_trackers.items()
            if self._is_tracker_stale(key[0], tracker, now)
        ]

    async def __aenter__(self) -> DeltaPublicWsClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _ensure_not_closed(self) -> None:
        if self._closed:
            raise DeltaWsClosedError("DeltaPublicWsClient is closed")

    def _build_channels_payload(self, channels: dict[str, set[str]]) -> list[dict[str, Any]]:
        return [
            {"name": ch, "symbols": sorted(syms)}
            for ch, syms in sorted(channels.items())
            if syms
        ]

    async def _send_json_locked(self, ws: WsConnectionProtocol, payload: dict[str, Any]) -> None:
        async with self._send_lock:
            if self._ws is not ws or self._stopping:
                raise ConnectionClosed(None, None)
            await ws.send(json.dumps(payload))

    async def _send_subscription_op(
        self,
        ws: WsConnectionProtocol,
        op_type: str,
        channels: dict[str, set[str]],
    ) -> None:
        channel_list = self._build_channels_payload(channels)
        if not channel_list:
            return
        payload = {"type": op_type, "payload": {"channels": channel_list}}
        await self._send_json_locked(ws, payload)
        logger.info("Sent WebSocket %s for channels=%s", op_type, channel_list)

    async def subscribe_candles(
        self,
        symbols: Sequence[str],
        resolutions: Sequence[SupportedResolution],
    ) -> None:
        """Register and, if connected, send candlestick channel subscriptions safely."""
        self._ensure_not_closed()
        clean_symbols = [s.strip() for s in symbols if s.strip()]
        if not clean_symbols:
            raise ValueError("At least one non-empty symbol is required")
        if not resolutions:
            raise ValueError("At least one resolution is required")

        async with self._sub_lock:
            now = self._clock()
            grace_s = self._effective_grace_period()
            was_empty = not self._desired_subscriptions
            delta_channels: dict[str, set[str]] = {}
            for res in resolutions:
                if res not in RESOLUTION_SECONDS:
                    raise ValueError(f"Unsupported WebSocket candle resolution: {res!r}")
                channel = f"candlestick_{res}"
                target = self._desired_subscriptions.setdefault(channel, set())
                new_syms = {s for s in clean_symbols if s not in target}
                target.update(clean_symbols)
                for sym in new_syms:
                    self._feed_trackers[(sym, res)] = _FeedTracker(
                        subscribed_at=now,
                        grace_until=now + grace_s,
                    )
                if new_syms:
                    delta_channels[channel] = new_syms

            if was_empty and delta_channels and self._last_candle_rx_at is None:
                self._last_candle_rx_at = now

            ws = self._ws
            if ws is not None and delta_channels and not self._stopping:
                try:
                    await self._send_subscription_op(ws, "subscribe", delta_channels)
                except (ConnectionClosed, WebSocketException, OSError, RuntimeError) as exc:
                    logger.warning(
                        "Deferring live subscribe until reconnect (%s): %s",
                        type(exc).__name__,
                        delta_channels,
                    )

    async def unsubscribe_candles(
        self,
        symbols: Sequence[str],
        resolutions: Sequence[SupportedResolution],
    ) -> None:
        """Remove and, if connected, send candlestick channel unsubscriptions safely."""
        self._ensure_not_closed()
        clean_symbols = [s.strip() for s in symbols if s.strip()]
        if not clean_symbols or not resolutions:
            return

        async with self._sub_lock:
            removed: dict[str, set[str]] = {}
            for res in resolutions:
                if res not in RESOLUTION_SECONDS:
                    raise ValueError(f"Unsupported WebSocket candle resolution: {res!r}")
                channel = f"candlestick_{res}"
                target = self._desired_subscriptions.get(channel)
                if not target:
                    continue
                present = {s for s in clean_symbols if s in target}
                target.difference_update(present)
                if not target:
                    self._desired_subscriptions.pop(channel, None)
                for sym in present:
                    self._feed_trackers.pop((sym, res), None)
                ack_target = self._acknowledged_subscriptions.get(channel)
                if ack_target is not None:
                    ack_target.difference_update(present)
                    if not ack_target:
                        self._acknowledged_subscriptions.pop(channel, None)
                if present:
                    removed[channel] = present

            ws = self._ws
            if ws is not None and removed and not self._stopping:
                try:
                    await self._send_subscription_op(ws, "unsubscribe", removed)
                except (ConnectionClosed, WebSocketException, OSError, RuntimeError) as exc:
                    logger.warning(
                        "Socket closed during live unsubscribe (%s); state updated locally",
                        type(exc).__name__,
                    )

    def _enqueue_event(self, event: WsClientEvent) -> None:
        try:
            self._events.put_nowait(event)
        except asyncio.QueueFull as exc:
            raise DeltaWsBufferOverflowError(
                f"WebSocket event queue reached capacity ({self._events.maxsize})"
            ) from exc

    async def next_event(self, timeout: float | None = None) -> WsClientEvent:
        """Await the next parsed event, waking immediately on close or runner error."""
        if not self._events.empty():
            return self._events.get_nowait()

        if self._terminated_event.is_set():
            if self._terminal_error is not None:
                raise self._terminal_error
            raise DeltaWsClosedError("DeltaPublicWsClient is closed")

        get_task = asyncio.create_task(self._events.get())
        term_task = asyncio.create_task(self._terminated_event.wait())
        try:
            done, pending = await asyncio.wait(
                {get_task, term_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            if not done:
                raise asyncio.TimeoutError()

            if get_task in done:
                return get_task.result()

            if not self._events.empty():
                return self._events.get_nowait()
            if self._terminal_error is not None:
                raise self._terminal_error
            raise DeltaWsClosedError("DeltaPublicWsClient is closed")
        except BaseException:
            for t in (get_task, term_task):
                if not t.done():
                    t.cancel()
                    try:
                        await t
                    except asyncio.CancelledError:
                        pass
            raise

    def _compute_reconnect_delay(self, attempt: int) -> float:
        base = min(
            self.max_backoff_seconds,
            self.reconnect_backoff_seconds * (2 ** max(0, attempt - 1)),
        )
        if base <= 0:
            return 0.0
        max_jitter = base * self.jitter_factor
        jitter = max(0.0, self._jitter_fn(max_jitter)) if max_jitter > 0 else 0.0
        return base + jitter

    def _handle_parsed_message(
        self,
        parsed: RawWsCandle | WsSubscriptionsAck | WsPongMessage,
    ) -> None:
        if isinstance(parsed, WsPongMessage):
            self._last_pong_at = self._clock()
            return

        if isinstance(parsed, WsSubscriptionsAck):
            for ch in parsed.channels:
                desired = self._desired_subscriptions.get(ch.name, set())
                acked = self._acknowledged_subscriptions.setdefault(ch.name, set())
                acked.update(set(ch.symbols) & desired)
                acked.intersection_update(desired)
                if not acked:
                    self._acknowledged_subscriptions.pop(ch.name, None)
            logger.info(
                "WebSocket subscriptions acknowledged: %s",
                [(c.name, c.symbols) for c in parsed.channels],
            )
            self._enqueue_event(WsAckEvent(ack=parsed))
            return

        try:
            normalized = normalize_ws_candle(parsed)
        except MalformedCandleError as exc:
            raise DeltaWsMalformedMessageError(str(exc)) from exc
        now = self._clock()
        self._last_candle_rx_at = now
        self._consecutive_reconnects = 0
        tracker = self._feed_trackers.get((normalized.symbol, normalized.resolution))
        if tracker is not None:
            tracker.last_candle_at = now
            tracker.stale_strikes = 0
            tracker.resubscribed_at = None
            tracker.reconnected_for = False
        self._enqueue_event(WsCandleEvent(candle=normalized))

    async def _close_active_socket(self, code: int = 1000, reason: str = "shutdown") -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close(code=code, reason=reason)
            except Exception:
                logger.debug("Ignoring exception while closing WebSocket", exc_info=True)

    async def _run_session(
        self, ws: WsConnectionProtocol, *, is_reconnect: bool, attempt: int
    ) -> None:
        async with self._sub_lock:
            self._ws = ws
            self._acknowledged_subscriptions.clear()
            now_start = self._clock()
            grace_s = self._effective_grace_period()
            for tracker in self._feed_trackers.values():
                tracker.subscribed_at = now_start
                tracker.grace_until = now_start + grace_s
                # Clear prior candle timestamp across reconnects so outages longer than
                # stale_feed_timeout honor the new session's grace window instead of looping.
                tracker.last_candle_at = None
                tracker.stale_strikes = 0
                tracker.resubscribed_at = None
                # reconnected_for survives: a feed that stays silent after the one
                # escalation reconnect is a quiet market, not a broken connection.
            snapshot = {ch: set(syms) for ch, syms in self._desired_subscriptions.items() if syms}
            if snapshot:
                await self._send_subscription_op(ws, "subscribe", snapshot)

        if is_reconnect:
            self._enqueue_event(WsReconnectedEvent(attempt=attempt))

        self._last_transport_rx_at = now_start
        last_ping_sent_at: float | None = None

        while not self._stopping:
            now = self._clock()
            if last_ping_sent_at is not None and (now - last_ping_sent_at) >= self.pong_timeout:
                raise DeltaWsStaleFeedError(
                    f"WebSocket pong not received within {self.pong_timeout}s"
                )

            stale_deadlines: list[float] = []
            if self.stale_feed_timeout is not None:
                stale_now: list[tuple[tuple[str, SupportedResolution], _FeedTracker, float]] = []
                watched = 0
                for (sym, res), tracker in list(self._feed_trackers.items()):
                    if sym in self.quiet_symbols:
                        continue
                    watched += 1
                    if tracker.last_candle_at is None and now < tracker.grace_until:
                        stale_deadlines.append(max(0.005, tracker.grace_until - now))
                        continue
                    ref = (
                        tracker.last_candle_at
                        if tracker.last_candle_at is not None
                        else tracker.subscribed_at
                    )
                    if tracker.resubscribed_at is not None:
                        ref = max(ref, tracker.resubscribed_at)
                    idle = now - ref
                    if idle >= self.stale_feed_timeout:
                        stale_now.append(((sym, res), tracker, idle))
                    else:
                        stale_deadlines.append(max(0.005, self.stale_feed_timeout - idle))
                if stale_now:
                    all_stale = len(stale_now) >= watched
                    for (sym, res), tracker, idle in stale_now:
                        logger.warning(
                            "WebSocket feed stale for %s %s (idle=%.3fs >= %.3fs, strike %d)",
                            sym, res, idle, self.stale_feed_timeout, tracker.stale_strikes + 1,
                        )
                    # Every watched feed silent: the transport itself is suspect -> reconnect.
                    # One feed silent while others flow (P2-02): resubscribe just that channel
                    # first; reconnect once if that does not help; after that a still-silent
                    # feed is treated as a quiet market (kept flagged stale, resubscribed each
                    # window) instead of tearing down every healthy stream again and again.
                    escalate = None
                    if all_stale:
                        escalate = stale_now[0]
                    else:
                        for item in stale_now:
                            if item[1].stale_strikes >= 1 and not item[1].reconnected_for:
                                escalate = item
                                break
                    if escalate is not None:
                        (sym, res), tracker, _ = escalate
                        tracker.reconnected_for = True
                        raise DeltaWsStaleFeedError(
                            f"No valid candlestick frame received for {sym} {res} for {self.stale_feed_timeout}s"
                        )
                    for (sym, res), tracker, _ in stale_now:
                        tracker.stale_strikes += 1
                        tracker.resubscribed_at = now
                        channel = {f"candlestick_{res}": {sym}}
                        try:
                            await self._send_subscription_op(ws, "unsubscribe", channel)
                            await self._send_subscription_op(ws, "subscribe", channel)
                        except ConnectionClosed:
                            raise
                        stale_deadlines.append(self.stale_feed_timeout)

            if (
                last_ping_sent_at is None
                and (now - self._last_transport_rx_at) >= self.heartbeat_interval
            ):
                await self._send_json_locked(ws, {"type": "ping"})
                last_ping_sent_at = self._clock()
                now = last_ping_sent_at
                logger.debug("Sent WebSocket JSON ping heartbeat")

            deadlines: list[float] = [0.25, *stale_deadlines]
            if last_ping_sent_at is not None:
                deadlines.append(max(0.005, self.pong_timeout - (now - last_ping_sent_at)))
            else:
                deadlines.append(
                    max(0.005, self.heartbeat_interval - (now - self._last_transport_rx_at))
                )

            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=min(deadlines))
            except asyncio.TimeoutError:
                continue

            self._last_transport_rx_at = self._clock()
            parsed = parse_ws_message(raw)
            if isinstance(parsed, WsPongMessage):
                last_ping_sent_at = None
            self._handle_parsed_message(parsed)

    async def run(self) -> None:
        """Connect and maintain the WebSocket stream until stopped or fatal error."""
        self._ensure_not_closed()
        self._consecutive_reconnects = 0
        has_connected_once = False

        try:
            while not self._stopping:
                is_reconnect = has_connected_once
                try:
                    ws = await self._connect_fn(self.url)
                    has_connected_once = True
                    logger.info(
                        "Connected to Delta public WebSocket %s (reconnect=%s)",
                        self.url,
                        is_reconnect,
                    )
                    await self._run_session(
                        ws,
                        is_reconnect=is_reconnect,
                        attempt=self._consecutive_reconnects,
                    )
                except (
                    DeltaWsMalformedMessageError,
                    DeltaWsProtocolError,
                    DeltaWsBufferOverflowError,
                ) as exc:
                    await self._close_active_socket(code=1008, reason="protocol or validation error")
                    self._terminal_error = exc
                    raise
                except (
                    DeltaWsStaleFeedError,
                    ConnectionClosed,
                    WebSocketException,
                    OSError,
                    asyncio.TimeoutError,
                ) as exc:
                    await self._close_active_socket(code=1001, reason="reconnecting")
                    if self._stopping:
                        break
                    self._consecutive_reconnects += 1
                    self._reconnect_count += 1
                    if self._consecutive_reconnects > self.max_reconnect_attempts:
                        err = DeltaWsReconnectExhaustedError(
                            f"Exhausted {self.max_reconnect_attempts} WebSocket reconnect attempts: {exc}"
                        )
                        self._terminal_error = err
                        raise err from exc
                    delay = self._compute_reconnect_delay(self._consecutive_reconnects)
                    logger.warning(
                        "WebSocket disconnected (%s); reconnecting attempt %d/%d in %.3fs",
                        type(exc).__name__,
                        self._consecutive_reconnects,
                        self.max_reconnect_attempts,
                        delay,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
        finally:
            if self._stopping:
                await self._close_active_socket(code=1000, reason="client shutdown")
            self._terminated_event.set()

    def start(self) -> asyncio.Task[None]:
        """Start the WebSocket run loop as a managed background asyncio task."""
        self._ensure_not_closed()
        if self._runner_task is None or self._runner_task.done():
            self._stopping = False
            self._terminal_error = None
            self._terminated_event.clear()
            self._runner_task = asyncio.create_task(self.run())
            self._runner_task.add_done_callback(self._observe_runner_exit)
        return self._runner_task

    @staticmethod
    def _observe_runner_exit(task: asyncio.Task[None]) -> None:
        """Retrieve the runner's exception so it is logged once, never 'never retrieved'.

        The terminal error is already recorded in ``_terminal_error`` and surfaced to
        consumers / the supervising market-data worker, which restarts the client.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("WebSocket runner stopped: %s: %s", type(exc).__name__, exc)

    async def aclose(self) -> None:
        """Stop the WebSocket client cleanly, wake consumers, and release resources."""
        self._stopping = True
        self._closed = True
        self._terminated_event.set()
        await self._close_active_socket(code=1000, reason="client shutdown")
        task = self._runner_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._runner_task = None
