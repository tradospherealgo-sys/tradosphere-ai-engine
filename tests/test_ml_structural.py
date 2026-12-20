"""Causality tests for app.ml.structural (Task 26D).

These exercise the full SMC engine path, not mocked expected values.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.ml.structural import (
    STRUCTURAL_FEATURE_COLUMNS,
    build_structural_features,
)


# ---------------------------------------------------------------------------
# Deterministic market fixture: enough bars for SMC to see swings + FVGs
# ---------------------------------------------------------------------------


def _market(n: int = 300, seed: int = 7, *, step: int = 300) -> pd.DataFrame:
    """Random-walk candles with wiggle wide enough that the SMC engine
    will produce events."""
    rng = np.random.default_rng(seed)
    r = rng.normal(0, 0.006, n)
    close = 100 * np.exp(np.cumsum(r))
    high = close * (1 + np.abs(rng.normal(0, 0.004, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.004, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum.reduce([high, open_, close])
    low = np.minimum.reduce([low, open_, close])
    volume = np.abs(rng.normal(100, 20, n))
    return pd.DataFrame(
        {
            "time": 1_700_000_000 + np.arange(n) * step,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


def test_structural_output_has_all_declared_columns():
    f = build_structural_features(_market(200), symbol="X", resolution="5m")
    for col in STRUCTURAL_FEATURE_COLUMNS:
        assert col in f.columns, f"missing structural column: {col}"


def test_output_is_chronological_and_available_at_follows_close():
    f = build_structural_features(_market(200), symbol="X", resolution="5m")
    assert f["available_at"].is_monotonic_increasing
    assert ((f["available_at"] - f["event_time"]) == 300).all()


# ---------------------------------------------------------------------------
# §7.7 Truncation stability — the key causality proof for structural
# ---------------------------------------------------------------------------


# 26D audit: the sweep columns are now INCLUDED.  The earlier exclusion
# masked a real defect (detector scanned only the last 50 bars of the
# series; see tests/test_liquidity_sweep_causality.py).
_PREFIX_STABLE_COLS = list(STRUCTURAL_FEATURE_COLUMNS)


def test_adding_future_candles_does_not_change_earlier_structural_rows():
    full = _market(400)
    truncated = full.iloc[:250].copy()
    f_full = build_structural_features(full, symbol="X", resolution="5m")
    f_trunc = build_structural_features(truncated, symbol="X", resolution="5m")
    for col in _PREFIX_STABLE_COLS:
        a = f_full.iloc[50:250][col].reset_index(drop=True)
        b = f_trunc.iloc[50:250][col].reset_index(drop=True)
        pd.testing.assert_series_equal(a, b, check_names=False, check_exact=False,
                                       rtol=1e-12, atol=1e-12)


# ---------------------------------------------------------------------------
# §7.8 Future perturbation — mutate tail, prefix must be identical
# ---------------------------------------------------------------------------


def test_future_perturbation_cannot_alter_past_structural_state():
    base = _market(400)
    perturbed = base.copy()
    # Slam the tail with wild moves (would create new OBs / FVGs / sweeps
    # in the future if we had access to them).
    perturbed.loc[300:, ["open", "high", "low", "close"]] *= 3.0
    perturbed.loc[300:, "volume"] *= 50
    f_base = build_structural_features(base, symbol="X", resolution="5m")
    f_pert = build_structural_features(perturbed, symbol="X", resolution="5m")
    for col in STRUCTURAL_FEATURE_COLUMNS:
        a = f_base.iloc[50:300][col].reset_index(drop=True)
        b = f_pert.iloc[50:300][col].reset_index(drop=True)
        pd.testing.assert_series_equal(a, b, check_names=False, rtol=1e-12, atol=1e-12)


# ---------------------------------------------------------------------------
# §7.1/7.3: a swing / FVG / BOS cannot appear before its confirmation
# ---------------------------------------------------------------------------


def test_no_structural_event_is_visible_before_its_confirmation_time():
    """Every bar whose row shows a non-null ``bars_since_last_bos`` must
    have its own close_time after at least one BOS confirmation."""
    f = build_structural_features(_market(400, seed=3), symbol="X", resolution="5m")
    # For every row where bars_since_last_bos is finite, the value must be >= 0.
    bslb = f["bars_since_last_bos"].dropna()
    assert (bslb >= 0).all()
    # Same for CHoCH, swings, sweeps.
    for col in (
        "bars_since_last_choch",
        "bars_since_last_liquidity_sweep",
    ):
        s = f[col].dropna()
        assert (s >= 0).all()


def test_swing_features_appear_only_after_confirmation():
    """A swing requires right-side bars to confirm; the first few rows
    of the dataset must have no visible swing yet."""
    f = build_structural_features(_market(400, seed=5), symbol="X", resolution="5m")
    # The very first bar cannot have any confirmed swing visible.
    assert pd.isna(f.loc[0, "last_swing_high_price"])
    assert pd.isna(f.loc[0, "last_swing_low_price"])


# ---------------------------------------------------------------------------
# §7.5/7.6: mitigation / invalidation never rewrites historical state
# ---------------------------------------------------------------------------


def test_mitigation_in_the_future_does_not_change_past_active_counts():
    """If bar T has active_bull_ob_count = k, then introducing candles
    AFTER T that mitigate one of those OBs must not reduce k.
    """
    full = _market(400, seed=11)
    prefix = full.iloc[:250].copy()
    f_prefix = build_structural_features(prefix, symbol="X", resolution="5m")
    f_full = build_structural_features(full, symbol="X", resolution="5m")
    for col in ("active_bull_ob_count", "active_bear_ob_count",
                "active_bull_fvg_count", "active_bear_fvg_count"):
        for i in range(60, 240):  # look safely inside the prefix
            assert f_prefix.loc[i, col] == f_full.loc[i, col], (
                f"future mitigation changed {col} at row {i}: "
                f"prefix={f_prefix.loc[i, col]} full={f_full.loc[i, col]}"
            )


# ---------------------------------------------------------------------------
# §7.12 Missing candles don't fabricate structural continuity
# ---------------------------------------------------------------------------


def test_gap_in_candle_stream_does_not_fabricate_events():
    base = _market(300, seed=1)
    gapped = base.drop(index=range(100, 110)).reset_index(drop=True)
    f = build_structural_features(gapped, symbol="X", resolution="5m")
    assert len(f) == len(gapped)
    # No event_time in the deleted window.
    missing = set(base.loc[100:109, "time"])
    assert not (set(f["event_time"]) & missing)


# ---------------------------------------------------------------------------
# Direction sign convention
# ---------------------------------------------------------------------------


def test_structural_trend_is_in_minus1_zero_plus1():
    f = build_structural_features(_market(300, seed=2), symbol="X", resolution="5m")
    assert set(f["structural_trend"].unique()).issubset({-1.0, 0.0, 1.0})
    assert set(f["last_liquidity_sweep_direction"].unique()).issubset({-1.0, 0.0, 1.0})


# ---------------------------------------------------------------------------
# Distance features are sensible when a zone is present
# ---------------------------------------------------------------------------


def test_nearest_ob_dist_is_small_relative_to_price():
    """When the pipeline reports a nearest OB, the distance_pct must be
    a finite number with magnitude < 100% (i.e. mid vs close is not insane)."""
    f = build_structural_features(_market(400, seed=17), symbol="X", resolution="5m")
    for col in ("nearest_bull_ob_dist_pct", "nearest_bear_ob_dist_pct",
                "nearest_bull_fvg_dist_pct", "nearest_bear_fvg_dist_pct"):
        s = f[col].dropna()
        if len(s):
            assert (s.abs() < 1.0).all(), f"{col} out of sane range"
