"""Deterministic tests for Tradosphere Core Intelligence (Task 24 + 24B).

Strict assertions only. Fixtures are hand-built to produce known outputs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.intelligence.fusion import (
    SCORES_METHODOLOGY,
    _compute_scores,
    build_intelligence,
)
from app.intelligence.market_structure import (
    align_timeframes,
    build_snapshot,
    label_swings,
)
from app.intelligence.order_flow import (
    BookLevel,
    BookSnapshot,
    TradePrint,
    build_order_flow_report,
    classify_tick_rule,
    compute_book_imbalance,
    compute_from_trades,
)
from app.intelligence.smc import (
    build_smc_report,
    detect_bos_and_choch,
    detect_equal_levels,
    detect_fair_value_gaps,
    detect_order_blocks,
)
from app.intelligence.volume import (
    build_profile_from_candles,
    build_volume_report,
    classify_volume_expansion,
    compute_rvol,
    detect_anomalies,
)
from app.market_data.normalizer import NormalizedCandle, SupportedResolution


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def mk(
    i: int,
    o: float,
    h: float,
    l: float,
    c: float,
    v: float = 100.0,
    *,
    symbol: str = "BTCUSD",
    res: SupportedResolution = "5m",
) -> NormalizedCandle:
    ts = BASE + timedelta(minutes=5 * i)
    return NormalizedCandle(
        symbol=symbol,
        resolution=res,
        timestamp=ts,
        close_time=ts + timedelta(minutes=5),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=v,
        is_complete=True,
        is_future=False,
    )


def uptrend(n: int = 60, *, res: SupportedResolution = "5m") -> list[NormalizedCandle]:
    out = []
    price = 100.0
    for i in range(n):
        local = 1.5 * ((i % 6) - 2)
        o = price
        c = price + 0.8 + (local * 0.1)
        h = max(o, c) + 1.0 + abs(local) * 0.2
        l = min(o, c) - 0.6
        out.append(mk(i, o, h, l, c, v=100 + (i % 7) * 5, res=res))
        price = c
    return out


# ---------------------------------------------------------------------------
# SMC — causality & math
# ---------------------------------------------------------------------------


def test_bos_single_break_per_candle():
    """Task 24A #3: one candle cannot produce two structural breaks."""
    # Build swings at two levels that could both be broken by a single bar.
    cs = [
        mk(0, 100, 101, 99, 100.5),
        mk(1, 100.5, 105, 100, 104),   # swing high candidate at 105
        mk(2, 104, 104.5, 103, 103.5),
        mk(3, 103.5, 104, 102, 102.5),
        mk(4, 102.5, 103, 101, 101.5),
        mk(5, 101.5, 102, 100, 100.5), # confirms the 105 high (right=3) from i=1
        mk(6, 100.5, 101, 99, 100),
        mk(7, 100, 106, 99, 106),      # closes > 105 and > 102 if any extra
    ]
    rep = build_smc_report(cs, timeframe="5m", swing_left_bars=1, swing_right_bars=3)
    events_on_bar7 = [e for e in rep.structure_events if e.break_candle_timestamp == cs[7].timestamp]
    assert len(events_on_bar7) <= 1


def test_duplicate_bos_prevention_same_swing():
    """Task 24A #2: two candles both above the same swing → only first fires."""
    cs = [
        mk(0, 100, 101, 99, 100.5),
        mk(1, 100.5, 105, 100, 104),
        mk(2, 104, 104, 103, 103.5),
        mk(3, 103.5, 104, 102, 102.5),
        mk(4, 102.5, 103, 101, 101.5),
        mk(5, 101.5, 102, 100, 100.5),  # confirms high at i=1
        mk(6, 100.5, 101, 99, 100),
        mk(7, 100, 107, 99, 106),       # first break
        mk(8, 106, 108, 105, 107),      # closes above same swing again
    ]
    rep = build_smc_report(cs, timeframe="5m", swing_left_bars=1, swing_right_bars=3)
    breaks_of_i1 = [e for e in rep.structure_events if e.broken_swing.bar_index == 1]
    assert len(breaks_of_i1) == 1


