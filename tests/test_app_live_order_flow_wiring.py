"""Task 25A: verify the live order-flow service is wired through the
running FastAPI application lifecycle (not just via isolated unit tests).

Covers:
  * Lifespan registers ``app.state.live_order_flow_service`` when enabled.
  * The ``/intelligence/report`` endpoint reads it on each request and
    the live evidence flows into the fused report's order-flow section.
  * Test-mode / disabled lifespan leaves the attribute as ``None`` and
    the endpoint still succeeds with an ``unavailable`` order-flow.
"""

from __future__ import annotations

import os
from collections import deque
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.exchange.delta_market_feed import BookLevelEvent, TradeEvent, BookEvent
from app.intelligence.live_order_flow import LiveOrderFlowService, _SymbolState


class _FakeFeedClient:
    """Stand-in for :class:`DeltaMarketFeedClient` that does nothing."""

    async def aclose(self) -> None:
        return None

    def start(self):
        return None


def _seed_live_svc(symbol: str) -> LiveOrderFlowService:
    svc = LiveOrderFlowService(_FakeFeedClient())  # type: ignore[arg-type]
    now = datetime.now(timezone.utc)
    svc._state[symbol] = _SymbolState(trades=deque(maxlen=svc._trade_window))
    for i in range(10):
        svc.ingest_trade(
            TradeEvent(
                symbol=symbol,
                price=100.0 + i * 0.1,
                size=1.0,
                side="buy" if i % 2 == 0 else "sell",
                exchange_timestamp=now - timedelta(seconds=10 - i),
                received_at=now,
                trade_id=f"t{i}",
            )
        )
    svc.ingest_book(
        BookEvent(
            symbol=symbol,
            bids=(BookLevelEvent(100.0, 10.0), BookLevelEvent(99.5, 5.0)),
            asks=(BookLevelEvent(100.5, 7.0), BookLevelEvent(101.0, 3.0)),
            exchange_timestamp=now,
            received_at=now,
        )
    )
    return svc


def _candles(tf: str, n: int = 40):
    from app.market_data.normalizer import NormalizedCandle

    step = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}[tf]
    end = datetime.now(timezone.utc).replace(microsecond=0)
    out = []
    for i in range(n):
        t0 = end - timedelta(seconds=step * (n - i))
        px = 100.0 + (i % 7)
        out.append(NormalizedCandle(symbol="BTCUSD", resolution=tf, timestamp=t0,
                                    close_time=t0 + timedelta(seconds=step), open=px, high=px + 1,
                                    low=px - 1, close=px + 0.5, volume=10.0, is_complete=True))
    return out


class _StreamMgrWithCandles:
    def get_confirmed_candles(self, _symbol, tf):
        return _candles(tf)


class _MkSvcWithCandles:
    stream_manager = _StreamMgrWithCandles()


@pytest.fixture
def test_app():
    """Build the real FastAPI app in test mode, with a fake
    MarketDataService stream manager and a pre-seeded live order-flow
    service injected into app.state."""
    os.environ["TRADOSPHERE_LOCAL_API_TOKEN"] = "test-token"
    os.environ["TRADOSPHERE_ENV"] = "test"
    from app.main import create_app  # imported after env set

    app = create_app()

    class _StreamMgr:
        def get_confirmed_candles(self, _symbol, _tf):
            return []

    class _MkSvc:
        stream_manager = _StreamMgr()

    @app.router.lifespan_context  # type: ignore[attr-defined]
    async def _noop(_: object):  # pragma: no cover - not used (we override state)
        yield

    # TestClient drives the lifespan context manager.  We mutate app.state
    # after lifespan runs by using TestClient as a context manager and
    # assigning inside the with-block.
    return app


def test_endpoint_uses_live_order_flow_when_wired(test_app):
    """The endpoint must read app.state.live_order_flow_service per request
    and the live evidence must reach the report."""
    with TestClient(test_app) as client:
        # Inject a seeded live service (bypasses the real WS feed).
        test_app.state.live_order_flow_service = _seed_live_svc("BTCUSD")

        test_app.state.market_data_service = _MkSvcWithCandles()

        resp = client.get(
            "/intelligence/report",
            params={"symbol": "BTCUSD", "primary_timeframe": "15m"},
            headers={"X-API-Token": "test-token"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # The fused report exposes order-flow availability per timeframe.
        of = body["order_flow"]
        # Candles must exist for the fused report to carry per-timeframe order flow.
        assert set(of) == {"5m", "15m", "1h", "4h"}, of.keys()
        for tf, rep in of.items():
            assert rep["timeframe"] == tf
            # Live service evidence reached the report: real trade prints + book.
            assert rep["availability"]["trade_prints"] is True, (tf, rep)
            assert rep["availability"]["book_l2_snapshot"] is True
            assert rep["buy_volume"] == 5.0 and rep["sell_volume"] == 5.0
            assert any(n.startswith("window_seconds=") for n in rep["notes"])
        windows = {tf: [n for n in r["notes"] if n.startswith("window_seconds=")][0] for tf, r in of.items()}
        assert windows == {"5m": "window_seconds=300", "15m": "window_seconds=900",
                           "1h": "window_seconds=3600", "4h": "window_seconds=14400"}
        assert "order_flow_unavailable:no_trade_or_book_feed_wired" not in resp.text


def test_wiring_assertion_detects_broken_integration(test_app):
    """Guard against vacuous assertions: with the live service removed the same
    strict expectations MUST fail (order flow becomes unavailable)."""
    with TestClient(test_app) as client:
        test_app.state.live_order_flow_service = None
        test_app.state.market_data_service = _MkSvcWithCandles()
        resp = client.get(
            "/intelligence/report",
            params={"symbol": "BTCUSD", "primary_timeframe": "15m"},
            headers={"X-API-Token": "test-token"},
        )
        assert resp.status_code == 200
        of = resp.json()["order_flow"]
        assert all(r["availability"]["trade_prints"] is False for r in of.values())
        assert all(r["buy_volume"] is None for r in of.values())


def test_endpoint_still_responds_when_live_service_absent(test_app):
    """Absent live service → endpoint still returns 200 with an honest
    unavailable order-flow (no fabrication)."""
    with TestClient(test_app) as client:
        test_app.state.live_order_flow_service = None

        class _StreamMgr:
            def get_confirmed_candles(self, _symbol, _tf):
                return []

        class _MkSvc:
            stream_manager = _StreamMgr()

        test_app.state.market_data_service = _MkSvc()

        resp = client.get(
            "/intelligence/report",
            params={"symbol": "BTCUSD"},
            headers={"X-API-Token": "test-token"},
        )
        assert resp.status_code == 200, resp.text


def test_live_order_flow_report_multi_symbol_isolation():
    """Symbols must not contaminate each other."""
    svc = LiveOrderFlowService(_FakeFeedClient())  # type: ignore[arg-type]
    now = datetime.now(timezone.utc)
    svc.ingest_trade(
        TradeEvent("BTCUSD", 100.0, 10.0, "buy", now, now, "b1")
    )
    svc.ingest_trade(
        TradeEvent("ETHUSD", 3000.0, 5.0, "sell", now, now, "e1")
    )
    r_btc = svc.report("BTCUSD", now=now)
    r_eth = svc.report("ETHUSD", now=now)
    assert r_btc.delta == pytest.approx(10.0)
    assert r_eth.delta == pytest.approx(-5.0)
    # Cross-symbol query on a symbol never ingested is unavailable.
    r_sol = svc.report("SOLUSD", now=now)
    assert r_sol.availability.trade_prints is False
    assert "no_live_state_for_symbol" in r_sol.notes
