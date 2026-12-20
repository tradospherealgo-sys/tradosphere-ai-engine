"""TASK-27A: each order-flow timeframe uses its own independent window."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.exchange.delta_market_feed import BookEvent, BookLevelEvent, TradeEvent
from app.intelligence.live_order_flow import LiveOrderFlowService, TIMEFRAME_WINDOWS

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


class _Feed:
    async def aclose(self): ...
    def start(self): ...


def _svc(**kw) -> LiveOrderFlowService:
    return LiveOrderFlowService(_Feed(), **kw)  # type: ignore[arg-type]


_n = [0]


def _put(svc, ts, size, side, sym="BTCUSD"):
    _n[0] += 1
    svc.ingest_trade(TradeEvent(sym, 100.0, size, side, ts, ts, f"id{_n[0]}"))


def _tape(svc):
    """minute m before NOW (offset by 10s so no print sits on a boundary):
       0-4 buy 10 | 5-14 sell 3 | 15-59 buy 1 | 60-239 sell 1."""
    for m in range(239, -1, -1):
        ts = NOW - timedelta(minutes=m, seconds=10)
        if m < 5:
            _put(svc, ts, 10, "buy")
        elif m < 15:
            _put(svc, ts, 3, "sell")
        elif m < 60:
            _put(svc, ts, 1, "buy")
        else:
            _put(svc, ts, 1, "sell")


@pytest.fixture
def svc():
    s = _svc()
    s.mark_observation_start(NOW - timedelta(hours=6))
    _tape(s)
    return s


def test_window_mapping_is_distinct_per_timeframe():
    assert [TIMEFRAME_WINDOWS[t] for t in ("5m", "15m", "1h", "4h")] == [
        timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4)
    ]


def test_each_timeframe_uses_its_own_window(svc):
    r = {tf: svc.report("BTCUSD", timeframe=tf, now=NOW) for tf in ("5m", "15m", "1h", "4h")}
    assert (r["5m"].buy_volume, r["5m"].sell_volume) == (50.0, 0.0)
    assert (r["15m"].buy_volume, r["15m"].sell_volume) == (50.0, 30.0)
    assert (r["1h"].buy_volume, r["1h"].sell_volume) == (50.0 + 45.0, 30.0)
    # 4h: sells from m60..m239 -> 180 prints of 1
    assert (r["4h"].buy_volume, r["4h"].sell_volume) == (95.0, 30.0 + 180.0)
    assert len({(x.buy_volume, x.sell_volume) for x in r.values()}) == 4
    for tf, x in r.items():
        assert x.timeframe == tf


def test_window_boundaries_are_start_inclusive_end_inclusive_future_excluded():
    s = _svc()
    s.mark_observation_start(NOW - timedelta(hours=6))
    _put(s, NOW - timedelta(minutes=5, microseconds=1), 100, "buy")     # just outside -> out
    _put(s, NOW - timedelta(minutes=5), 1, "buy")                       # exactly at cutoff -> in
    _put(s, NOW, 2, "sell")                                             # exactly now -> in
    _put(s, NOW + timedelta(seconds=1), 1000, "buy")                    # future -> out
    r = s.report("BTCUSD", timeframe="5m", now=NOW)
    assert r.buy_volume == 1.0 and r.sell_volume == 2.0
    r15 = s.report("BTCUSD", timeframe="15m", now=NOW)
    assert r15.buy_volume == 101.0


def test_insufficient_history_is_explicit_not_substituted():
    s = _svc()
    s.mark_observation_start(NOW - timedelta(minutes=20))
    for m in range(19, -1, -1):
        _put(s, NOW - timedelta(minutes=m, seconds=10), 1, "buy")
    s.ingest_book(BookEvent("BTCUSD", (BookLevelEvent(99.0, 5.0),), (BookLevelEvent(101.0, 5.0),), NOW, NOW))
    ok5 = s.report("BTCUSD", timeframe="5m", now=NOW)
    ok15 = s.report("BTCUSD", timeframe="15m", now=NOW)
    short1h = s.report("BTCUSD", timeframe="1h", now=NOW)
    short4h = s.report("BTCUSD", timeframe="4h", now=NOW)
    assert ok5.buy_volume == 5.0 and ok15.buy_volume == 15.0
    for r, tf in ((short1h, "1h"), (short4h, "4h")):
        assert r.availability.trade_prints is False
        assert r.buy_volume is None and r.delta is None and r.aggressive_pressure == "unknown"
        assert any(n.startswith(f"insufficient_history[{tf}]") for n in r.notes)
        assert r.availability.book_l2_snapshot is True and r.book_imbalance == 0.0  # book is point-in-time


def test_feed_gap_makes_longer_windows_partial_until_covered():
    s = _svc()
    s.mark_observation_start(NOW - timedelta(hours=5))
    s.note_feed_gap_ended(NOW - timedelta(minutes=10))
    for m in range(29, -1, -1):
        _put(s, NOW - timedelta(minutes=m, seconds=10), 1, "buy")
    assert s.report("BTCUSD", timeframe="5m", now=NOW).buy_volume == 5.0
    r = s.report("BTCUSD", timeframe="15m", now=NOW)
    assert r.availability.trade_prints is False
    assert any("insufficient_history[15m]" in n for n in r.notes)


def test_capacity_eviction_marks_history_insufficient():
    s = _svc(trade_window=100)
    s.mark_observation_start(NOW - timedelta(hours=5))
    for i in range(150):
        _put(s, NOW - timedelta(seconds=(150 - i) * 10), 1, "buy")  # 25 min of prints, only newest 100 kept
    r = s.report("BTCUSD", timeframe="1h", now=NOW)
    assert r.availability.trade_prints is False
    assert any("insufficient_history[1h]" in n for n in r.notes)


def test_identical_underlying_inputs_give_identical_valid_results():
    s = _svc()
    s.mark_observation_start(NOW - timedelta(hours=6))
    for sec in (20, 10, 5):
        _put(s, NOW - timedelta(seconds=sec), 2, "buy")
    vals = {tf: s.report("BTCUSD", timeframe=tf, now=NOW) for tf in ("5m", "15m", "1h", "4h")}
    assert {(v.buy_volume, v.sell_volume, v.delta, v.cvd) for v in vals.values()} == {(6.0, 0.0, 6.0, 6.0)}
    assert all(any(n.startswith("window_seconds=") for n in v.notes) for v in vals.values())


def test_unknown_timeframe_rejected_and_unarmed_service_assumes_full_coverage():
    s = _svc()
    with pytest.raises(ValueError):
        s.report("BTCUSD", timeframe="2m", now=NOW)  # type: ignore[arg-type]
    _put(s, NOW - timedelta(seconds=3), 4, "buy")
    assert s.report("BTCUSD", timeframe="4h", now=NOW).buy_volume == 4.0


def test_retention_prunes_beyond_longest_window():
    s = _svc()
    _put(s, NOW - timedelta(hours=6), 1, "buy")
    _put(s, NOW, 1, "buy")
    assert len(s._state["BTCUSD"].trades) == 1


def test_warmup_status_reports_progress_and_readiness():
    s = _svc()
    assert all(w["ready"] for w in s.warmup_status(NOW).values())  # un-armed: nothing to warm
    s.mark_observation_start(NOW - timedelta(minutes=20))
    w = s.warmup_status(NOW)
    assert w["5m"]["ready"] and w["15m"]["ready"]
    assert not w["1h"]["ready"] and w["1h"]["eta_seconds"] == 2400.0 and w["1h"]["coverage_seconds"] == 1200.0
    assert not w["4h"]["ready"] and w["4h"]["eta_seconds"] == 13200.0
    s.note_feed_gap_ended(NOW - timedelta(minutes=2))  # a gap restarts coverage
    w = s.warmup_status(NOW)
    assert not w["5m"]["ready"] and w["5m"]["eta_seconds"] == 180.0


def test_health_snapshot_exposes_warmup():
    s = _svc()
    s.mark_observation_start(datetime.now(timezone.utc) - timedelta(minutes=10))
    snap = s.health_snapshot()
    assert snap["warmup"]["5m"]["ready"] and not snap["warmup"]["4h"]["ready"]