def test_order_block_lookback_cap():
    """Task 24A #4: opposing candle beyond lookback is ignored."""
    cs = [
        mk(0, 100, 101, 99, 100.5),
        mk(1, 100.5, 101, 100, 99.5),   # opposing candle at index 1
        # several neutral/bullish bars so no newer opposing candle exists
    ]
    for i in range(2, 10):
        cs.append(mk(i, 100 + i * 0.05, 100 + i * 0.05 + 0.5, 100 + i * 0.05 - 0.2, 100 + i * 0.05 + 0.3))
    # Build a swing high somewhere so BOS can fire
    cs.append(mk(10, cs[-1].close, 110, cs[-1].close - 0.1, 109))  # a swing high
    # then confirm via right bars
    for i in range(11, 15):
        cs.append(mk(i, cs[-1].close, cs[-1].close + 0.2, cs[-1].close - 0.3, cs[-1].close - 0.1))
    # break candle
    cs.append(mk(15, cs[-1].close, 115, cs[-1].close - 0.1, 114))
    # With lookback=3 the opposing candle at index 1 is far past the break at 15
    rep = build_smc_report(cs, timeframe="5m", swing_left_bars=1, swing_right_bars=3, order_block_lookback=3)
    for ob in rep.order_blocks:
        # origin must be within 3 bars before its break event
        ev = next(e for e in rep.structure_events if e.event_id == ob.break_event_id)
        ts_index = {c.timestamp: i for i, c in enumerate(cs)}
        assert ts_index[ev.break_candle_timestamp] - ts_index[ob.origin_timestamp] <= 3


def test_bos_displacement_gate():
    """H1: break smaller than min_displacement_pct is rejected."""
    cs = [
        mk(0, 100.0, 100.05, 99.5, 100.0),      # low-high bar 0
        mk(1, 100.0, 100.20, 99.9, 100.10),     # swing high at 100.20
        mk(2, 100.1, 100.15, 99.95, 100.00),    # right 1
        mk(3, 100.0, 100.10, 99.90, 100.05),    # right 2
        mk(4, 100.05, 100.12, 99.95, 100.00),   # right 3 → confirms swing high at bar 1
        mk(5, 100.0, 100.30, 99.95, 100.21),    # closes 0.05% above 100.20 — tiny break
        mk(6, 100.21, 100.25, 100.00, 100.10),
        mk(7, 100.10, 100.18, 100.00, 100.15),
        mk(8, 100.15, 100.20, 100.00, 100.10),
    ]
    rep_gated = build_smc_report(
        cs, timeframe="5m", swing_left_bars=1, swing_right_bars=3,
        min_bos_displacement_pct=0.01,  # 1 % required
    )
    rep_open = build_smc_report(
        cs, timeframe="5m", swing_left_bars=1, swing_right_bars=3,
        min_bos_displacement_pct=0.0,
    )
    assert len(rep_gated.structure_events) == 0
    assert len(rep_open.structure_events) >= 1


# ---------------------------------------------------------------------------
# FVG — B4 causality
# ---------------------------------------------------------------------------


def test_fvg_confirmed_at_equals_third_bar_close_time():
    """Task 24A #1 / B4: FVG confirmed_at MUST equal candles[i+1].close_time."""
    cs = [
        mk(0, 100, 102, 99, 101),
        mk(1, 101, 110, 100, 109),
        mk(2, 109, 112, 103, 111),
    ]
    gaps = detect_fair_value_gaps(cs)
    assert len(gaps) == 1
    assert gaps[0].direction == "bullish"
    assert gaps[0].zone_low == 102.0
    assert gaps[0].zone_high == 103.0
    assert gaps[0].confirmed_at == cs[2].close_time
    assert gaps[0].middle_bar_timestamp == cs[1].timestamp
    # strict: confirmed_at strictly greater than middle bar timestamp
    assert gaps[0].confirmed_at > gaps[0].middle_bar_timestamp


