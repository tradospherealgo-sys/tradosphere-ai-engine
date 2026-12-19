"""Comprehensive unit, adversarial, causality, leakage, and differential tests
for Task 26F causal ML label generation (``app.ml.labeling``).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.ml.labeling import (
    DEFAULT_COST_ROUND_TRIP,
    LABEL_OUTPUT_COLUMNS,
    LABEL_SPEC_VERSION,
    LabelConfig,
    build_label_datasets,
    build_walk_forward_splits,
    generate_labels,
    sensitivity_configs_for_timeframe,
)
from tests.ml_label_reference import Spec, label_row

STEP = 900  # 15m
SIG = 0.01  # default test volatility anchor: TP=+2%, SL=-1%
FLAT = (100.0, 100.2, 99.8, 100.0)


def _frames(rows, *, t0: int = 1_700_000_000, step: int = STEP, atr=SIG, vol20=SIG):
    a = np.asarray(rows, dtype=float)
    n = len(a)
    t = t0 + np.arange(n, dtype=np.int64) * step
    candles = pd.DataFrame(
        {
            "time": t,
            "open": a[:, 0],
            "high": a[:, 1],
            "low": a[:, 2],
            "close": a[:, 3],
            "volume": np.full(n, 10.0),
        }
    )
    atr_arr = np.full(n, atr, dtype=float) if np.isscalar(atr) else np.asarray(atr, dtype=float)
    vol_arr = np.full(n, vol20, dtype=float) if np.isscalar(vol20) else np.asarray(vol20, dtype=float)
    features = pd.DataFrame(
        {
            "event_time": t,
            "available_at": t + step,
            "atr_14_norm": atr_arr,
            "vol_20": vol_arr,
        }
    )
    return candles, features


def _run(rows, *, H: int = 3, **kw) -> pd.DataFrame:
    c, f = _frames(rows)
    return generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=H, **kw))


# 1–4. Long/Short TP & SL hits ---------------------------------------------------------


def test_long_tp_and_short_sl_hit():
    df = _run([FLAT, (100, 102.5, 99.5, 102.0), FLAT, FLAT, FLAT])
    r = df.iloc[0]
    assert list(df.columns) == list(LABEL_OUTPUT_COLUMNS)
    assert r["label_status"] == "VALID"
    assert r["label"] == 1
    assert r["long_barrier_outcome"] == "TP"
    assert r["short_barrier_outcome"] == "SL"
    assert r["exit_reason"] == "LONG_TP"
    assert r["gross_return_long"] == pytest.approx(0.02)
    assert r["net_return_long"] == pytest.approx(0.02 - DEFAULT_COST_ROUND_TRIP)
    assert r["gross_return_short"] == pytest.approx(-0.01)
    assert r["net_return_short"] == pytest.approx(-0.01 - DEFAULT_COST_ROUND_TRIP)
    assert r["gross_return"] == pytest.approx(0.02)
    assert r["net_return"] == pytest.approx(0.02 - DEFAULT_COST_ROUND_TRIP)
    assert r["specification_version"] == LABEL_SPEC_VERSION


def test_short_tp_and_long_sl_hit():
    df = _run([FLAT, (100, 100.5, 97.5, 98.0), FLAT, FLAT, FLAT])
    r = df.iloc[0]
    assert r["label_status"] == "VALID"
    assert r["label"] == -1
    assert r["long_barrier_outcome"] == "SL"
    assert r["short_barrier_outcome"] == "TP"
    assert r["exit_reason"] == "SHORT_TP"
    assert r["gross_return_short"] == pytest.approx(0.02)
    assert r["net_return_short"] == pytest.approx(0.02 - DEFAULT_COST_ROUND_TRIP)


# 5. Timeout / MH ----------------------------------------------------------------------


def test_no_barrier_hit_before_horizon_is_neutral_timeout():
    df = _run([FLAT] * 6, H=3)
    r = df.iloc[0]
    assert r["label_status"] == "VALID"
    assert r["label"] == 0
    assert r["long_barrier_outcome"] == "MH"
    assert r["short_barrier_outcome"] == "MH"
    assert r["exit_reason"] == "TIMEOUT_MH"
    assert pd.isna(r["gross_return"]) and pd.isna(r["net_return"])


# 6. Same-candle TP/SL collision -------------------------------------------------------


def test_same_candle_collision_conservative_and_close_sign():
    rows = [FLAT, (100.0, 103.0, 98.0, 102.5), FLAT, FLAT, FLAT]
    r_cons = _run(rows, ambiguity_rule="conservative").iloc[0]
    assert r_cons["label"] == 0
    assert r_cons["long_barrier_outcome"] == "SL_AMBIGUOUS"
    assert r_cons["short_barrier_outcome"] == "SL_AMBIGUOUS"
    assert r_cons["exit_reason"] == "AMBIGUOUS_SL"

    r_cs = _run(rows, ambiguity_rule="close_sign").iloc[0]
    assert r_cs["label"] == 1
    assert r_cs["long_barrier_outcome"] == "TP"
    assert r_cs["short_barrier_outcome"] == "SL"


# 7–8. Gap through TP and SL -----------------------------------------------------------


def test_gap_through_tp_credits_barrier_only():
    rows = [FLAT, (100, 100.5, 99.5, 100), (103, 104, 90, 95), FLAT, FLAT]
    r = _run(rows).iloc[0]
    assert r["label"] == 1
    assert r["long_barrier_outcome"] == "TP"
    assert r["long_exit_price"] == pytest.approx(102.0)
    assert r["short_barrier_outcome"] == "SL"
    assert r["short_exit_price"] == pytest.approx(103.0)


def test_gap_through_sl_fills_at_worse_open():
    rows = [FLAT, (100, 100.5, 99.9, 100), (97, 98, 96, 97), FLAT, FLAT]
    r = _run(rows).iloc[0]
    assert r["long_barrier_outcome"] == "SL"
    assert r["long_exit_price"] == pytest.approx(97.0)
    assert r["net_return_long"] == pytest.approx(97.0 / 100.0 - 1.0 - DEFAULT_COST_ROUND_TRIP)


# 9–11. Invalid gap, tail horizon, missing sigma ---------------------------------------


def test_invalid_gap_inside_horizon_and_missing_entry_bar():
    c, f = _frames([FLAT] * 8)
    c_gap = c.drop(index=2).reset_index(drop=True)
    f_gap = f.drop(index=2).reset_index(drop=True)
    out = generate_labels(c_gap, f_gap, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=4))
    assert out.iloc[0]["label_status"] == "INVALID_GAP_IN_HORIZON"
    assert pd.isna(out.iloc[0]["label"])

    c_ent = c.drop(index=1).reset_index(drop=True)
    f_ent = f.drop(index=1).reset_index(drop=True)
    out_e = generate_labels(c_ent, f_ent, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=3))
    assert out_e.iloc[0]["label_status"] == "INVALID_ENTRY_BAR_MISSING"
    assert pd.isna(out_e.iloc[0]["label"])


def test_insufficient_tail_horizon_is_invalid_never_neutral():
    df = _run([FLAT] * 10, H=3)
    assert (df.iloc[:7]["label_status"] == "VALID").all()
    assert (df.iloc[7:]["label_status"] == "INVALID_PARTIAL_HORIZON").all()
    assert df.iloc[7:]["label"].isna().all()


def test_missing_volatility_anchor_falls_back_to_vol20_then_invalid():
    c, f = _frames([FLAT] * 6, atr=[np.nan, np.nan, SIG, SIG, SIG, SIG], vol20=[SIG, np.nan, SIG, SIG, SIG, SIG])
    out = generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=3))
    assert out.iloc[0]["label_status"] == "VALID"
    assert out.iloc[0]["volatility_source"] == "vol_20"
    assert out.iloc[1]["label_status"] == "INVALID_SIGMA"
    assert out.iloc[1]["volatility_source"] == "unavailable"
    assert pd.isna(out.iloc[1]["label"])
    assert out.iloc[2]["volatility_source"] == "atr_14_norm"


# 12–14. Non-finite, duplicate, out-of-order candles -----------------------------------


def test_rejects_non_finite_duplicate_and_out_of_order_candles():
    c, f = _frames([FLAT] * 6)
    c_nan = c.copy()
    c_nan.loc[1, "close"] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        generate_labels(c_nan, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=3))

    c_dup = c.copy()
    c_dup.loc[2, "time"] = c_dup.loc[1, "time"]
    with pytest.raises(ValueError, match="duplicate"):
        generate_labels(c_dup, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=3))

    c_ooo = c.iloc[[0, 2, 1, 3, 4, 5]].reset_index(drop=True)
    with pytest.raises(ValueError, match="sorted ascending"):
        generate_labels(c_ooo, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=3))


# 15–16. Conflict both TP + cost guard -------------------------------------------------


def test_long_short_both_tp_conflict_resolves_to_neutral_flagged():
    rows = [FLAT, (100, 100.6, 99.99, 100.5), (100.5, 100.6, 99.4, 99.5), FLAT, FLAT]
    r = _run(rows, H=3, k_tp=0.5, k_sl=2.0, min_tp_cost_multiple=0.0).iloc[0]
    assert bool(r["conflict_both_tp"]) is True
    assert r["label"] == 0
    assert r["exit_reason"] == "BOTH_TP_CONFLICT"


def test_cost_guard_marks_sub_cost_tp_invalid_never_neutral():
    c, f = _frames([FLAT] * 6, atr=0.0004, vol20=0.0004)  # 2*0.0004 = 0.0008 < 0.0012
    out = generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=3))
    assert out.iloc[0]["label_status"] == "INVALID_TP_BELOW_COST"
    assert pd.isna(out.iloc[0]["label"])


# 17–19. Entry timing, exit timestamp, t1 ----------------------------------------------


def test_entry_exit_and_t1_timing_semantics():
    rows = [(100, 200, 1, 100), (103, 103.5, 102.5, 103.0), (103.0, 105.5, 102.8, 105.2), FLAT, FLAT]
    c, f = _frames(rows, t0=1_700_000_000, step=STEP)
    out = generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=3))
    r = out.iloc[0]
    assert r["entry_time"] == 1_700_000_000 + STEP
    assert r["entry_price"] == pytest.approx(103.0)
    assert r["long_exit_offset"] == 2
    assert r["long_exit_time"] == 1_700_000_000 + 3 * STEP
    assert r["t1"] == max(r["entry_time"] + STEP, r["long_exit_time"], r["short_exit_time"])
    assert r["t1"] == r["exit_time"]
    assert r["t1"] > r["available_at"]


# 20–21. Walk-forward purge & embargo --------------------------------------------------


def test_walk_forward_purges_overlaps_and_respects_embargo():
    rows = [FLAT] * 120
    df = _run(rows, H=4)
    splits_h = build_walk_forward_splits(df, timeframe="15m", horizon_bars=4, n_folds=4, min_train_frac=0.6, test_frac=0.1, embargo_bars=4)
    splits_2h = build_walk_forward_splits(df, timeframe="15m", horizon_bars=4, n_folds=4, min_train_frac=0.6, test_frac=0.1, embargo_bars=8)
    assert len(splits_h["folds"]) == 4
    assert splits_h["shuffled"] is False
    for f1, f2 in zip(splits_h["folds"], splits_2h["folds"]):
        assert f1["train_max_t1"] < f1["validation_first_available_at"]
        assert f1["post_test_embargo_count"] == 0
        assert f2["train_count"] < f1["train_count"]  # 2H embargo removes more rows than H

    with pytest.raises(ValueError, match="infeasible"):
        build_walk_forward_splits(df, timeframe="15m", horizon_bars=4, n_folds=5, min_train_frac=0.6, test_frac=0.1)


# 22–24. Determinism, future perturbation, prefix equivalence --------------------------


def test_deterministic_repeat_and_differential_against_oracle():
    rng = np.random.default_rng(7)
    n = 150
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, n)))
    rows = np.column_stack([open_, high, low, close])
    c, f = _frames(rows, atr=0.01, vol20=0.01)
    cfg = LabelConfig(horizon_bars=12)
    out1 = generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=cfg)
    out2 = generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=cfg)
    pd.testing.assert_frame_equal(out1, out2, check_exact=True)

    # Differential check against tests/ml_label_reference.py on every single row!
    spec = Spec(horizon=12, step=STEP)
    t = c["time"].to_numpy(np.int64)
    o, h, l, cl = open_, high, low, close
    s = np.full(n, 0.01)
    for i in range(n):
        ref = label_row(t, o, h, l, cl, s, i, spec)
        got = out1.iloc[i]
        if not ref.valid:
            assert got["label_status"] == ref.reason
            assert pd.isna(got["label"])
        else:
            assert got["label_status"] == "VALID"
            assert int(got["label"]) == ref.cls
            assert int(got["t1"]) == ref.t1
            assert got["net_return_long"] == pytest.approx(ref.net_return_long)
            assert got["net_return_short"] == pytest.approx(ref.net_return_short)


def test_future_perturbation_and_prefix_equivalence_beyond_horizon():
    rng = np.random.default_rng(11)
    n = 80
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.009, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * 1.004
    low = np.minimum(open_, close) * 0.996
    c, f = _frames(np.column_stack([open_, high, low, close]), atr=0.01, vol20=0.01)
    H = 8
    cfg = LabelConfig(horizon_bars=H)
    full = generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=cfg)

    # Perturb strictly after t+H for t <= 25 (index 34+).
    c_pert = c.copy()
    c_pert.loc[34:, ["open", "high", "low", "close"]] *= 4.0
    pert = generate_labels(c_pert, f, symbol="BTCUSD", timeframe="15m", config=cfg)
    pd.testing.assert_frame_equal(full.iloc[:26], pert.iloc[:26], check_exact=True)

    # Prefix equivalence: truncate at index 40 (bars 0..39) -> rows 0..31 identical.
    pre = generate_labels(c.iloc[:40].copy(), f.iloc[:40].copy(), symbol="BTCUSD", timeframe="15m", config=cfg)
    pd.testing.assert_frame_equal(full.iloc[:32], pre.iloc[:32], check_exact=True)


# 25. Sensitivity configuration integrity & end-to-end builder -------------------------


def test_sensitivity_configs_and_parkinson_anchor_integrity():
    cfgs_15 = sensitivity_configs_for_timeframe("15m")
    cfgs_1h = sensitivity_configs_for_timeframe("1h")
    assert len(cfgs_15) == 10 and len(cfgs_1h) == 10
    names = {n for n, _ in cfgs_15}
    assert {"default_baseline", "barrier_1p5_0p75", "barrier_3p0_1p5", "vol_only_vol20", "vol_parkinson_20", "horizon_short", "horizon_long", "cost_6bps", "cost_25bps", "ambiguity_close_sign"} == names
    for _, cfg in cfgs_15 + cfgs_1h:
        cfg.validate()

    # Parkinson volatility anchor works causally with expected warmup NaNs.
    c, f = _frames([FLAT] * 35)
    c["high"] = 101.0
    c["low"] = 99.0
    out = generate_labels(c, f, symbol="BTCUSD", timeframe="15m", config=LabelConfig(horizon_bars=5, vol_anchor="parkinson_20"))
    assert (out.iloc[:19]["label_status"] == "INVALID_SIGMA").all()
    assert out.iloc[19]["volatility_source"] == "parkinson_20"
    assert out.iloc[19]["label_status"] == "VALID"


def test_build_label_datasets_end_to_end_and_deterministic_hash(tmp_path):
    from app.ml.features import build_features
    from app.ml.structural import build_structural_features

    rng = np.random.default_rng(19)
    n = 120
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.008, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, n)))
    candles = pd.DataFrame(
        {
            "time": 1_700_000_000 + np.arange(n, dtype=np.int64) * 3600,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": np.abs(rng.normal(100, 10, n)) + 1.0,
        }
    )
    feat = build_features(candles, resolution_seconds=3600).merge(
        build_structural_features(candles, symbol="BTCUSD", resolution="1h").drop(columns=["event_time", "close_time"]),
        on="available_at",
        how="left",
    )
    cr = tmp_path / "candles" / "BTCUSD"
    fr = tmp_path / "features" / "BTCUSD"
    cr.mkdir(parents=True)
    fr.mkdir(parents=True)
    candles.to_parquet(cr / "1h.parquet", index=False)
    feat.to_parquet(fr / "1h.parquet", index=False)

    m1 = build_label_datasets(
        candles_root=tmp_path / "candles",
        features_root=tmp_path / "features",
        labels_root=tmp_path / "labels1",
        symbols=("BTCUSD",),
        timeframes=("1h",),
        run_sensitivity=False,
    )
    m2 = build_label_datasets(
        candles_root=tmp_path / "candles",
        features_root=tmp_path / "features",
        labels_root=tmp_path / "labels2",
        symbols=("BTCUSD",),
        timeframes=("1h",),
        run_sensitivity=False,
    )
    assert m1["canonical_content_sha256"] == m2["canonical_content_sha256"]
    assert m1["production_datasets"][0]["output_sha256"] == m2["production_datasets"][0]["output_sha256"]
