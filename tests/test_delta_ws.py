import asyncio
from datetime import datetime, timezone
import json
import logging

import httpx
import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from app.exchange.delta_rest import DeltaRestClient
from app.exchange.delta_ws import (
    DeltaPublicWsClient,
    DeltaWsBufferOverflowError,
    DeltaWsClosedError,
    DeltaWsMalformedMessageError,
    DeltaWsProtocolError,
    DeltaWsReconnectExhaustedError,
    WsAckEvent,
    WsCandleEvent,
    WsReconnectedEvent,
    parse_ws_message,
)
from app.market_data.candle_stream import CandleStreamManager
from app.market_data.normalizer import microseconds_to_utc, normalize_ws_candle


class FakeWebSocket:
    """Deterministic in-memory WebSocket connection for unit tests."""

    def __init__(
        self,
        incoming: list[object] | None = None,
        *,
        auto_pong: bool = False,
        fail_on_send_exc: BaseException | None = None,
    ) -> None:
        self._incoming: asyncio.Queue[object] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(item)
        self.sent: list[str] = []
        self.closed = False
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self.auto_pong = auto_pong
        self.fail_on_send_exc = fail_on_send_exc

    def push(self, item: object) -> None:
        self._incoming.put_nowait(item)

    async def send(self, message: str | bytes) -> None:
        if self.closed:
            raise RuntimeError("FakeWebSocket is closed")
        if self.fail_on_send_exc is not None:
            raise self.fail_on_send_exc
        text = message if isinstance(message, str) else message.decode()
        self.sent.append(text)
        if self.auto_pong and json.loads(text).get("type") == "ping":
            self._incoming.put_nowait(json.dumps({"type": "pong"}))

    async def recv(self) -> str | bytes:
        item = await self._incoming.get()
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[return-value]

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason


def _ws_candle_json(
    *,
    sy: str = "XRPUSD",
    res: str = "5m",
    cst: int = 1797343800_000_000,
    ts: int = 1797343948_770_591,
    o: float = 0.7535,
    h: float = 0.7542,
    l: float = 0.7524,
    c: float = 0.7524,
    v: float = 8422.0,
) -> str:
    return json.dumps(
        {
            "type": f"candlestick_{res}",
            "sy": sy,
            "res": res,
            "cst": cst,
            "ts": ts,
            "o": o,
            "h": h,
            "l": l,
            "c": c,
            "v": v,
        }
    )


def test_parse_ws_message_symbol_whitespace_skew_and_microseconds() -> None:
    ack = parse_ws_message(
        json.dumps(
            {
                "type": "subscriptions",
                "channels": [{"name": "candlestick_5m", "symbols": ["XRPUSD"]}],
            }
        )
    )
    assert ack.type == "subscriptions"
    assert ack.channels[0].symbols == ["XRPUSD"]

    pong = parse_ws_message(json.dumps({"type": "pong"}))
    assert pong.type == "pong"

    # Symbol whitespace is stripped; small negative skew within 5s is tolerated
    raw_candle = parse_ws_message(
        _ws_candle_json(sy="  XRPUSD  ", cst=1797343800_000_000, ts=1797343798_000_000)
    )
    normalized = normalize_ws_candle(raw_candle)
    assert normalized.symbol == "XRPUSD"
    assert normalized.resolution == "5m"
    assert normalized.timestamp == datetime.fromtimestamp(1797343800, tz=timezone.utc)
    assert normalized.close_time == datetime.fromtimestamp(1797344100, tz=timezone.utc)
    assert normalized.update_timestamp == microseconds_to_utc(1797343798_000_000)
    assert normalized.is_complete is False

    # Sub-second microsecond precision preserved accurately
    precise = normalize_ws_candle(parse_ws_message(_ws_candle_json()))
    assert precise.update_timestamp.microsecond == 770591