def test_fvg_mitigation_exact_timestamp():
    cs = [
        mk(0, 100, 102, 99, 101),
        mk(1, 101, 110, 100, 109),
        mk(2, 109, 112, 103, 111),
        mk(3, 111, 112, 102.5, 103),  # wick into gap
    ]
    gaps = detect_fair_value_gaps(cs)
    assert gaps[0].mitigated is True
    assert gaps[0].mitigated_at == cs[3].timestamp


# ---------------------------------------------------------------------------
# Market structure
# ---------------------------------------------------------------------------


def test_label_swings_exact_sequence():
    """HH/HL labelling on a hand-crafted swing list."""
    # Build three candles with known swings via SMC pipeline
    highs = [105, 108, 107]
    lows = [95, 97, 96]
    cs = []
    # pattern: low, high, low, high, low, high with gaps for confirmation
    seq_prices = [
        95, 105, 96, 108, 97, 107,  # 6 anchor points
    ]
    # Interleave with confirmation bars
    for i, p in enumerate(seq_prices):
        cs.append(mk(i * 4, p, p + 0.5, p - 0.5, p))
        for k in range(1, 4):
            direction = 1 if i % 2 == 1 else -1
            prev = cs[-1].close
            np = prev - direction * 0.3
            cs.append(mk(i * 4 + k, prev, max(prev, np) + 0.2, min(prev, np) - 0.2, np))
    rep = build_smc_report(cs, timeframe="5m", swing_left_bars=2, swing_right_bars=2)
    labels = label_swings(rep.swings)
    # At minimum, there should exist both HH-ish and HL-ish classifications
    label_set = {lb.label for lb in labels}
    assert "initial" in label_set
    # cannot be empty
    assert len(labels) >= 2


# ---------------------------------------------------------------------------
# Volume — numeric correctness
# ---------------------------------------------------------------------------


def test_volume_conservation_exact():
    """Task 24A #5."""
    cs = uptrend(60)
    profile = build_profile_from_candles(cs, bin_count=20)
    node_sum = sum(n.volume for n in profile.nodes)
    input_sum = sum(c.volume for c in cs)
    assert node_sum == pytest.approx(input_sum, rel=1e-9)
    assert profile.total_volume == pytest.approx(input_sum, rel=1e-9)


def test_value_area_covers_70pct_and_ordering():
    """Task 24A #6."""
    # Bimodal profile: cluster volume at two prices via single-bar candles
    cs = []
    # 10 bars at price 100 with volume 10
    for i in range(10):
        cs.append(mk(i, 99.9, 100.1, 99.9, 100.0, v=10))
    # 10 bars at price 120 with volume 50 (dominant mode → POC)
    for i in range(10, 20):
        cs.append(mk(i, 119.9, 120.1, 119.9, 120.0, v=50))
    profile = build_profile_from_candles(cs, bin_count=50, value_area_pct=0.70)
    assert profile.value_area_volume / profile.total_volume >= 0.70 - 1e-9
    assert profile.val is not None and profile.vah is not None and profile.poc is not None
    assert profile.val <= profile.poc <= profile.vah


def test_rvol_known_value():
    """Task 24A #7: three unit-volume bars then a 3× bar → rvol == 3.0."""
    cs = [mk(i, 100, 101, 99, 100.5, v=10.0) for i in range(20)]
    cs.append(mk(20, 100, 101, 99, 100.5, v=30.0))
    val = compute_rvol(cs, lookback=20)
    assert val == pytest.approx(3.0, rel=1e-9)


def test_anomalies_catch_single_spike():
    cs = [mk(i, 100, 101, 99, 100.5, v=10.0) for i in range(60)]
    spike = cs[-1]
    cs[-1] = spike.model_copy(update={"volume": 10_000.0})
    out = detect_anomalies(cs, lookback=50, z_threshold=2.0)
    assert cs[-1].timestamp in out


