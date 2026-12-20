"""Task 26D independent-verification regression tests.

Each test is tied to a defect found in the audit (see
docs/ml/26D_26E_INDEPENDENT_VERIFICATION_REPORT.md):

D1  direction literals ("bull"/"bear") never matched the engine's
    ("bullish"/"bearish") -> OB/FVG features were all 0/NaN, trend never +1.
D2  liquidity-sweep detector scanned only the last 50 bars of the series.
D3  order blocks were exposed at ``origin_close_time`` (before their break).
D4  mitigation / invalidation used candle OPEN time, leaking one bar.
D5  ``bars_since_*`` was in seconds, not bars.
D6  structural_trend ignored CHoCH.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.intelligence.smc import build_smc_report
from app.ml.structural import (
    STRUCTURAL_FEATURE_COLUMNS as COLS,
    _ActiveZone,
    _event_bars_since,
    _pack_obs,
    _sweep_bars_pass,
    _candles_from_df,
    build_structural_features,
)
from tests.test_ml_structural import _market

STEP = 300


def _build(df):
    return build_structural_features(df, symbol="X", resolution="5m")


def _assert_equal_cols(a: pd.DataFrame, b: pd.DataFrame, cols=COLS):
    for c in cols:
        np.testing.assert_allclose(
            a[c].to_numpy(), b[c].to_numpy(), equal_nan=True, rtol=1e-12, atol=1e-12,
            err_msg=f"column {c}",
        )


# --- D1: features are not vacuous ------------------------------------------------

def test_every_structural_feature_is_populated_and_both_signs_occur():
    f = _build(_market(1500, seed=0))
    for c in COLS:
        assert f[c].notna().any(), f"{c} is entirely NaN (vacuous feature)"
    for c in ("active_bull_ob_count", "active_bear_ob_count",
              "active_bull_fvg_count", "active_bear_fvg_count"):
        assert f[c].max() > 0, f"{c} never non-zero (D1 regression)"
    assert set(f["structural_trend"].unique()) == {-1.0, 0.0, 1.0}
    assert set(f["last_liquidity_sweep_direction"].unique()) == {-1.0, 0.0, 1.0}


# --- Prefix equivalence over ALL 21 columns (incl. sweeps, D2) --------------------

@pytest.mark.parametrize("seed", range(6))
def test_prefix_equivalence_all_columns(seed):
    full = _market(700, seed=seed)
    f_full = _build(full)
    for cut in (130, 260, 410, 555, 699):
        f_pre = _build(full.iloc[:cut].copy())
        _assert_equal_cols(f_full.iloc[:cut].reset_index(drop=True), f_pre)


# --- Adversarial future perturbation, several market regimes ----------------------

def _regime(kind: str, n: int = 700) -> pd.DataFrame:
    df = _market(n, seed=21)
    t = np.arange(n)
    if kind == "trend_up":
        m = np.exp(0.0015 * t)
    elif kind == "trend_down":
        m = np.exp(-0.0015 * t)
    elif kind == "choppy":
        m = 1 + 0.03 * np.sin(t / 5.0)
    else:
        m = np.ones(n)
    for c in ("open", "high", "low", "close"):
        df[c] = df[c] * m
    return df


@pytest.mark.parametrize("regime", ["trend_up", "trend_down", "choppy", "random"])
@pytest.mark.parametrize("mode", ["scale_up", "crash", "spike_wicks", "flatline"])
def test_adversarial_future_perturbation_all_columns(regime, mode):
    base = _regime(regime)
    cut = 400
    p = base.copy()
    tail = p.index >= cut
    if mode == "scale_up":
        p.loc[tail, ["open", "high", "low", "close"]] *= 4.0
    elif mode == "crash":
        p.loc[tail, ["open", "high", "low", "close"]] *= 0.05
    elif mode == "spike_wicks":
        p.loc[tail, "high"] *= 1.5
        p.loc[tail, "low"] *= 0.5
    else:
        px = float(p.loc[cut, "close"])
        p.loc[tail, ["open", "high", "low", "close"]] = px
    a, b = _build(base), _build(p)
    _assert_equal_cols(a.iloc[:cut].reset_index(drop=True), b.iloc[:cut].reset_index(drop=True))


# --- D3: order-block availability is the BREAK close, not the origin close --------

def test_order_block_available_at_break_close_not_origin_close():
    df = _market(1200, seed=0)
    candles = _candles_from_df(df, symbol="X", resolution="5m")
    rep = build_smc_report(candles, timeframe="5m", sweep_lookback_bars=None)
    ev = {e.event_id: e for e in rep.structure_events}
    checked = 0
    for d in ("bullish", "bearish"):
        zones = _pack_obs(rep.order_blocks, d, ev, STEP)
        for z, ob in zip(zones, [o for o in rep.order_blocks if o.direction == d and o.break_event_id in ev]):
            brk = ev[ob.break_event_id].break_candle_close_time.timestamp()
            assert z.confirmed_at == brk
            if ob.origin_close_time.timestamp() < brk:
                checked += 1  # origin strictly earlier than break: the leaky case
    assert checked > 10


# --- D4: mitigation known only at the mitigating candle's CLOSE -------------------

def test_mitigation_not_visible_before_mitigating_candle_closes():
    T = 10_000.0  # open time of mitigating candle; it closes at T + STEP
    z = _ActiveZone(mid=100, low=99, high=101, confirmed_at=T - 5 * STEP,
                    mitigated_at=T + STEP, invalidated_at=float("inf"))
    # bars close at T (previous bar) and T+STEP (mitigating bar)
    ct = np.array([T - STEP, T, T + STEP, T + 2 * STEP], dtype=float)
    prices = np.full(4, 100.0)
    cnt, *_ = _sweep_bars_pass(ct, prices, [z])
    # active through the bar closing at T; gone from the mitigating bar's close.
    assert cnt.tolist() == [1.0, 1.0, 0.0, 0.0]


def test_pack_functions_shift_engine_open_stamps_by_one_step():
    df = _market(1200, seed=0)
    rep = build_smc_report(_candles_from_df(df, symbol="X", resolution="5m"),
                           timeframe="5m", sweep_lookback_bars=None)
    ev = {e.event_id: e for e in rep.structure_events}
    n = 0
    for ob in rep.order_blocks:
        if ob.mitigated_at is None:
            continue
        z = _pack_obs([ob], ob.direction, ev, STEP)[0]
        assert z.mitigated_at == ob.mitigated_at.timestamp() + STEP
        n += 1
    assert n > 5


# --- D5: bars_since is expressed in bars -----------------------------------------

def test_bars_since_event_is_in_bars():
    ct = np.array([1000, 1300, 1600, 1900], dtype=float)
    out = _event_bars_since(ct, [1300.0], STEP)
    assert np.isnan(out[0])
    assert out.tolist()[1:] == [0.0, 1.0, 2.0]


def test_bars_since_values_are_whole_bars_end_to_end():
    f = _build(_market(800, seed=4))
    for c in ("bars_since_last_bos", "bars_since_last_choch", "bars_since_last_liquidity_sweep"):
        v = f[c].dropna().to_numpy()
        assert np.allclose(v, np.round(v)) and v.max() < 800


# --- D6: CHoCH flips the structural trend immediately ----------------------------

def test_structural_trend_follows_every_structure_break_including_choch():
    df = _market(1500, seed=0)
    rep = build_smc_report(_candles_from_df(df, symbol="X", resolution="5m"),
                           timeframe="5m", sweep_lookback_bars=None)
    f = _build(df).set_index("available_at")
    # last event per close time wins
    last = {}
    for e in rep.structure_events:
        last[int(e.break_candle_close_time.timestamp())] = 1.0 if e.direction == "bullish" else -1.0
    assert any(e.kind == "CHoCH" for e in rep.structure_events)
    for ts, sign in last.items():
        assert f.loc[ts, "structural_trend"] == sign


# --- nearest-zone / FVG size selection --------------------------------------------

def test_nearest_zone_selection_distance_and_size_come_from_same_zone():
    zones = [
        _ActiveZone(mid=105, low=104, high=106, confirmed_at=0, mitigated_at=float("inf"), invalidated_at=float("inf")),
        _ActiveZone(mid=101, low=100, high=102, confirmed_at=0, mitigated_at=float("inf"), invalidated_at=float("inf")),
        _ActiveZone(mid=95, low=94, high=96, confirmed_at=0, mitigated_at=500, invalidated_at=float("inf")),
    ]
    cnt, mid, dist, size = _sweep_bars_pass(np.array([100.0, 600.0]), np.array([99.0, 99.0]), zones)
    assert cnt.tolist() == [3.0, 2.0]
    # price 99: nearest by |mid-price| among active; at ct=100 zone 95 (d=4) vs 101 (d=2) -> 101
    assert mid.tolist() == [101.0, 101.0]
    assert dist[0] == pytest.approx((101 - 99) / 99)
    assert size[0] == pytest.approx((102 - 100) / 99)


# --- Input validation hardening (26D/26E independent audit) ---------------------------


def test_structural_features_sorts_unsorted_input_identically():
    df = _market(200, seed=9)
    shuffled = df.sample(frac=1.0, random_state=42).reset_index(drop=True)
    a = _build(df)
    b = _build(shuffled)
    assert b["available_at"].is_monotonic_increasing
    _assert_equal_cols(a, b)


def test_structural_features_rejects_duplicate_time_nan_and_bad_resolution():
    df = _market(60, seed=9)
    dup = pd.concat([df, df.iloc[[5]]], ignore_index=True)
    with pytest.raises(ValueError, match="duplicate"):
        _build(dup)

    bad = df.copy()
    bad.loc[5, "close"] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        _build(bad)

    with pytest.raises(ValueError, match="unsupported resolution"):
        build_structural_features(df, symbol="X", resolution="2h")  # type: ignore[arg-type]