@pytest.mark.parametrize(
    "bad_frame",
    [
        b'{"type": "pong"}',
        "not-json",
        json.dumps([1, 2, 3]),
        json.dumps({"sy": "XRPUSD"}),
        json.dumps({"type": "unknown_channel", "foo": 1}),
        _ws_candle_json(sy="   "),  # blank symbol after strip
        _ws_candle_json(cst=1797343800, ts=1797343948),  # Unix seconds
        _ws_candle_json(cst=1797343800_000, ts=1797343948_770),  # milliseconds
        _ws_candle_json(cst=1797343800_000_000, ts=1797343790_000_000),  # ts < cst - 5s
        _ws_candle_json(cst=1797343860_000_000),  # unaligned cst
        json.dumps(
            {
                "type": "candlestick_15m",
                "sy": "XRPUSD",
                "res": "5m",
                "cst": 1797343800_000_000,
                "ts": 1797343948_770_591,
                "o": 1.0,
                "h": 1.2,
                "l": 0.9,
                "c": 1.1,
                "v": 10.0,
            }
        ),
        _ws_candle_json(o=1.0, h=0.95, l=0.9, c=1.0),
        _ws_candle_json(v=-5.0),
        json.dumps({"type": "candlestick_5m", "res": "5m", "cst": 1797343800_000_000}),
    ],
)
def test_parse_ws_message_fails_closed_on_malformed_payloads(bad_frame: object) -> None:
    with pytest.raises(DeltaWsMalformedMessageError):
        parse_ws_message(bad_frame)  # type: ignore[arg-type]


def test_heartbeat_and_staleness_configuration_validation() -> None:
    with pytest.raises(ValueError, match="stale_feed_timeout must exceed heartbeat_interval"):
        DeltaPublicWsClient(heartbeat_interval=20.0, stale_feed_timeout=10.0)


@pytest.mark.asyncio
async def test_quiet_market_stays_connected_when_pongs_healthy() -> None:
    ws = FakeWebSocket(
        [
            json.dumps(
                {
                    "type": "subscriptions",
                    "channels": [{"name": "candlestick_5m", "symbols": ["QUIET-OPT"]}],
                }
            )
        ],
        auto_pong=True,
    )
    connects = 0

    async def connect_fn(_: str) -> FakeWebSocket:
        nonlocal connects
        connects += 1
        return ws

    # stale_feed_timeout=None allows quiet markets with healthy pongs to remain connected
    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=0.03,
        pong_timeout=0.05,
        stale_feed_timeout=None,
    )
    await client.subscribe_candles(["QUIET-OPT"], ["5m"])
    client.start()

    ack = await client.next_event(timeout=1.0)
    assert isinstance(ack, WsAckEvent)
    initial_candle_at = client.last_candle_at

    # Wait across multiple heartbeat cycles with zero candle messages
    await asyncio.sleep(0.14)
    ping_count = sum(1 for msg in ws.sent if json.loads(msg) == {"type": "ping"})
    assert ping_count >= 2
    assert connects == 1
    assert client.reconnect_count == 0
    assert client.last_pong_at is not None
    assert client.last_candle_at == initial_candle_at

    await client.aclose()


@pytest.mark.asyncio
async def test_stalled_candle_feed_triggers_reconnect_despite_healthy_pongs() -> None:
    ws1 = FakeWebSocket(
        [
            json.dumps(
                {
                    "type": "subscriptions",
                    "channels": [{"name": "candlestick_5m", "symbols": ["XRPUSD"]}],
                }
            )
        ],
        auto_pong=True,
    )
    ws2 = FakeWebSocket(
        [
            json.dumps(
                {
                    "type": "subscriptions",
                    "channels": [{"name": "candlestick_5m", "symbols": ["XRPUSD"]}],
                }
            ),
            _ws_candle_json(),
        ],
        auto_pong=True,
    )
    sockets = [ws1, ws2]

    async def connect_fn(_: str) -> FakeWebSocket:
        return sockets.pop(0)

    # Healthy pongs arrive every 0.025s, yet zero candles arrive -> stale_feed_timeout=0.09 fires!
    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=0.025,
        pong_timeout=0.04,
        stale_feed_timeout=0.09,
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.0,
    )
    await client.subscribe_candles(["XRPUSD"], ["5m"])
    client.start()

    ev1 = await client.next_event(timeout=1.0)
    ev2 = await client.next_event(timeout=1.0)
    ev3 = await client.next_event(timeout=1.0)
    ev4 = await client.next_event(timeout=1.0)

    assert isinstance(ev1, WsAckEvent)
    assert isinstance(ev2, WsReconnectedEvent)
    assert isinstance(ev3, WsAckEvent)
    assert isinstance(ev4, WsCandleEvent)
    assert client.reconnect_count == 1
    assert any(json.loads(m) == {"type": "ping"} for m in ws1.sent)

    await client.aclose()