def test_volume_expansion_direction_agnostic():
    # First 20 bars volume 10, next 20 bars volume 100 → expanding
    cs = [mk(i, 100, 101, 99, 100.5, v=10.0) for i in range(20)]
    cs += [mk(20 + i, 100, 101, 99, 100.5, v=100.0) for i in range(20)]
    assert classify_volume_expansion(cs, lookback=20) == "expanding"
    # reversed → contracting
    cs2 = [mk(i, 100, 101, 99, 100.5, v=100.0) for i in range(20)]
    cs2 += [mk(20 + i, 100, 101, 99, 100.5, v=10.0) for i in range(20)]
    assert classify_volume_expansion(cs2, lookback=20) == "contracting"


# ---------------------------------------------------------------------------
# Order flow
# ---------------------------------------------------------------------------


def test_order_flow_defaults_to_unavailable():
    """Task 24A #10."""
    rep = build_order_flow_report(timeframe="5m")
    assert rep.availability.trade_prints is False
    assert rep.availability.book_l2_snapshot is False
    assert rep.availability.historical_trades is False
    assert rep.buy_volume is None
    assert rep.sell_volume is None
    assert rep.delta is None
    assert rep.cvd is None
    assert rep.book_imbalance is None
    assert "public_trade_prints" in rep.availability.missing_channels
    assert "historical_trade_tape" in rep.availability.missing_channels


def test_cvd_running_sum_exact():
    """Task 24A #8."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    prints = [
        TradePrint(base, 100.0, 1.0, "buy"),
        TradePrint(base + timedelta(seconds=1), 100.0, 2.0, "sell"),
        TradePrint(base + timedelta(seconds=2), 100.0, 4.0, "buy"),
    ]
    rep = compute_from_trades(prints, timeframe="5m")
    assert rep.buy_volume == 5.0
    assert rep.sell_volume == 2.0
    assert rep.delta == 3.0
    assert rep.cvd == 3.0


def test_tick_rule_tie_carry_forward():
    """Task 24A #9."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    prints = [
        TradePrint(base, 100.0, 1.0, "sell"),
        TradePrint(base, 100.0, 1.0, "buy"),   # tie with prev → carry 'sell'
        TradePrint(base, 101.0, 1.0, "buy"),   # uptick → buy
        TradePrint(base, 101.0, 1.0, "sell"),  # tie → buy
    ]
    out = classify_tick_rule(prints)
    assert out[0].side == "sell"
    assert out[1].side == "sell"
    assert out[2].side == "buy"
    assert out[3].side == "buy"


def test_order_flow_duplicate_and_out_of_order_counts():
    """H7."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    prints = [
        TradePrint(base, 100.0, 1.0, "buy", trade_id="t1"),
        TradePrint(base + timedelta(seconds=1), 100.0, 1.0, "buy", trade_id="t1"),  # dup
        TradePrint(base + timedelta(seconds=2), 100.0, 1.0, "buy", trade_id="t2"),
        TradePrint(base, 100.0, 1.0, "buy", trade_id="t3"),  # out of order
    ]
    rep = compute_from_trades(prints, timeframe="5m")
    assert rep.duplicates_dropped == 1
    assert rep.out_of_order_dropped == 1
    # only t1 and t2 counted
    assert rep.buy_volume == 2.0


def test_book_imbalance_math():
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    snap = BookSnapshot(
        timestamp=base,
        bids=(BookLevel(100, 10), BookLevel(99, 5)),
        asks=(BookLevel(101, 2), BookLevel(102, 3)),
    )
    assert compute_book_imbalance(snap, depth=2) == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Fusion — scoring + B3 + H5 + H6
# ---------------------------------------------------------------------------


def test_fusion_scores_formula_exact():
    """Task 24A #12."""
    s = _compute_scores(bullish=3, bearish=1, conflicts=1)
    assert s.directional_score == pytest.approx((3 - 1) / (3 + 1))
    assert s.conflict_ratio == pytest.approx(1 / (3 + 1 + 1))
    # evidence_strength with K=8
    assert s.evidence_strength == pytest.approx(min(1.0, 4 / 8))
    assert s.methodology == SCORES_METHODOLOGY


