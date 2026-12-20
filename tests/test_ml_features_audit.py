"""Task 26C independent-verification tests.

* An INDEPENDENT plain-python oracle (no pandas rolling / ewm) recomputes all
  15 quantitative features; the pipeline must agree.
* Causality: prefix equivalence + adversarial future perturbation.
* Defects D7 (rvol inf on zero volume) and D8 (nan_on_gap unimplemented).
* Brute-force verification of the multi-timeframe as-of alignment.
* Integrity of the generated datasets on disk (skipped if not present).
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.ml.alignment import align_mtf
from app.ml.features import FEATURE_DEFINITIONS, build_features, feature_columns
from app.ml.structural import STRUCTURAL_FEATURE_COLUMNS

REPO = Path(__file__).resolve().parents[1]


def _candles(n=400, step=300, seed=0, t0=1_700_000_000, zero_vol_every=0):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.002, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.002, n)))
    vol = np.abs(rng.normal(100, 30, n)) + 1
    if zero_vol_every:
        vol[::zero_vol_every] = 0.0
    return pd.DataFrame({"time": t0 + np.arange(n) * step, "open": open_, "high": high,
                         "low": low, "close": close, "volume": vol})


def oracle(df: pd.DataFrame, step: int) -> pd.DataFrame:
    o, h, l, c, v = (df[k].to_numpy(float) for k in ("open", "high", "low", "close", "volume"))
    t = df["time"].to_numpy(np.int64)
    n = len(c)
    R = {k: np.full(n, np.nan) for k in feature_columns()}
    for i in range(n):
        if i >= 1:
            R["ret_1"][i] = c[i] / c[i - 1] - 1
            R["log_ret_1"][i] = math.log(c[i] / c[i - 1])
        if i >= 5:
            R["mom_5"][i] = c[i] / c[i - 5] - 1
        if i >= 20:
            R["mom_20"][i] = c[i] / c[i - 20] - 1
            R["vol_20"][i] = np.std(R["ret_1"][i - 19:i + 1], ddof=1)
        rng = h[i] - l[i] + 1e-12
        R["body_ratio"][i] = abs(c[i] - o[i]) / rng
        R["upper_wick_ratio"][i] = (h[i] - max(o[i], c[i])) / rng
        R["lower_wick_ratio"][i] = (min(o[i], c[i]) - l[i]) / rng
        R["hl_range_pct"][i] = (h[i] - l[i]) / c[i]
    for i in range(19, n):
        R["hl_range_mean_20"][i] = R["hl_range_pct"][i - 19:i + 1].mean()
    for i in range(20, n):
        m = v[i - 20:i].mean()  # prior 20 bars, EXCLUDING bar i
        R["volume_mean_20"][i] = m
        R["rvol_20"][i] = v[i] / m if m > 0 else np.nan
    tr = np.empty(n)
    tr[0] = h[0] - l[0]
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    a = np.empty(n)
    a[0] = tr[0]
    for i in range(1, n):
        a[i] = tr[i] / 14 + a[i - 1] * 13 / 14
    R["atr_14"][13:] = a[13:]
    R["atr_14_norm"][13:] = a[13:] / c[13:]
    R["signed_ret_times_rvol"] = np.sign(R["ret_1"]) * R["rvol_20"]
    # nan_on_gap policy
    gap = np.zeros(n, bool)
    gap[1:] = np.diff(t) != step
    for k, d in FEATURE_DEFINITIONS.items():
        if d.lookback_bars > 0:
            for i in range(n):
                if gap[max(0, i - d.lookback_bars + 1): i + 1].any():
                    R[k][i] = np.nan
    return pd.DataFrame(R)


def _assert_match(f, r):
    for k in feature_columns():
        a, b = f[k].to_numpy(), r[k].to_numpy()
        assert (np.isnan(a) == np.isnan(b)).all(), f"{k}: NaN pattern differs"
        m = ~np.isnan(a)
        np.testing.assert_allclose(a[m], b[m], rtol=1e-9, atol=1e-12, err_msg=k)


def test_all_15_features_match_independent_oracle_synthetic():
    d = _candles(500, seed=3)
    _assert_match(build_features(d, resolution_seconds=300), oracle(d, 300))


def test_all_15_features_match_independent_oracle_with_gaps_and_zero_volume():
    d = _candles(500, seed=4, zero_vol_every=7)
    d = d.drop(index=[60, 61, 200, 333]).reset_index(drop=True)   # 3 gaps
    f = build_features(d, resolution_seconds=300)
    _assert_match(f, oracle(d, 300))
    assert not np.isinf(f[feature_columns()].to_numpy(float)).any()


@pytest.mark.skipif(not (REPO / "data/candles/BTCUSD/4h.parquet").exists(), reason="no data")
@pytest.mark.parametrize("sym,res,step", [("BTCUSD", "4h", 14400), ("ETHUSD", "1h", 3600),
                                          ("XRPUSD", "15m", 900)])
def test_features_match_independent_oracle_on_real_candles(sym, res, step):
    d = pd.read_parquet(REPO / f"data/candles/{sym}/{res}.parquet")
    _assert_match(build_features(d, resolution_seconds=step), oracle(d, step))


# --- D7 ------------------------------------------------------------------------------

def test_rvol_is_nan_not_inf_when_trailing_volume_is_zero():
    d = _candles(60, seed=1)
    d.loc[10:35, "volume"] = 0.0          # 26 consecutive zero-volume bars
    d.loc[36, "volume"] = 50.0            # volume resumes with zero trailing mean
    f = build_features(d, resolution_seconds=300)
    assert np.isnan(f.loc[36, "rvol_20"])
    assert not np.isinf(f[["rvol_20", "signed_ret_times_rvol"]].to_numpy(float)).any()


# --- D8 ------------------------------------------------------------------------------

def test_window_spanning_missing_candle_is_nan_and_recovers():
    d = _candles(120, seed=2)
    d = d.drop(index=[50]).reset_index(drop=True)          # missing candle between row 49|50
    f = build_features(d, resolution_seconds=300)
    assert np.isnan(f.loc[50, "ret_1"]) and np.isnan(f.loc[50, "log_ret_1"])
    assert np.isfinite(f.loc[51, "ret_1"])
    assert np.isnan(f.loc[50 + 4, "mom_5"]) and np.isfinite(f.loc[50 + 5, "mom_5"])
    assert np.isnan(f.loc[50 + 19, "mom_20"]) and np.isfinite(f.loc[50 + 20, "mom_20"])
    assert np.isfinite(f.loc[50, "body_ratio"])             # bar-local features untouched


# --- zero range / zero volume candle shape -------------------------------------------

def test_zero_range_candle_has_finite_zero_shape_ratios():
    d = _candles(40, seed=5)
    for c in ("open", "high", "low", "close"):
        d.loc[30, c] = 100.0
    f = build_features(d, resolution_seconds=300)
    for c in ("body_ratio", "upper_wick_ratio", "lower_wick_ratio", "hl_range_pct"):
        assert f.loc[30, c] == 0.0


# --- Causality -----------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(4))
def test_quant_prefix_equivalence_and_future_perturbation(seed):
    d = _candles(500, seed=seed)
    full = build_features(d, resolution_seconds=300)
    for cut in (50, 137, 300, 499):
        pre = build_features(d.iloc[:cut].copy(), resolution_seconds=300)
        pd.testing.assert_frame_equal(full.iloc[:cut].reset_index(drop=True), pre, check_exact=False,
                                      rtol=1e-12, atol=1e-12)
    p = d.copy()
    p.loc[300:, ["open", "high", "low", "close"]] *= 7.0
    p.loc[300:, "volume"] = 0.0
    fp = build_features(p, resolution_seconds=300)
    pd.testing.assert_frame_equal(full.iloc[:300], fp.iloc[:300], check_exact=False, rtol=1e-12, atol=1e-12)


def test_available_at_is_bar_close_and_close_time_matches():
    d = _candles(30)
    f = build_features(d, resolution_seconds=300)
    assert ((f["available_at"] - f["event_time"]) == 300).all()
    assert (f["close_time"].astype("int64") // 10**9 == f["available_at"]).all()


# --- MTF alignment: brute force ------------------------------------------------------

def test_mtf_alignment_matches_bruteforce_and_never_uses_open_higher_bar():
    base_c = _candles(2000, step=300, seed=8)
    hi_c = base_c.groupby(base_c["time"] // 3600 * 3600).agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum")).reset_index().rename(columns={"index": "time"})
    hi_c = hi_c.rename(columns={hi_c.columns[0]: "time"})
    fb = build_features(base_c, resolution_seconds=300)
    fh = build_features(hi_c, resolution_seconds=3600)
    al = align_mtf(fb, higher={"1h": fh}, higher_tf_seconds={"1h": 3600})
    hs = fh["available_at"].to_numpy()
    checked = 0
    for i in range(len(al)):
        ts = al.loc[i, "available_at"]
        j = np.searchsorted(hs, ts, side="right") - 1
        if j < 0:
            assert np.isnan(al.loc[i, "ret_1__1h"])
            continue
        assert hs[j] <= ts                       # never a bar that has not closed
        assert al.loc[i, "available_at__1h"] == hs[j]
        exp = fh.loc[j, "mom_5"]
        got = al.loc[i, "mom_5__1h"]
        assert (np.isnan(exp) and np.isnan(got)) or exp == got
        checked += 1
    assert checked > 1500


def test_mtf_staleness_cap_nulls_old_values():
    base = build_features(_candles(100, step=300, seed=1), resolution_seconds=300)
    hi = build_features(_candles(30, step=3600, seed=2, t0=1_700_000_000 - 40 * 3600), resolution_seconds=3600)
    al = align_mtf(base, higher={"1h": hi}, higher_tf_seconds={"1h": 3600})
    stale = (al["available_at"] - al["available_at__1h"]) > 3 * 3600
    assert stale.any() and al.loc[stale, "mom_5__1h"].isna().all()


def test_mtf_future_higher_tf_perturbation_does_not_change_past_rows():
    base = build_features(_candles(600, step=300, seed=1), resolution_seconds=300)
    hc = _candles(60, step=3600, seed=2, t0=1_700_000_000 - 3600)
    hp = hc.copy()
    hp.loc[30:, ["open", "high", "low", "close"]] *= 9
    a = align_mtf(base, higher={"1h": build_features(hc, resolution_seconds=3600)}, higher_tf_seconds={"1h": 3600})
    b = align_mtf(base, higher={"1h": build_features(hp, resolution_seconds=3600)}, higher_tf_seconds={"1h": 3600})
    cutoff = int(hc.loc[29, "time"]) + 3600
    m = a["available_at"] <= cutoff
    pd.testing.assert_frame_equal(a[m].reset_index(drop=True), b[m].reset_index(drop=True))


# --- On-disk dataset integrity --------------------------------------------------------

_FEAT = sorted((REPO / "data/features").glob("*/*.parquet"))


@pytest.mark.skipif(not _FEAT, reason="no feature datasets on disk")
@pytest.mark.parametrize("path", _FEAT, ids=lambda p: f"{p.parent.name}-{p.stem}")
def test_generated_dataset_schema_order_and_finiteness(path):
    d = pd.read_parquet(path)
    expect = ["event_time", "available_at", "close_time", *feature_columns(), *STRUCTURAL_FEATURE_COLUMNS]
    assert list(d.columns) == expect and len(d.columns) == 39
    assert d["available_at"].is_monotonic_increasing and not d["available_at"].duplicated().any()
    num = d.select_dtypes("number").to_numpy(float)
    assert not np.isinf(num).any(), "infinite values present"
    step = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}[path.stem]
    assert ((d["available_at"] - d["event_time"]) == step).all()


# --- Input validation hardening (26D/26E independent audit) ---------------------------


def test_build_features_rejects_nan_and_inf_inputs():
    d = _candles(40, seed=11)
    bad_nan = d.copy()
    bad_nan.loc[10, "close"] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        build_features(bad_nan, resolution_seconds=300)

    bad_inf = d.copy()
    bad_inf.loc[10, "high"] = np.inf
    with pytest.raises(ValueError, match="non-finite"):
        build_features(bad_inf, resolution_seconds=300)


def test_volume_mean_20_definition_documents_prior_window_exclusion():
    desc = FEATURE_DEFINITIONS["volume_mean_20"].description.lower()
    assert "prior 20" in desc and "excluding t" in desc
