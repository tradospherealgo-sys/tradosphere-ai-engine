import asyncio
from datetime import datetime, timedelta, timezone
import json

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.exchange.delta_rest import DeltaRestClient
from app.exchange.delta_ws import DeltaPublicWsClient
from app.main import create_app
from app.services.market_data_service import MarketDataService


class MockServiceWebSocket:
    """In-memory WebSocket connection for service integration tests."""

    def __init__(self, incoming: list[object] | None = None) -> None:
        self._incoming: asyncio.Queue[object] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(item)
        self.sent: list[str] = []
        self.closed = False
        self.close_code: int | None = None

    def push(self, item: object) -> None:
        self._incoming.put_nowait(item)

    async def send(self, message: str | bytes) -> None:
        text = message if isinstance(message, str) else message.decode()
        self.sent.append(text)
        parsed = json.loads(text)
        if parsed.get("type") == "subscribe":
            self._incoming.put_nowait(
                json.dumps(
                    {
                        "type": "subscriptions",
                        "channels": parsed["payload"]["channels"],
                    }
                )
            )

    async def recv(self) -> str | bytes:
        item = await self._incoming.get()
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[return-value]

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code


def _ws_candle(
    symbol: str,
    res: str,
    cst_s: int,
    *,
    ts_s: int | None = None,
    c: float = 0.755,
) -> str:
    ts_val = (ts_s if ts_s is not None else cst_s + 10) * 1_000_000
    return json.dumps(
        {
            "type": f"candlestick_{res}",
            "sy": symbol,
            "res": res,
            "cst": cst_s * 1_000_000,
            "ts": ts_val,
            "o": 0.750,
            "h": 0.760,
            "l": 0.745,
            "c": c,
            "v": 1500.0,
        }
    )


def _catalogue_response(request: httpx.Request) -> httpx.Response:
    # Discovery may send contract_types/states filters (Task 22, F4); the mock ignores
    # them and returns a mixed catalogue, so local eligibility filtering must still
    # drop options and non-allowlisted symbols.
    return httpx.Response(
        200,
        json={
            "success": True,
            "meta": {"after": None, "before": None, "limit": 3000, "total_count": 6},
            "result": [
                {
                    "id": 1,
                    "symbol": "C-BTC-90000-261225",
                    "contract_type": "call_options",
                    "state": "live",
                    "trading_status": "operational",
                    "settlement_time": "2026-12-26T12:00:00Z",
                },
                {
                    "id": 2,
                    "symbol": "BTCUSD",
                    "contract_type": "perpetual_futures",
                    "state": "live",
                    "trading_status": "operational",
                },
                {
                    "id": 3,
                    "symbol": "XRPUSD",
                    "contract_type": "perpetual_futures",
                    "state": "live",
                    "trading_status": "operational",
                },
                {
                    "id": 4,
                    "symbol": "ETHUSD",
                    "contract_type": "perpetual_futures",
                    "state": "live",
                    "trading_status": "halted",  # not tradable
                },
                {
                    "id": 5,
                    "symbol": "SOLUSD",
                    "contract_type": "perpetual_futures",
                    "state": "live",
                    "trading_status": "operational",
                },
                {
                    "id": 6,
                    "symbol": "DOGEUSD",  # not in configured allowlist
                    "contract_type": "perpetual_futures",
                    "state": "live",
                    "trading_status": "operational",
                },
            ],
        },
    )


def test_config_market_data_validation() -> None:
    cfg = Settings(
        _env_file=None,
        market_data_symbols=" BTCUSD , XRPUSD , BTCUSD ",
        market_data_resolutions="5m, 15m",
    )
    assert cfg.market_data_symbols == ["BTCUSD", "XRPUSD"]
    assert cfg.market_data_resolutions == ["5m", "15m"]

    with pytest.raises(ValidationError):
        Settings(_env_file=None, market_data_resolutions=["2m"])

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            ws_heartbeat_interval_seconds=20.0,
            ws_stale_feed_timeout_seconds=10.0,
        )