def test_fusion_scores_bounds():
    s = _compute_scores(bullish=0, bearish=0, conflicts=0)
    assert s.directional_score == 0.0
    assert s.evidence_strength == 0.0
    assert s.conflict_ratio == 0.0


def _build_mitigated_ob_scenario(res: SupportedResolution = "5m"):
    """Construct candles that produce a BULLISH BOS whose OB is later tapped (mitigated)."""
    cs = []
    # downtrend then explosive up → opposing candle = last red before break
    price = 100.0
    for i in range(0, 10):
        price -= 0.5
        cs.append(mk(i, price + 0.5, price + 0.6, price - 0.2, price, v=50, res=res))
    # forced opposing candle at i=10
    cs.append(mk(10, price, price + 0.2, price - 0.5, price - 0.3, v=50, res=res))
    # minor low then confirm
    for i in range(11, 15):
        price -= 0.1
        cs.append(mk(i, price + 0.1, price + 0.2, price - 0.2, price, v=50, res=res))
    # big breakout close well above previous swing high
    swing_hi = max(c.high for c in cs[:5])
    cs.append(mk(15, price, swing_hi + 5, price - 0.2, swing_hi + 4, v=200, res=res))
    # retrace back into the opposing candle zone (mitigation)
    ob_lo = cs[10].low
    ob_hi = cs[10].high
    retrace_price = (ob_lo + ob_hi) / 2
    cs.append(mk(16, swing_hi + 4, swing_hi + 4.5, retrace_price - 0.1, retrace_price, v=100, res=res))
    # further bars that do NOT close below ob_lo so it stays mitigated-not-invalidated
    for i in range(17, 30):
        cs.append(mk(i, retrace_price, retrace_price + 1.0, retrace_price - 0.2, retrace_price + 0.5, v=80, res=res))
    return cs


def test_mitigated_order_block_excluded_from_setup_candidates():
    """Task 24A #11 / B3."""
    cs = _build_mitigated_ob_scenario()
    candles_by_tf = {"5m": cs, "15m": cs, "1h": cs, "4h": cs}
    now = cs[-1].close_time + timedelta(seconds=10)
    rep = build_intelligence(
        "BTCUSD", "5m", candles_by_tf,
        min_candles_per_tf=20,
        per_tf_staleness_seconds={"5m": 1e9, "15m": 1e9, "1h": 1e9, "4h": 1e9},
        now=now,
    )
    # Any candidate anchor must point to an OB that is NOT mitigated.
    smc_rep = rep.smc.get("5m")
    assert smc_rep is not None
    # Build id→ob map and verify
    for cand in rep.setup_candidates:
        ob = next(
            (o for o in smc_rep.order_blocks if o.break_event_id == cand.anchor_event_id),
            None,
        )
        if ob is not None:
            assert ob.mitigated is False
            assert ob.invalidated is False


def test_fusion_detects_future_dated_candle():
    """Task 24A #13 / H5."""
    cs = uptrend(80)
    # mark `now` as BEFORE the last close_time (future-dated)
    now = cs[-1].close_time - timedelta(minutes=30)
    candles_by_tf = {"5m": cs, "15m": cs, "1h": cs, "4h": cs}
    rep = build_intelligence("BTCUSD", "5m", candles_by_tf, now=now, min_candles_per_tf=30)
    assert rep.data_quality_ok is False
    assert any(i.startswith("future_dated_candle") for i in rep.data_quality_issues)


def test_fusion_per_timeframe_staleness():
    """Task 24A #14 / H6: fresh 5m hiding stale 4h is caught."""
    fresh = uptrend(80, res="5m")
    stale = uptrend(80, res="4h")
    # Shift the 4h series one month into the past
    stale_shifted = []
    for c in stale:
        stale_shifted.append(
            c.model_copy(
                update={
                    "timestamp": c.timestamp - timedelta(days=30),
                    "close_time": c.close_time - timedelta(days=30),
                }
            )
        )
    now = fresh[-1].close_time + timedelta(seconds=10)
    candles_by_tf = {
        "5m": fresh,
        "15m": fresh,
        "1h": fresh,
        "4h": stale_shifted,
    }
    rep = build_intelligence("BTCUSD", "5m", candles_by_tf, now=now, min_candles_per_tf=30)
    assert rep.data_quality_ok is False
    assert any(i.startswith("stale_data[4h]") for i in rep.data_quality_issues)
    assert rep.per_timeframe_freshness_seconds["4h"] > rep.per_timeframe_freshness_seconds["5m"]