@pytest.mark.asyncio
async def test_pong_timeout_triggers_reconnect_independently() -> None:
    ws1 = FakeWebSocket(
        [
            json.dumps(
                {
                    "type": "subscriptions",
                    "channels": [{"name": "candlestick_5m", "symbols": ["XRPUSD"]}],
                }
            )
        ],
        auto_pong=False,
    )
    ws2 = FakeWebSocket([_ws_candle_json()], auto_pong=True)
    sockets = [ws1, ws2]

    async def connect_fn(_: str) -> FakeWebSocket:
        return sockets.pop(0)

    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=0.03,
        pong_timeout=0.04,
        stale_feed_timeout=None,
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.0,
    )
    await client.subscribe_candles(["XRPUSD"], ["5m"])
    client.start()

    assert isinstance(await client.next_event(timeout=1.0), WsAckEvent)
    assert isinstance(await client.next_event(timeout=1.0), WsReconnectedEvent)
    assert isinstance(await client.next_event(timeout=1.0), WsCandleEvent)
    assert client.reconnect_count == 1
    assert ws1.closed is True

    await client.aclose()


@pytest.mark.asyncio
async def test_incremental_subscribe_unsubscribe_concurrent_ops_and_restore() -> None:
    ws1 = FakeWebSocket(
        [
            json.dumps(
                {
                    "type": "subscriptions",
                    "channels": [{"name": "candlestick_5m", "symbols": ["XRPUSD"]}],
                }
            )
        ]
    )
    ws2 = FakeWebSocket(
        [
            json.dumps(
                {
                    "type": "subscriptions",
                    "channels": [{"name": "candlestick_5m", "symbols": ["BTCUSD", "ETHUSD"]}],
                }
            )
        ]
    )
    sockets = [ws1, ws2]

    async def connect_fn(_: str) -> FakeWebSocket:
        return sockets.pop(0)

    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=10.0,
        pong_timeout=5.0,
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.0,
    )
    await client.subscribe_candles(["XRPUSD"], ["5m"])
    client.start()

    assert isinstance(await client.next_event(timeout=1.0), WsAckEvent)
    assert client.acknowledged_subscriptions == {"candlestick_5m": ["XRPUSD"]}

    # Concurrent incremental subscribe operations merge into acknowledged_subscriptions
    await asyncio.gather(
        client.subscribe_candles(["BTCUSD"], ["5m"]),
        client.subscribe_candles(["ETHUSD"], ["5m"]),
    )
    ws1.push(
        json.dumps(
            {
                "type": "subscriptions",
                "channels": [{"name": "candlestick_5m", "symbols": ["BTCUSD"]}],
            }
        )
    )
    ws1.push(
        json.dumps(
            {
                "type": "subscriptions",
                "channels": [{"name": "candlestick_5m", "symbols": ["ETHUSD"]}],
            }
        )
    )
    assert isinstance(await client.next_event(timeout=1.0), WsAckEvent)
    assert isinstance(await client.next_event(timeout=1.0), WsAckEvent)
    assert client.acknowledged_subscriptions == {
        "candlestick_5m": ["BTCUSD", "ETHUSD", "XRPUSD"]
    }

    # Unsubscribe XRPUSD removes it from desired & acknowledged subscriptions
    await client.unsubscribe_candles(["XRPUSD"], ["5m"])
    assert client.desired_subscriptions == {"candlestick_5m": ["BTCUSD", "ETHUSD"]}
    assert client.acknowledged_subscriptions == {"candlestick_5m": ["BTCUSD", "ETHUSD"]}
    assert json.loads(ws1.sent[-1]) == {
        "type": "unsubscribe",
        "payload": {"channels": [{"name": "candlestick_5m", "symbols": ["XRPUSD"]}]},
    }

    # Simulate disconnect during concurrent subscribe race -> desired updated, reconnect restores all
    ws1.fail_on_send_exc = ConnectionClosedError(Close(1006, "dropped"), None)
    await client.subscribe_candles(["SOLUSD"], ["5m"])
    ws1.push(ConnectionClosedError(Close(1006, "dropped"), None))

    reconn = await client.next_event(timeout=1.0)
    assert isinstance(reconn, WsReconnectedEvent)
    ack_ws2 = await client.next_event(timeout=1.0)
    assert isinstance(ack_ws2, WsAckEvent)
    assert json.loads(ws2.sent[0]) == {
        "type": "subscribe",
        "payload": {
            "channels": [{"name": "candlestick_5m", "symbols": ["BTCUSD", "ETHUSD", "SOLUSD"]}]
        },
    }

    await client.aclose()