@pytest.mark.asyncio
async def test_fastapi_lifespan_discovery_filtering_ws_routing_and_health() -> None:
    ws = MockServiceWebSocket()
    candle_ts = 1797343800

    async def connect_fn(_: str) -> MockServiceWebSocket:
        return ws

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return _catalogue_response(request)
        if request.url.path == "/v2/history/candles":
            return httpx.Response(200, json={"success": True, "result": []})
        return httpx.Response(404)

    settings = Settings(
        _env_file=None,
        market_data_symbols=["BTCUSD", "ETHUSD", "XRPUSD", "SOLUSD"],
        market_data_max_subscriptions=2,  # caps eligible [BTCUSD, XRPUSD, SOLUSD] -> [BTCUSD, XRPUSD]
        market_data_resolutions=["5m", "15m"],
        market_data_backfill_interval_seconds=60.0,
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest_client = DeltaRestClient(client=http_client)
    ws_client = DeltaPublicWsClient(
        connect_fn=connect_fn,
        heartbeat_interval=10.0,
        pong_timeout=5.0,
    )
    service = MarketDataService(
        settings=settings,
        rest_client=rest_client,
        ws_client=ws_client,
    )
    app = create_app(settings=settings, market_data_service=service)

    try:
        with TestClient(app) as client:
            # Push a live provisional 5m candle for XRPUSD
            ws.push(_ws_candle("XRPUSD", "5m", candle_ts, c=0.758))

            # Wait briefly for WS consumer task to ingest the candle
            for _ in range(30):
                candles_resp = client.get(
                    "/market-data/candles",
                    params={"symbol": "XRPUSD", "resolution": "5m", "include_provisional": True},
                )
                if candles_resp.json()["provisional_candles"]:
                    break
                await asyncio.sleep(0.02)

            liveness = client.get("/health/live")
            assert liveness.status_code == 200
            assert liveness.json() == {"status": "alive"}

            health_resp = client.get("/health/market-data")
            assert health_resp.status_code == 200
            health = health_resp.json()

            assert health["api_liveness"] == {"status": "healthy"}
            assert health["exchange_connectivity"]["status"] == "connected"
            assert health["exchange_connectivity"]["discovered_total_products"] == 6
            assert health["exchange_connectivity"]["eligible_perpetual_count"] == 2
            assert health["exchange_connectivity"]["subscribed_symbols"] == ["BTCUSD", "XRPUSD"]
            assert health["exchange_connectivity"]["subscribed_resolutions"] == ["5m", "15m"]

            assert health["websocket_transport"]["status"] == "connected"
            assert health["websocket_transport"]["acknowledged_subscriptions"] == {
                "candlestick_15m": ["BTCUSD", "XRPUSD"],
                "candlestick_5m": ["BTCUSD", "XRPUSD"],
            }
            assert len(health["feed_statuses"]) == 4  # 2 symbols * 2 resolutions

            # Confirmed-only view must NOT expose provisional WS candle
            confirmed_only = client.get(
                "/market-data/candles",
                params={"symbol": "XRPUSD", "resolution": "5m"},
            ).json()
            assert confirmed_only["confirmed_candles"] == []
            assert confirmed_only["provisional_candles"] == []

            # include_provisional=True exposes it clearly separated
            with_prov = client.get(
                "/market-data/candles",
                params={"symbol": "XRPUSD", "resolution": "5m", "include_provisional": True},
            ).json()
            assert len(with_prov["provisional_candles"]) == 1
            assert with_prov["provisional_candles"][0]["is_complete"] is False
            assert with_prov["provisional_candles"][0]["close"] == 0.758

        # On TestClient exit (lifespan shutdown), WS is closed cleanly and tasks are stopped
        assert ws.closed is True
        assert ws.close_code == 1000
        assert service._consumer_task is None
        assert service._backfill_task is None
    finally:
        await http_client.aclose()


def test_startup_rest_failure_degrades_safely_without_crashing_api_liveness() -> None:
    def failing_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>502 Bad Gateway</html>")

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(failing_handler))
    rest_client = DeltaRestClient(
        client=http_client, max_retries=0, retry_backoff_seconds=0.0
    )
    ws = MockServiceWebSocket()

    async def connect_fn(_: str) -> MockServiceWebSocket:
        return ws

    settings = Settings(
        _env_file=None,
        market_data_symbols=["BTCUSD"],
        market_data_resolutions=["5m"],
    )
    ws_client = DeltaPublicWsClient(connect_fn=connect_fn)
    service = MarketDataService(
        settings=settings,
        rest_client=rest_client,
        ws_client=ws_client,
    )
    app = create_app(settings=settings, market_data_service=service)

    with TestClient(app) as client:
        # Exchange discovery failed: alive, but never reported healthy or ready.
        assert client.get("/health/live").json() == {"status": "alive"}
        assert client.get("/health").json()["status"] == "unhealthy"
        assert client.get("/health/ready").status_code == 503
        health = client.get("/health/market-data").json()
        assert health["api_liveness"] == {"status": "healthy"}
        assert health["exchange_connectivity"]["status"] == "disconnected"
        assert health["exchange_connectivity"]["rest_discovery_ok"] is False
        assert "DeltaHttpError" in health["exchange_connectivity"]["last_discovery_error"]
        assert health["exchange_connectivity"]["subscribed_symbols"] == []
        assert health["websocket_transport"]["status"] == "stopped"
        assert service._consumer_task is None
        assert service._backfill_task is None


