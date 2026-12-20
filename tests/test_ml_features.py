"""Causality + leakage regression tests for app.ml (Task 26C §9 + §12).

These are the critical tests the spec called out:
  * Truncation test
  * Future-perturbation test
  * Higher-timeframe (no incomplete HTF) test
  * Gap handling test
  * Chronological ordering test
  * Missing-order-flow: no historical order-flow column exists
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.ml.alignment import align_mtf
from app.ml.dataset import build_dataset
from app.ml.features import FEATURE_DEFINITIONS, build_features, feature_columns


# ---------------------------------------------------------------------------
# Deterministic synthetic candle series
# ---------------------------------------------------------------------------


def _mk_candles(n: int, *, step: int = 300, seed: int = 0, start: int = 1_700_000_000) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.005, n)))
    high = close * (1 + np.abs(rng.normal(0, 0.003, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.003, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum.reduce([high, open_, close])
    low = np.minimum.reduce([low, open_, close])
    volume = np.abs(rng.normal(100, 20, n))
    return pd.DataFrame(
        {
            "time": start + np.arange(n) * step,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


# ---------------------------------------------------------------------------
# §9.1 Truncation test
# ---------------------------------------------------------------------------


def test_truncation_future_candles_cannot_change_earlier_feature_values():
    full = _mk_candles(100)
    truncated = full.iloc[:60].copy()
    f_full = build_features(full, resolution_seconds=300)
    f_trunc = build_features(truncated, resolution_seconds=300)
    for col in feature_columns():
        # Compare rows 20..59 (post-warmup, inside the truncated range).
        a = f_full.iloc[20:60][col].reset_index(drop=True)
        b = f_trunc.iloc[20:60][col].reset_index(drop=True)
        pd.testing.assert_series_equal(
            a, b, check_names=False, rtol=1e-12, atol=1e-12,
            check_exact=False,
        )


# ---------------------------------------------------------------------------
# §9.2 Future-perturbation test
# ---------------------------------------------------------------------------


def test_future_perturbation_cannot_change_earlier_feature_values():
    base = _mk_candles(100)
    perturbed = base.copy()
    # Replace the last 20 bars with garbage.
    perturbed.loc[80:, ["open", "high", "low", "close"]] *= 2.5
    perturbed.loc[80:, "volume"] *= 10
    f_base = build_features(base, resolution_seconds=300)
    f_pert = build_features(perturbed, resolution_seconds=300)
    for col in feature_columns():
        a = f_base.iloc[20:80][col].reset_index(drop=True)
        b = f_pert.iloc[20:80][col].reset_index(drop=True)
        pd.testing.assert_series_equal(
            a, b, check_names=False, rtol=1e-12, atol=1e-12,
        )


# ---------------------------------------------------------------------------
# §9.8 Chronological ordering
# ---------------------------------------------------------------------------


def test_output_is_chronologically_sorted_and_available_at_strictly_follows_event_time():
    f = build_features(_mk_candles(50), resolution_seconds=300)
    assert f["available_at"].is_monotonic_increasing
    assert (f["available_at"] > f["event_time"]).all()
    # available_at == event_time + resolution
    assert ((f["available_at"] - f["event_time"]) == 300).all()


# ---------------------------------------------------------------------------
# §9.5 Multi-timeframe: no incomplete HTF value
# ---------------------------------------------------------------------------


def test_mtf_asof_never_attaches_an_open_higher_tf_bar():
    """A base row at close_time t must NOT see a higher-TF row whose
    available_at > t.  Hand-build frames with known timestamps."""
    base = pd.DataFrame(
        {
            "event_time":  [0, 300, 600, 900],
            "available_at": [300, 600, 900, 1200],
            "close_time": pd.to_datetime([300, 600, 900, 1200], unit="s", utc=True),
            "x": [1.0, 2.0, 3.0, 4.0],
        }
    )
    # Higher-TF 15m bars closing at 900 and 1800.
    higher = pd.DataFrame(
        {
            "event_time":  [0, 900],
            "available_at": [900, 1800],
            "close_time": pd.to_datetime([900, 1800], unit="s", utc=True),
            "h": [10.0, 20.0],
        }
    )
    merged = align_mtf(base, higher={"15m": higher}, higher_tf_seconds={"15m": 900})
    # At base.available_at=300 or 600: no HTF row has closed yet → NaN.
    assert pd.isna(merged.loc[0, "h__15m"])
    assert pd.isna(merged.loc[1, "h__15m"])
    # At base.available_at=900: HTF bar that closed AT 900 is allowed (<=).
    assert merged.loc[2, "h__15m"] == 10.0
    # At base.available_at=1200: still only the 900-closing HTF bar; the
    # 1800-closing one is still open.
    assert merged.loc[3, "h__15m"] == 10.0


def test_mtf_asof_respects_staleness_cap():
    base = pd.DataFrame(
        {
            "event_time":  [0, 300, 10000],
            "available_at": [300, 600, 10300],
            "close_time": pd.to_datetime([300, 600, 10300], unit="s", utc=True),
            "x": [1.0, 2.0, 3.0],
        }
    )
    higher = pd.DataFrame(
        {
            "event_time":  [0],
            "available_at": [600],
            "close_time": pd.to_datetime([600], unit="s", utc=True),
            "h": [10.0],
        }
    )
    merged = align_mtf(
        base,
        higher={"15m": higher},
        higher_tf_seconds={"15m": 900},
        staleness_multiplier=3,
    )
    # First row before HTF closes: NaN.
    assert pd.isna(merged.loc[0, "h__15m"])
    # Second row: HTF just closed — value flows through.
    assert merged.loc[1, "h__15m"] == 10.0
    # Third row: HTF is ~9400s old, limit is 3*900=2700s → nulled.
    assert pd.isna(merged.loc[2, "h__15m"])


# ---------------------------------------------------------------------------
# §9.6 Gap handling
# ---------------------------------------------------------------------------


def test_gap_handling_does_not_fabricate_bars():
    candles = _mk_candles(40)
    # Punch out bars 20..24 (a 5-bar gap).
    gapped = candles.drop(index=range(20, 25)).reset_index(drop=True)
    f = build_features(gapped, resolution_seconds=300)
    # Row count equals the gapped input, not the full input.
    assert len(f) == 35
    # No row has event_time inside the deleted window.
    missing_window = set(candles.loc[20:24, "time"])
    assert not (set(f["event_time"]) & missing_window)


# ---------------------------------------------------------------------------
# No historical order-flow column
# ---------------------------------------------------------------------------


def test_no_historical_order_flow_column_is_emitted():
    f = build_features(_mk_candles(30), resolution_seconds=300)
    forbidden = {"cvd", "delta", "buy_volume", "sell_volume", "book_imbalance", "absorption"}
    assert not (forbidden & set(f.columns)), f"unexpected OF column: {forbidden & set(f.columns)}"


# ---------------------------------------------------------------------------
# Numerical correctness of core features (deterministic ground truth)
# ---------------------------------------------------------------------------


def test_ret_1_matches_pct_change():
    candles = _mk_candles(10)
    f = build_features(candles, resolution_seconds=300)
    expected = candles["close"].pct_change(1).values
    np.testing.assert_allclose(f["ret_1"].values[1:], expected[1:], rtol=0, atol=1e-15)
    assert np.isnan(f["ret_1"].iloc[0])


def test_rvol_uses_prior_window_not_current_bar():
    """RVOL at row i = volume[i] / mean(volume[i-20..i-1]).
    If the window included the current bar, feeding a 10x volume spike
    at i would change the baseline — test proves it does not."""
    candles = _mk_candles(60)
    f_base = build_features(candles, resolution_seconds=300)
    spiked = candles.copy()
    spiked.loc[40, "volume"] *= 50
    f_spike = build_features(spiked, resolution_seconds=300)
    # The volume_mean_20 at row 40 must be identical — it's built from rows 20..39.
    assert f_base.loc[40, "volume_mean_20"] == f_spike.loc[40, "volume_mean_20"]
    # But RVOL at row 40 reflects the spike (numerator changed).
    assert f_spike.loc[40, "rvol_20"] > f_base.loc[40, "rvol_20"] * 10


# ---------------------------------------------------------------------------
# Dataset generation: manifest + atomic parquet
# ---------------------------------------------------------------------------


def test_build_dataset_writes_parquet_and_manifest(tmp_path):
    cand_root = tmp_path / "candles"
    (cand_root / "BTCUSD").mkdir(parents=True)
    _mk_candles(400).to_parquet(cand_root / "BTCUSD" / "5m.parquet", index=False)
    feats_root = tmp_path / "features"
    manifest = build_dataset(
        candles_root=cand_root,
        features_root=feats_root,
        symbols=["BTCUSD"],
        resolutions=["5m"],
    )
    assert (feats_root / "BTCUSD" / "5m.parquet").exists()
    assert (feats_root / "manifest.json").exists()
    assert manifest["historical_order_flow"] == "unavailable"
    d = manifest["datasets"][0]
    assert d["symbol"] == "BTCUSD"
    assert d["row_count"] > 0
    assert d["warmup_rows_dropped"] >= 0
    assert d["input_sha256"]
    assert d["output_sha256"]
    # Raw input bytes untouched.
    before = (cand_root / "BTCUSD" / "5m.parquet").read_bytes()
    _ = build_dataset(
        candles_root=cand_root, features_root=feats_root,
        symbols=["BTCUSD"], resolutions=["5m"],
    )
    after = (cand_root / "BTCUSD" / "5m.parquet").read_bytes()
    assert before == after, "raw candle parquet MUST NOT change during feature build"


def test_feature_definitions_registry_matches_output_columns():
    f = build_features(_mk_candles(30), resolution_seconds=300)
    for name in FEATURE_DEFINITIONS:
        assert name in f.columns, f"{name} missing from output"
    # Deterministic column order
    assert feature_columns() == list(FEATURE_DEFINITIONS.keys())
