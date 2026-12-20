"""TASK-27A: duplicate vs independent order-flow evidence in fusion."""

from __future__ import annotations

from app.intelligence.fusion import _collect_evidence
from app.intelligence.schemas import OrderFlowAvailability, OrderFlowReport


def _rep(tf, buy, sell, *, trades=True, book=0.1):
    if not trades:
        return OrderFlowReport(timeframe=tf, availability=OrderFlowAvailability(trade_prints=False),
                               notes=["insufficient_history"])
    d = buy - sell
    p = "buy" if buy > sell * 1.1 else "sell" if sell > buy * 1.1 else "balanced"
    return OrderFlowReport(timeframe=tf, availability=OrderFlowAvailability(trade_prints=True),
                           buy_volume=buy, sell_volume=sell, delta=d, cvd=d,
                           book_imbalance=book, aggressive_pressure=p)


def _of(**kw):
    return _collect_evidence({}, {}, {}, kw)


def test_identical_measurements_count_once():
    bull, bear, _ = _of(**{tf: _rep(tf, 3898, 3587 * 0.5) for tf in ("5m", "15m", "1h", "4h")})
    assert len(bull) == 1 and bear == []
    assert "5m+15m+1h+4h" in bull[0]


def test_independent_agreeing_windows_remain_separate_confirmations():
    bull, bear, _ = _of(**{"5m": _rep("5m", 50, 0), "15m": _rep("15m", 80, 20), "1h": _rep("1h", 95, 30)})
    assert len(bull) == 3 and bear == []


def test_conflicting_windows_produce_both_directions():
    bull, bear, _ = _of(**{"5m": _rep("5m", 50, 0), "4h": _rep("4h", 10, 90)})
    assert len(bull) == 1 and len(bear) == 1


def test_duplicate_subset_collapses_while_distinct_one_stays():
    bull, _, _ = _of(**{"5m": _rep("5m", 50, 0), "15m": _rep("15m", 50, 0), "1h": _rep("1h", 90, 10)})
    assert len(bull) == 2
    assert any("5m+15m" in b for b in bull)


def test_missing_or_balanced_is_not_confirmation():
    bull, bear, conf = _of(**{"5m": _rep("5m", 0, 0, trades=False), "15m": _rep("15m", 10, 10),
                              "1h": _rep("1h", 0, 0, trades=False), "4h": _rep("4h", 0, 0, trades=False)})
    assert bull == [] and bear == [] and conf == []


def test_unavailable_report_with_pressure_field_is_ignored():
    r = OrderFlowReport(timeframe="5m", availability=OrderFlowAvailability(trade_prints=False),
                        aggressive_pressure="buy")
    assert _of(**{"5m": r})[0] == []