@pytest.mark.asyncio
async def test_next_event_wakes_on_close_fatal_error_and_backoff_cancel() -> None:
    # 1. Clean shutdown wakes blocked next_event() and cancels backoff sleep cleanly
    ws_drop = FakeWebSocket([ConnectionClosedError(Close(1006, "drop"), None)])

    async def connect_drop(_: str) -> FakeWebSocket:
        return ws_drop

    client_cancel = DeltaPublicWsClient(
        connect_fn=connect_drop,
        max_reconnect_attempts=5,
        reconnect_backoff_seconds=10.0,  # long backoff to test cancellation during sleep
    )
    task = client_cancel.start()
    waiter = asyncio.create_task(client_cancel.next_event(timeout=5.0))
    await asyncio.sleep(0.05)

    await client_cancel.aclose()
    assert task.done()
    with pytest.raises(DeltaWsClosedError):
        await waiter

    # 2. Fatal runner error propagates to waiting next_event() consumer
    ws_bad = FakeWebSocket(["{not-json"])

    async def connect_bad(_: str) -> FakeWebSocket:
        return ws_bad

    client_err = DeltaPublicWsClient(connect_fn=connect_bad, max_reconnect_attempts=3)
    client_err.start()
    with pytest.raises(DeltaWsMalformedMessageError):
        await client_err.next_event(timeout=1.0)
    await client_err.aclose()


@pytest.mark.asyncio
async def test_ws_reconnect_exhaustion_and_bounded_queue() -> None:
    async def failing_connect(_: str) -> FakeWebSocket:
        raise ConnectionClosedError(Close(1006, "abnormal"), None)

    client = DeltaPublicWsClient(
        connect_fn=failing_connect,
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.0,
    )
    with pytest.raises(DeltaWsReconnectExhaustedError):
        await client.run()
    assert client.reconnect_count == 3

    ws_flood = FakeWebSocket(
        [
            _ws_candle_json(ts=1797343948_000_000, c=0.7530),
            _ws_candle_json(ts=1797343949_000_000, c=0.7531),
            _ws_candle_json(ts=1797343950_000_000, c=0.7532),
        ]
    )

    async def flood_connect(_: str) -> FakeWebSocket:
        return ws_flood

    bounded_client = DeltaPublicWsClient(
        connect_fn=flood_connect,
        max_queue_size=2,
        max_reconnect_attempts=0,
    )
    with pytest.raises(DeltaWsBufferOverflowError):
        await bounded_client.run()
    assert ws_flood.closed is True

    # Buffered events #1 and #2 must be delivered before DeltaWsBufferOverflowError surfaces
    ev1 = await bounded_client.next_event(timeout=0.5)
    ev2 = await bounded_client.next_event(timeout=0.5)
    assert isinstance(ev1, WsCandleEvent) and ev1.candle.close == 0.7530
    assert isinstance(ev2, WsCandleEvent) and ev2.candle.close == 0.7531
    with pytest.raises(DeltaWsBufferOverflowError):
        await bounded_client.next_event(timeout=0.5)


