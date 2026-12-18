"""Task 22 market-data regressions: F3 (cold-start HTF warm-up) and F4 (catalogue caching)."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from app.exchange.delta_rest import DeltaHttpError, DeltaRestClient
from app.market_data.candle_stream import CandleStreamManager


def _candle_handler(requests: list[tuple[str, int, int]]):
    def handler(request: httpx.Request) -> httpx.Response:
        res = request.url.params["resolution"]
        start = int(request.url.params["start"])
        end = int(request.url.params["end"])
        requests.append((res, start, end))
        step = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}[res]
        first = ((start + step - 1) // step) * step
        items = [
            {"time": ts, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 10.0}
            for ts in range(first, end + 1, step)
        ]
        return httpx.Response(200, json={"success": True, "result": list(reversed(items))})

    return handler


@pytest.mark.asyncio
async def test_cold_start_backfills_lower_timeframe_across_the_last_htf_candle() -> None:
    """F3: 5m history must reach warm-up bars *before* the last completed 4h close."""
    warmup = 27
    # 07:56 UTC: the last completed 4h candle closed at 04:00, 3h56m ago.
    now = datetime(2026, 12, 18, 7, 56, tzinfo=timezone.utc)
    last_htf_close = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
    requests: list[tuple[str, int, int]] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_candle_handler(requests))) as http:
        manager = CandleStreamManager(rest_client=DeltaRestClient(client=http), max_candles_per_stream=500)
        manager.ensure_streams(["BTCUSD"], ["5m", "15m", "1h", "4h"])
        await manager.backfill_after_reconnect(
            lookback_intervals=5, min_warmup_bars=warmup, max_backfill_intervals=500, as_of=now
        )
    for res, step in (("5m", 300), ("15m", 900), ("1h", 3600)):
        confirmed = manager.get_confirmed_candles("BTCUSD", res)
        before_htf_close = [c for c in confirmed if c.close_time <= last_htf_close]
        assert len(before_htf_close) >= warmup, (res, len(before_htf_close))
    # Before the fix the 5m request started at ~05:41 (warm-up + 2 bars), i.e. 0 bars before 04:00.
    first_5m_start = min(start for res, start, _ in requests if res == "5m")
    assert first_5m_start <= int(last_htf_close.timestamp()) - warmup * 300


def _products_handler(calls: list[httpx.Request], *, fail: list[bool], empty: list[bool]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if fail and fail[0]:
            return httpx.Response(500, json={"success": False})
        result = [] if (empty and empty[0]) else [
            {"id": 1, "symbol": "BTCUSD", "contract_type": "perpetual_futures", "state": "live",
             "trading_status": "operational"},
        ]
        return httpx.Response(200, json={"success": True, "result": result, "meta": {"after": None}})

    return handler


@pytest.mark.asyncio
async def test_product_catalogue_is_cached_per_filter_and_shared() -> None:
    """F4: repeated discovery / options / enrichment calls reuse one download."""
    calls: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_products_handler(calls, fail=[], empty=[]))) as http:
        client = DeltaRestClient(client=http, max_retries=0)
        perps = await client.get_products_cached(contract_types=("perpetual_futures",), states=("live",))
        again = await client.get_products_cached(contract_types=("perpetual_futures",), states=("live",))
        assert [p.symbol for p in perps] == [p.symbol for p in again] == ["BTCUSD"]
        assert len(calls) == 1
        assert calls[0].url.params["contract_types"] == "perpetual_futures"
        assert calls[0].url.params["states"] == "live"
        await client.get_products_cached()  # different filter -> its own download
        assert len(calls) == 2
        await client.get_products_cached(contract_types=("perpetual_futures",), states=("live",), force_refresh=True)
        assert len(calls) == 3


@pytest.mark.asyncio
async def test_product_catalogue_serves_stale_on_failure_and_never_pins_empty() -> None:
    calls: list[httpx.Request] = []
    fail, empty = [False], [True]
    async with httpx.AsyncClient(transport=httpx.MockTransport(_products_handler(calls, fail=fail, empty=empty))) as http:
        client = DeltaRestClient(client=http, max_retries=0)
        assert await client.get_products_cached() == []
        empty[0] = False
        assert [p.symbol for p in await client.get_products_cached()] == ["BTCUSD"]  # empty was not cached
        fail[0] = True
        stale = await client.get_products_cached(ttl_seconds=0.0)  # expired; refresh fails
        assert [p.symbol for p in stale] == ["BTCUSD"]
        with pytest.raises(DeltaHttpError):
            await client.get_products_cached(ttl_seconds=0.0, max_stale_seconds=0.0)


@pytest.mark.asyncio
async def test_single_silent_feed_is_resubscribed_and_reconnects_at_most_once() -> None:
    """P2-02: one quiet symbol must not tear down every healthy stream every window."""
    import asyncio
    import json

    from app.exchange.delta_ws import DeltaPublicWsClient
    from tests.test_delta_ws import FakeWebSocket, _ws_candle_json

    sockets = [FakeWebSocket(auto_pong=True) for _ in range(5)]
    used: list[FakeWebSocket] = []

    async def connect_fn(_: str) -> FakeWebSocket:
        ws = sockets.pop(0)
        used.append(ws)
        return ws

    client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=0.02,
        pong_timeout=0.2,
        stale_feed_timeout=0.06,
        initial_feed_grace_period=0.06,
        max_reconnect_attempts=10,
        reconnect_backoff_seconds=0.0,
    )
    await client.subscribe_candles(["BTCUSD", "XRPUSD"], ["5m"])
    client.start()

    async def pump_btc() -> None:
        for i in range(60):  # ~0.6 s = 10 stale windows of continuous BTCUSD flow
            if used and not used[-1].closed:
                used[-1].push(_ws_candle_json(sy="BTCUSD", cst=1797343800_000_000,
                                              ts=1797343948_000_000 + i * 10_000))
            await asyncio.sleep(0.01)

    async def drain() -> None:
        while True:
            try:
                await client.next_event(timeout=0.05)
            except Exception:
                await asyncio.sleep(0)

    drainer = asyncio.create_task(drain())
    await pump_btc()
    drainer.cancel()
    try:
        await drainer
    except BaseException:
        pass

    resubscribes = [
        json.loads(m) for ws in used for m in ws.sent
        if json.loads(m).get("type") == "unsubscribe"
    ]
    assert resubscribes, "stale XRPUSD should be resubscribed in place"
    assert all(
        ch["symbols"] == ["XRPUSD"] for r in resubscribes for ch in r["payload"]["channels"]
    )
    # Old behaviour: a full reconnect every 0.06 s window (~9). Now: at most one escalation.
    assert client.reconnect_count <= 1
    statuses = client.get_feed_statuses()
    assert statuses[("XRPUSD", "5m")].is_stale is True  # still reported to health
    await client.aclose()