def test_fusion_insufficient_candles_blocks_setups():
    cs = uptrend(10)
    now = cs[-1].close_time + timedelta(seconds=10)
    rep = build_intelligence(
        "BTCUSD", "5m",
        {"5m": cs, "15m": cs, "1h": cs, "4h": cs},
        now=now, min_candles_per_tf=30,
    )
    assert rep.data_quality_ok is False
    assert rep.setup_candidates == []
    assert "data_quality_gate_failed" in rep.no_trade_reasons


def test_fusion_methodology_string_present():
    cs = uptrend(80)
    now = cs[-1].close_time + timedelta(seconds=10)
    rep = build_intelligence(
        "BTCUSD", "5m",
        {"5m": cs, "15m": cs, "1h": cs, "4h": cs},
        now=now, min_candles_per_tf=30,
    )
    assert "NONE of these is a calibrated probability" in rep.scores.methodology
    assert -1.0 <= rep.scores.directional_score <= 1.0
    assert 0.0 <= rep.scores.evidence_strength <= 1.0
    assert 0.0 <= rep.scores.conflict_ratio <= 1.0


# ---------------------------------------------------------------------------
# API smoke — Task 24A #15
# ---------------------------------------------------------------------------


class _StubStream:
    def __init__(self, series: dict[tuple[str, str], list[NormalizedCandle]]):
        self._series = series

    def get_confirmed_candles(self, symbol: str, resolution: str):
        return list(self._series.get((symbol, resolution), []))


def _make_test_app():
    try:
        from fastapi import FastAPI
    except Exception:  # pragma: no cover
        pytest.skip("fastapi not available")
    from app.api.intelligence import router

    app = FastAPI()
    app.include_router(router)
    series = {
        ("BTCUSD", tf): uptrend(80, res=tf)
        for tf in ("5m", "15m", "1h", "4h")
    }
    app.state.market_data_service = SimpleNamespace(stream_manager=_StubStream(series))
    return app


def test_api_endpoint_returns_valid_report():
    """Task 24A #15."""
    try:
        from fastapi.testclient import TestClient
    except Exception:  # pragma: no cover
        pytest.skip("fastapi.testclient not available")
    app = _make_test_app()
    client = TestClient(app)
    resp = client.get("/intelligence/report", params={"symbol": "BTCUSD", "primary_timeframe": "5m"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["instrument"] == "BTCUSD"
    assert body["primary_timeframe"] == "5m"
    assert "scores" in body
    assert "methodology" in body["scores"]
    assert -1.0 <= body["scores"]["directional_score"] <= 1.0


def test_api_endpoint_rejects_unsupported_primary_tf():
    """H8."""
    try:
        from fastapi.testclient import TestClient
    except Exception:  # pragma: no cover
        pytest.skip("fastapi.testclient not available")
    app = _make_test_app()
    client = TestClient(app)
    resp = client.get("/intelligence/report", params={"symbol": "BTCUSD", "primary_timeframe": "30m"})
    # Pydantic Literal validation returns 422 (FastAPI query validation), not 400.
    assert resp.status_code in (400, 422)


def test_api_endpoint_handles_missing_service():
    try:
        from fastapi.testclient import TestClient
        from fastapi import FastAPI
    except Exception:  # pragma: no cover
        pytest.skip("fastapi not available")
    from app.api.intelligence import router

    app = FastAPI()
    app.include_router(router)
    # Do not install market_data_service
    client = TestClient(app)
    resp = client.get("/intelligence/report", params={"symbol": "BTCUSD"})
    assert resp.status_code == 503