@pytest.mark.asyncio
async def test_periodic_confirmation_backfill_and_failed_or_partial_safety() -> None:
    t0 = 1797343800
    t1 = 1797344100
    t2 = 1797344400
    mode = "fail"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return _catalogue_response(request)
        if request.url.path == "/v2/history/candles":
            if mode == "fail":
                return httpx.Response(502, text="bad gateway")
            # Partial response: confirms t0, omits t1 (gap), returns active t2
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "time": t0,
                            "open": 0.750,
                            "high": 0.761,
                            "low": 0.744,
                            "close": 0.756,
                            "volume": 9000.0,
                        }
                    ],
                },
            )
        return httpx.Response(404)

    ws = MockServiceWebSocket(
        [
            _ws_candle("XRPUSD", "5m", t0, c=0.755),
            # Skips t1 -> t1 marked missing & pending; advances to t2 -> t0 pending
            _ws_candle("XRPUSD", "5m", t2, c=0.759),
        ]
    )

    async def connect_fn(_: str) -> MockServiceWebSocket:
        return ws

    settings = Settings(
        _env_file=None,
        market_data_symbols=["XRPUSD"],
        market_data_resolutions=["5m"],
        market_data_backfill_interval_seconds=0.05,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        rest_client = DeltaRestClient(
            client=http_client, max_retries=0, retry_backoff_seconds=0.0
        )
        ws_client = DeltaPublicWsClient(
            connect_fn=connect_fn, heartbeat_interval=10.0, pong_timeout=5.0
        )
        service = MarketDataService(
            settings=settings,
            rest_client=rest_client,
            ws_client=ws_client,
            # Pin the clock inside the t2 candle: with the wall clock this test broke
            # as soon as real time moved past the hard-coded timestamps.
            utc_now_fn=lambda: datetime.fromtimestamp(t2 + 60, tz=timezone.utc),
        )

        # Idempotent start does not spawn duplicate tasks
        await service.start()
        consumer_task_1 = service._consumer_task
        backfill_task_1 = service._backfill_task
        await service.start()
        assert service._consumer_task is consumer_task_1
        assert service._backfill_task is backfill_task_1

        # Wait for WS ingestion of t0 and t2
        for _ in range(30):
            if service.stream_manager.get_pending_confirmation("XRPUSD", "5m"):
                break
            await asyncio.sleep(0.02)

        # 1. Failed REST confirmation keeps pending & missing unconfirmed and marks exchange degraded
        await service.confirm_pending_intervals(
            as_of=datetime.fromtimestamp(t2 + 60, tz=timezone.utc)
        )
        assert service.stream_manager.get_confirmed_candles("XRPUSD", "5m") == []
        assert len(service.stream_manager.get_pending_confirmation("XRPUSD", "5m")) == 2
        assert service.stream_manager.get_missing_timestamps("XRPUSD", "5m") == [
            datetime.fromtimestamp(t1, tz=timezone.utc)
        ]
        health_failed = service.get_health_status()
        assert health_failed.exchange_connectivity.status == "degraded"
        assert health_failed.exchange_connectivity.last_backfill_ok is False
        assert health_failed.candle_integrity.total_pending_confirmation == 2
        assert health_failed.candle_integrity.total_missing_intervals == 1

        # 2. Partial REST confirmation confirms t0 ONLY; missing t1 MUST stay unconfirmed/missing
        mode = "partial"
        await service.confirm_pending_intervals(
            as_of=datetime.fromtimestamp(t2 + 60, tz=timezone.utc)
        )
        confirmed = service.stream_manager.get_confirmed_candles("XRPUSD", "5m")
        assert [int(c.timestamp.timestamp()) for c in confirmed] == [t0]
        # The start-up warm-up window also reports intervals before t0 that the mock
        # exchange never returns; inside the live window only t1 may be missing.
        assert [
            ts
            for ts in service.stream_manager.get_missing_timestamps("XRPUSD", "5m")
            if ts >= datetime.fromtimestamp(t0, tz=timezone.utc)
        ] == [datetime.fromtimestamp(t1, tz=timezone.utc)]
        assert service.stream_manager.get_pending_confirmation("XRPUSD", "5m") == [
            datetime.fromtimestamp(t1, tz=timezone.utc)
        ]

        # Idempotent stop cleanly shuts down tasks and WS
        await service.stop()
        await service.stop()
        assert service._consumer_task is None
        assert service._backfill_task is None
        assert ws.closed is True


def test_daily_pivots_endpoint_available_missing_and_disabled() -> None:
    day_14 = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    now_clock = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return _catalogue_response(request)
        if request.url.path == "/v2/history/candles" and request.url.params.get("resolution") == "1d":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "time": int(day_14.timestamp()),
                            "open": 95.0,
                            "high": 112.0,
                            "low": 90.0,
                            "close": 101.0,
                            "volume": 1000.0,
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"success": True, "result": []})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest_client = DeltaRestClient(client=http_client)
    ws = MockServiceWebSocket()

    async def connect_fn(_: str) -> MockServiceWebSocket:
        return ws

    settings = Settings(
        _env_file=None,
        market_data_symbols=["BTCUSD"],
        market_data_resolutions=["5m"],
        market_data_daily_lookback_days=1,
    )
    ws_client = DeltaPublicWsClient(connect_fn=connect_fn)
    service = MarketDataService(
        settings=settings,
        rest_client=rest_client,
        ws_client=ws_client,
        utc_now_fn=lambda: now_clock,
    )
    app = create_app(settings=settings, market_data_service=service)

    with TestClient(app) as client:
        # Valid completed previous UTC day -> exact pivots returned
        ok = client.get("/market-data/daily-pivots", params={"symbol": "BTCUSD"})
        assert ok.status_code == 200
        body = ok.json()
        assert body["status"] == "available"
        assert body["daily_candle"]["high"] == 112.0
        assert body["daily_candle"]["low"] == 90.0
        assert body["daily_candle"]["close"] == 101.0
        assert body["pivots"]["pp"] == pytest.approx(101.0)
        assert body["pivots"]["r1"] == pytest.approx(101.0 + 0.382 * 22.0)
        assert body["pivots"]["s1"] == pytest.approx(101.0 - 0.382 * 22.0)

        # Symbol without cached daily session -> explicit missing status, no fabricated pivots
        missing = client.get("/market-data/daily-pivots", params={"symbol": "XRPUSD"})
        assert missing.status_code == 200
        assert missing.json()["status"] == "missing"
        assert missing.json()["pivots"] is None

        # Naive as_of rejected cleanly
        assert (
            client.get(
                "/market-data/daily-pivots",
                params={"symbol": "BTCUSD", "as_of": "2026-12-15T10:00:00"},
            ).status_code
            == 422
        )

    # Disabled market data service -> explicit disabled status
    disabled_app = create_app(
        settings=Settings(_env_file=None, market_data_enabled=False)
    )
    with TestClient(disabled_app) as client:
        resp = client.get("/market-data/daily-pivots", params={"symbol": "BTCUSD"})
        assert resp.status_code == 200
        assert resp.json()["status"] == "disabled"
        assert resp.json()["pivots"] is None