@pytest.mark.asyncio
async def test_active_candle_rest_merge_preserves_ws_across_equal_higher_vol_and_clock_skew() -> None:
    phase = "equal_vol"

    def rest_handler(_: httpx.Request) -> httpx.Response:
        if phase == "equal_vol":
            # Equal volume (950.0) but different OHLCV from provisional WS candle
            candle = {
                "time": 1797344400,
                "open": 0.7550,
                "high": 0.7562,
                "low": 0.7545,
                "close": 0.7551,
                "volume": 950.0,
            }
        else:
            # Higher REST volume (2500.0) while candle is still incomplete
            candle = {
                "time": 1797344400,
                "open": 0.7550,
                "high": 0.7590,
                "low": 0.7540,
                "close": 0.7585,
                "volume": 2500.0,
            }
        return httpx.Response(200, json={"success": True, "result": [candle]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(rest_handler)
    ) as http_client:
        rest = DeltaRestClient(client=http_client)
        manager = CandleStreamManager(rest_client=rest)

        # Simulate local clock skew ahead of WS timestamp (WS ts=4410s, as_of=4500s)
        live_ws = normalize_ws_candle(
            json.loads(
                _ws_candle_json(
                    cst=1797344400_000_000,
                    ts=1797344410_000_000,
                    o=0.7550,
                    h=0.7570,
                    l=0.7545,
                    c=0.7568,
                    v=950.0,
                )
            )
        )
        manager.ingest_ws_candle(live_ws)

        # 1. Equal volume + different OHLCV + local clock skew -> preserve WS prices, stay provisional
        await manager.backfill_and_confirm(
            symbol="XRPUSD",
            resolution="5m",
            start=1797344400,
            end=1797344400,
            as_of=1797344500,
        )
        provisional = manager.get_provisional_candles("XRPUSD", "5m")
        assert len(provisional) == 1
        assert provisional[0].close == 0.7568
        assert provisional[0].high == 0.7570
        assert provisional[0].volume == 950.0
        assert provisional[0].is_complete is False
        assert datetime.fromtimestamp(1797344400, tz=timezone.utc) in manager.get_pending_confirmation(
            "XRPUSD", "5m"
        )

        # 2. Higher REST volume while interval still incomplete -> STILL preserve WS prices and provisional status
        phase = "higher_vol"
        await manager.backfill_and_confirm(
            symbol="XRPUSD",
            resolution="5m",
            start=1797344400,
            end=1797344400,
            as_of=1797344550,
        )
        provisional2 = manager.get_provisional_candles("XRPUSD", "5m")
        assert len(provisional2) == 1
        assert provisional2[0].close == 0.7568
        assert provisional2[0].volume == 950.0
        assert provisional2[0].is_complete is False

        # 3. Once the interval closes (as_of >= 1797344700), REST confirms the finalized bar
        confirmed = await manager.backfill_and_confirm(
            symbol="XRPUSD",
            resolution="5m",
            start=1797344400,
            end=1797344400,
            as_of=1797344700,
        )
        assert len(confirmed) == 1
        assert confirmed[0].close == 0.7585
        assert confirmed[0].volume == 2500.0
        assert confirmed[0].is_complete is True
        assert manager.get_pending_confirmation("XRPUSD", "5m") == []


@pytest.mark.asyncio
async def test_long_outage_backfill_after_reconnect_covers_older_unresolved_gaps() -> None:
    requested_ranges: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start_s = int(request.url.params["start"])
        end_s = int(request.url.params["end"])
        requested_ranges.append((start_s, end_s))
        # Return all 5m candles across the requested range
        first = ((start_s + 299) // 300) * 300
        last = (end_s // 300) * 300
        items = [
            {
                "time": ts,
                "open": 0.75,
                "high": 0.76,
                "low": 0.74,
                "close": 0.755,
                "volume": 100.0,
            }
            for ts in range(last, first - 1, -300)
        ]
        return httpx.Response(200, json={"success": True, "result": items})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        rest = DeltaRestClient(client=http_client)
        manager = CandleStreamManager(rest_client=rest, max_candles_per_stream=100)

        # Before outage: candle at T0 = 1797340800
        t0 = 1797340800
        manager.ingest_ws_candle(
            normalize_ws_candle(
                json.loads(_ws_candle_json(cst=t0 * 1_000_000, ts=(t0 + 10) * 1_000_000))
            )
        )
        # Outage lasts 10 intervals (50m > default lookback_intervals=5): reconnect lands at t10
        t10 = t0 + 10 * 300
        res = manager.ingest_ws_candle(
            normalize_ws_candle(
                json.loads(_ws_candle_json(cst=t10 * 1_000_000, ts=(t10 + 10) * 1_000_000))
            )
        )
        assert len(res.gap_timestamps) == 9

        # Chunked backfill (max_candles_per_request=4) covers from t0 through t10
        await manager.backfill_after_reconnect(
            lookback_intervals=2,
            max_backfill_intervals=50,
            max_candles_per_request=4,
            as_of=datetime.fromtimestamp(t10 + 60, tz=timezone.utc),
        )

        assert len(requested_ranges) >= 3
        assert requested_ranges[0][0] <= t0
        confirmed = manager.get_confirmed_candles("XRPUSD", "5m")
        assert [int(c.timestamp.timestamp()) for c in confirmed] == [
            t0 + i * 300 for i in range(10)
        ]
        assert manager.get_missing_timestamps("XRPUSD", "5m") == []
        # Completed t0..t9 are confirmed; active t10 stays provisional & pending close confirmation
        assert manager.get_pending_confirmation("XRPUSD", "5m") == [
            datetime.fromtimestamp(t10, tz=timezone.utc)
        ]


def test_unconfirmed_candle_eviction_is_logged_and_exposed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    manager = CandleStreamManager(max_candles_per_stream=2)

    t0 = 1797343800
    t1 = t0 + 300
    t3 = t0 + 900  # skips t2=t0+600 -> t2 marked missing/pending

    manager.ingest_ws_candle(
        normalize_ws_candle(
            json.loads(_ws_candle_json(cst=t0 * 1_000_000, ts=(t0 + 10) * 1_000_000))
        )
    )
    manager.ingest_ws_candle(
        normalize_ws_candle(
            json.loads(_ws_candle_json(cst=t1 * 1_000_000, ts=(t1 + 10) * 1_000_000))
        )
    )
    # 3rd distinct bucket evicts unconfirmed t0 (which was rolled over & pending confirmation)
    manager.ingest_ws_candle(
        normalize_ws_candle(
            json.loads(_ws_candle_json(cst=t3 * 1_000_000, ts=(t3 + 10) * 1_000_000))
        )
    )

    stats = manager.get_stats("XRPUSD", "5m")
    assert stats["buffered_candles"] == 2
    assert stats["evicted_unconfirmed"] == 1
    assert stats["evicted_confirmed"] == 0

    events = manager.get_eviction_events("XRPUSD", "5m")
    assert len(events) == 1
    assert events[0].timestamp == datetime.fromtimestamp(t0, tz=timezone.utc)
    assert events[0].was_confirmed is False
    assert events[0].was_pending_confirmation is True
    assert "Evicted unconfirmed/unresolved candle state" in caplog.text


@pytest.mark.asyncio
async def test_ws_client_fails_closed_on_protocol_error() -> None:
    ws_err = FakeWebSocket([json.dumps({"type": "error", "message": "bad channel"})])

    async def connect_err(_: str) -> FakeWebSocket:
        return ws_err

    client = DeltaPublicWsClient(connect_fn=connect_err, max_reconnect_attempts=3)
    with pytest.raises(DeltaWsProtocolError, match="bad channel"):
        await client.run()
    assert ws_err.closed is True


@pytest.mark.asyncio
async def test_candle_stream_dedup_out_of_order_and_provisional_confirmation() -> None:
    def rest_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": [
                    {
                        "time": 1797344400,
                        "open": 0.7550,
                        "high": 0.7560,
                        "low": 0.7545,
                        "close": 0.7555,
                        "volume": 500.0,
                    },
                    {
                        "time": 1797343800,
                        "open": 0.7535,
                        "high": 0.7548,
                        "low": 0.7520,
                        "close": 0.7540,
                        "volume": 12000.0,
                    },
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(rest_handler)) as http_client:
        rest = DeltaRestClient(client=http_client)
        manager = CandleStreamManager(rest_client=rest, max_candles_per_stream=10)

        c1 = normalize_ws_candle(
            json.loads(_ws_candle_json(cst=1797343800_000_000, ts=1797343948_770_591))
        )
        assert manager.ingest_ws_candle(c1).status == "accepted"
        assert manager.ingest_ws_candle(c1).status == "duplicate"

        c_stale_ts = normalize_ws_candle(
            json.loads(_ws_candle_json(cst=1797343800_000_000, ts=1797343940_000_000))
        )
        assert manager.ingest_ws_candle(c_stale_ts).status == "out_of_order"

        c2 = normalize_ws_candle(
            json.loads(_ws_candle_json(cst=1797344400_000_000, ts=1797344410_000_000))
        )
        r2 = manager.ingest_ws_candle(c2)
        assert r2.status == "accepted"
        assert r2.boundary_advanced is True
        assert r2.gap_timestamps == (
            datetime.fromtimestamp(1797344100, tz=timezone.utc),
        )
        # Provisional until REST confirms
        assert manager.get_confirmed_candles("XRPUSD", "5m") == []
        assert len(manager.get_provisional_candles("XRPUSD", "5m")) == 2

        c_old_bucket = normalize_ws_candle(
            json.loads(_ws_candle_json(cst=1797343800_000_000, ts=1797344420_000_000))
        )
        assert manager.ingest_ws_candle(c_old_bucket).status == "out_of_order"

        confirmed = await manager.backfill_and_confirm(
            symbol="XRPUSD",
            resolution="5m",
            start=1797343800,
            end=1797344400,
            as_of=1797344460,
        )
        assert [int(c.timestamp.timestamp()) for c in confirmed] == [1797343800]
        assert [
            int(c.timestamp.timestamp())
            for c in manager.get_provisional_candles("XRPUSD", "5m")
        ] == [1797344400]
        assert manager.get_missing_timestamps("XRPUSD", "5m") == [
            datetime.fromtimestamp(1797344100, tz=timezone.utc)
        ]
        stats = manager.get_stats("XRPUSD", "5m")
        assert stats["duplicate_updates"] == 1
        assert stats["out_of_order_updates"] == 2


@pytest.mark.asyncio
async def test_unaligned_now_utc_chunked_backfill_covers_every_bucket_exactly_once() -> None:
    requested_ranges: list[tuple[int, int]] = []
    requested_buckets: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start_s = int(request.url.params["start"])
        end_s = int(request.url.params["end"])
        requested_ranges.append((start_s, end_s))
        assert start_s % 300 == 0
        assert end_s % 300 == 0
        buckets = list(range(start_s, end_s + 1, 300))
        requested_buckets.extend(buckets)
        items = [
            {
                "time": ts,
                "open": 0.75,
                "high": 0.76,
                "low": 0.74,
                "close": 0.755,
                "volume": 100.0,
            }
            for ts in reversed(buckets)
        ]
        return httpx.Response(200, json={"success": True, "result": items})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        rest = DeltaRestClient(client=http_client)
        manager = CandleStreamManager(rest_client=rest, max_candles_per_stream=100)

        # Seed stream with unaligned wall-clock scenario (now_utc = 1797344400 + 127s)
        t_seed = 1797344400
        manager.ingest_ws_candle(
            normalize_ws_candle(
                json.loads(_ws_candle_json(cst=t_seed * 1_000_000, ts=(t_seed + 10) * 1_000_000))
            )
        )
        unaligned_now = datetime.fromtimestamp(1797344400 + 127, tz=timezone.utc)

        await manager.backfill_after_reconnect(
            lookback_intervals=5,
            max_backfill_intervals=20,
            max_candles_per_request=2,
            as_of=unaligned_now,
        )

    expected_buckets = [1797342900 + i * 300 for i in range(6)]  # 2900..4400
    assert requested_buckets == expected_buckets
    assert len(requested_buckets) == len(set(requested_buckets))
    # Every chunk is contiguous and non-overlapping
    assert requested_ranges == [
        (1797342900, 1797343200),
        (1797343500, 1797343800),
        (1797344100, 1797344400),
    ]
    assert [int(c.timestamp.timestamp()) for c in manager.get_confirmed_candles("XRPUSD", "5m")] == [
        1797342900,
        1797343200,
        1797343500,
        1797343800,
        1797344100,
    ]
    assert [int(c.timestamp.timestamp()) for c in manager.get_provisional_candles("XRPUSD", "5m")] == [
        1797344400
    ]


@pytest.mark.asyncio
async def test_concurrent_unsubscribe_during_initial_resubscribe_never_leaves_stale_subscribe() -> None:
    class YieldingSendWebSocket(FakeWebSocket):
        async def send(self, message: str | bytes) -> None:
            await asyncio.sleep(0.02)
            await super().send(message)

    ws = YieldingSendWebSocket()

    async def connect_fn(_: str) -> YieldingSendWebSocket:
        return ws

    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=10.0,
        pong_timeout=5.0,
    )
    await client.subscribe_candles(["BTCUSD", "XRPUSD"], ["5m"])

    client.start()
    # Yield just enough for _run_session to enter initial subscribe send, then unsubscribe XRPUSD
    await asyncio.sleep(0.005)
    await client.unsubscribe_candles(["XRPUSD"], ["5m"])
    await asyncio.sleep(0.05)

    assert client.desired_subscriptions == {"candlestick_5m": ["BTCUSD"]}

    # Verify ordering invariant: XRPUSD is NEVER subscribed after it was unsubscribed
    unsub_index = next(
        (
            idx
            for idx, msg in enumerate(ws.sent)
            if json.loads(msg).get("type") == "unsubscribe"
            and "XRPUSD" in json.loads(msg)["payload"]["channels"][0]["symbols"]
        ),
        None,
    )
    if unsub_index is not None:
        for later_msg in ws.sent[unsub_index + 1 :]:
            parsed = json.loads(later_msg)
            if parsed.get("type") == "subscribe":
                for ch in parsed["payload"]["channels"]:
                    assert "XRPUSD" not in ch["symbols"]

    await client.aclose()


@pytest.mark.asyncio
async def test_per_symbol_staleness_isolation_quiet_symbols_and_grace_period() -> None:
    # 1. Active BTCUSD must NOT mask stalled XRPUSD, while QUIET-OPT stays unflagged
    ws1 = FakeWebSocket(
        [
            json.dumps(
                {
                    "type": "subscriptions",
                    "channels": [
                        {
                            "name": "candlestick_5m",
                            "symbols": ["BTCUSD", "QUIET-OPT", "XRPUSD"],
                        }
                    ],
                }
            )
        ],
        auto_pong=True,
    )
    ws2 = FakeWebSocket(
        [
            _ws_candle_json(sy="XRPUSD"),
        ],
        auto_pong=True,
    )
    sockets = [ws1, ws2]

    async def connect_fn(_: str) -> FakeWebSocket:
        return sockets.pop(0)

    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=0.025,
        pong_timeout=0.04,
        stale_feed_timeout=0.09,
        initial_feed_grace_period=0.09,
        quiet_symbols=["QUIET-OPT"],
        max_reconnect_attempts=2,
        reconnect_backoff_seconds=0.0,
    )
    await client.subscribe_candles(["BTCUSD", "XRPUSD", "QUIET-OPT"], ["5m"])
    client.start()

    assert isinstance(await client.next_event(timeout=1.0), WsAckEvent)

    # Keep pumping BTCUSD candles every 20ms while XRPUSD & QUIET-OPT send nothing
    async def pump_btc() -> None:
        for i in range(8):
            if ws1.closed:
                break
            ws1.push(
                _ws_candle_json(
                    sy="BTCUSD",
                    cst=1797343800_000_000,
                    ts=1797343948_000_000 + i * 20_000,
                    o=90000.0,
                    h=90100.0,
                    l=89900.0,
                    c=90050.0,
                )
            )
            await asyncio.sleep(0.02)

    pumper = asyncio.create_task(pump_btc())

    reconnected = False
    for _ in range(15):
        ev = await client.next_event(timeout=1.0)
        if isinstance(ev, WsReconnectedEvent):
            reconnected = True
            break

    await pumper
    assert reconnected is True
    assert client.reconnect_count == 1
    statuses = client.get_feed_statuses()
    assert statuses[("QUIET-OPT", "5m")].is_quiet is True
    assert statuses[("QUIET-OPT", "5m")].is_stale is False

    await client.aclose()

    # 2. Newly subscribed symbol within initial_feed_grace_period is not marked stale prematurely
    ws_grace = FakeWebSocket(auto_pong=True)

    async def connect_grace(_: str) -> FakeWebSocket:
        return ws_grace

    grace_client = DeltaPublicWsClient(
        connect_fn=connect_grace,
        heartbeat_interval=0.025,
        pong_timeout=0.04,
        stale_feed_timeout=0.06,
        initial_feed_grace_period=0.25,
        max_reconnect_attempts=1,
        reconnect_backoff_seconds=0.0,
    )
    await grace_client.subscribe_candles(["NEW-PERP"], ["5m"])
    grace_client.start()
    await asyncio.sleep(0.11)  # > stale_feed_timeout (0.06), < initial_feed_grace_period (0.25)
    assert grace_client.reconnect_count == 0
    assert grace_client.get_stale_feeds() == []
    await grace_client.aclose()