@pytest.mark.asyncio
async def test_chart_analysis_endpoint_overlays_warmup_gaps_and_provisional() -> None:
    from app.market_data.normalizer import normalize_ws_candle
    from app.strategy.indicators import calculate_ema_series

    eval_time = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    step = timedelta(minutes=15)
    first_ts = eval_time - step * 32

    raw_rows: list[dict[str, object]] = []
    for i in range(32):
        dt = first_ts + step * i
        if i < 15:
            o, h, l, c = 94.0 + i * 0.2, 97.5 + i * 0.2, 93.5 + i * 0.2, 94.2 + i * 0.2
        elif i in (15, 16, 17):
            o, h, l, c = 96.0, 96.5, 93.8 - (i - 15) * 0.3, 94.0
        elif i == 18:
            o, h, l, c = 94.0, 94.5, 92.60, 93.4
        elif i in (19, 20, 21):
            o, h, l, c = 93.5 + (i - 19) * 0.4, 95.5 + (i - 19) * 0.5, 93.1, 94.2 + (i - 19) * 0.5
        elif i == 22:
            o, h, l, c = 95.5, 99.0, 95.0, 96.0
        elif i in (23, 24):
            o, h, l, c = 96.0, 97.0, 93.2, 93.6
        elif i == 25:
            o, h, l, c = 93.4, 94.0, 92.10, 93.10
        else:
            base = 93.5 + (i - 25) * 1.4
            o, h, l, c = base, base + 0.8, base - 0.3, base + 0.6
        raw_rows.append(
            {"time": int(dt.timestamp()), "open": o, "high": h, "low": l, "close": c, "volume": 100.0}
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return _catalogue_response(request)
        if request.url.path == "/v2/history/candles":
            res = request.url.params.get("resolution")
            if res == "15m":
                return httpx.Response(200, json={"success": True, "result": raw_rows})
            if res == "5m":
                # Insufficient warmup (10 candles < 27)
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "result": [
                            {
                                "time": int((eval_time - timedelta(minutes=5 * (10 - idx))).timestamp()),
                                "open": 100.0,
                                "high": 101.0,
                                "low": 99.0,
                                "close": 100.5,
                                "volume": 10.0,
                            }
                            for idx in range(10)
                        ],
                    },
                )
        return httpx.Response(200, json={"success": True, "result": []})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest_client = DeltaRestClient(client=http_client)
    ws = MockServiceWebSocket()

    async def connect_fn(_: str) -> MockServiceWebSocket:
        return ws

    settings = Settings(
        _env_file=None,
        market_data_symbols=["BTCUSD"],
        market_data_resolutions=["5m", "15m"],
        market_data_daily_enabled=False,
    )
    ws_client = DeltaPublicWsClient(connect_fn=connect_fn)
    service = MarketDataService(
        settings=settings,
        rest_client=rest_client,
        ws_client=ws_client,
        utc_now_fn=lambda: eval_time,
    )

    try:
        app = create_app(settings=settings, market_data_service=service)
        with TestClient(app) as client:
            await service.stream_manager.backfill_and_confirm(
                symbol="BTCUSD",
                resolution="15m",
                start=first_ts,
                end=eval_time - step,
                as_of=eval_time,
            )
            await service.stream_manager.backfill_and_confirm(
                symbol="BTCUSD",
                resolution="5m",
                start=eval_time - timedelta(minutes=50),
                end=eval_time - timedelta(minutes=5),
                as_of=eval_time,
            )
            # Add active provisional bar at eval_time (must NOT alter confirmed EMA/swings/sweeps)
            service.stream_manager.ingest_ws_candle(
                normalize_ws_candle(
                    {
                        "type": "candlestick_15m",
                        "sy": "BTCUSD",
                        "res": "15m",
                        "cst": int(eval_time.timestamp()) * 1_000_000,
                        "ts": (int(eval_time.timestamp()) + 10) * 1_000_000,
                        "o": 102.0,
                        "h": 105.0,
                        "l": 101.0,
                        "c": 104.0,
                        "v": 250.0,
                    }
                )
            )

            resp = client.get(
                "/market-data/chart-analysis",
                params={"symbol": "BTCUSD", "resolution": "15m", "include_provisional": True},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert len(data["confirmed_candles"]) == 32
            assert len(data["provisional_candles"]) == 1
            assert data["provisional_candles"][0]["close"] == 104.0
            assert data["ema_ready"] is True
            expected_ema = calculate_ema_series(
                [float(r["close"]) for r in raw_rows], 9
            )
            assert len(data["ema_points"]) == len(expected_ema)
            assert data["ema_points"][-1]["value"] == pytest.approx(expected_ema[-1])
            assert any(s["kind"] == "low" for s in data["swings"])
            assert all(
                datetime.fromisoformat(s["confirmed_at"].replace("Z", "+00:00")) <= eval_time
                for s in data["swings"]
            )
            assert len(data["sweeps"]) == 1
            assert data["sweeps"][0]["direction"] == "bullish"
            assert data["swing_retracement"] is not None

            # 5m has insufficient history -> ema_ready is False cleanly
            resp_5m = client.get(
                "/market-data/chart-analysis",
                params={"symbol": "BTCUSD", "resolution": "5m"},
            )
            assert resp_5m.status_code == 200
            d5 = resp_5m.json()
            assert d5["ema_ready"] is False
            assert d5["ema_points"] == []
            assert "Insufficient completed candles" in d5["ema_reason"]
    finally:
        await http_client.aclose()
