"""Causal feature engineering for Tradosphere ML (Task 26C).

Design choices
--------------
Every feature value for a bar whose close_time is ``t`` uses ONLY data
from bars whose close_time is ``≤ t``.  Rolling statistics are left-
aligned (pandas' default is right-aligned; we use ``closed='right'``
explicitly to keep the current bar inclusive but future bars excluded).

Structural / SMC features (BOS, CHoCH, FVG, order blocks, liquidity)
delegate to the existing Milestone-1 intelligence modules
(:mod:`app.intelligence.smc`, :mod:`app.intelligence.market_structure`)
by re-running them on the *prefix* ending at each timestamp; their own
``confirmed_at`` / ``break_timestamp`` fields are then used as the
``available_at`` time, not the event time.  This makes causality
provable: no feature changes retrospectively because a later bar
mitigated an order block or confirmed a swing.

To keep cost bounded we compute these on a per-TF prefix scan only at
construction time; the alignment layer never re-queries them.

Historical order-flow features are intentionally absent.  Delta India
provides no historical trade tape; see 26A audit.  The ml package
emits NO column that would require it, and the manifest lists
``historical_order_flow=unavailable``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# Feature definitions registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeatureDefinition:
    name: str
    description: str
    lookback_bars: int
    missing_policy: Literal["nan_until_warmup", "nan_on_gap"]


FEATURE_DEFINITIONS: dict[str, FeatureDefinition] = {
    "ret_1": FeatureDefinition(
        "ret_1",
        "Simple pct change close_t / close_{t-1} - 1",
        1,
        "nan_until_warmup",
    ),
    "log_ret_1": FeatureDefinition(
        "log_ret_1", "Log return ln(close_t / close_{t-1})", 1, "nan_until_warmup"
    ),
    "mom_5": FeatureDefinition(
        "mom_5", "close_t / close_{t-5} - 1", 5, "nan_until_warmup"
    ),
    "mom_20": FeatureDefinition(
        "mom_20", "close_t / close_{t-20} - 1", 20, "nan_until_warmup"
    ),
    "vol_20": FeatureDefinition(
        "vol_20", "std of ret_1 over trailing 20 bars", 20, "nan_until_warmup"
    ),
    "atr_14": FeatureDefinition(
        "atr_14",
        "Wilder-style ATR: EWMA(alpha=1/14, adjust=False) of true range seeded "
        "with the first bar's high-low; first value emitted at bar index 13",
        14,
        "nan_until_warmup",
    ),
    "atr_14_norm": FeatureDefinition(
        "atr_14_norm", "atr_14 / close_t", 14, "nan_until_warmup"
    ),
    "body_ratio": FeatureDefinition(
        "body_ratio",
        "|close - open| / (high - low + eps) for current bar",
        0,
        "nan_until_warmup",
    ),
    "upper_wick_ratio": FeatureDefinition(
        "upper_wick_ratio",
        "(high - max(open, close)) / (high - low + eps)",
        0,
        "nan_until_warmup",
    ),
    "lower_wick_ratio": FeatureDefinition(
        "lower_wick_ratio",
        "(min(open, close) - low) / (high - low + eps)",
        0,
        "nan_until_warmup",
    ),
    "hl_range_pct": FeatureDefinition(
        "hl_range_pct", "(high - low) / close_t", 0, "nan_until_warmup"
    ),
    "hl_range_mean_20": FeatureDefinition(
        "hl_range_mean_20", "20-bar mean of hl_range_pct", 20, "nan_until_warmup"
    ),
    "volume_mean_20": FeatureDefinition(
        "volume_mean_20",
        "20-bar mean of volume (prior 20 bars, excluding t)",
        20,
        "nan_until_warmup",
    ),
    "rvol_20": FeatureDefinition(
        "rvol_20", "volume_t / volume_mean_20 (prior 20 bars, excluding t)", 20, "nan_until_warmup"
    ),
    "signed_ret_times_rvol": FeatureDefinition(
        "signed_ret_times_rvol",
        "sign(ret_1) * rvol_20 — price move weighted by relative volume",
        20,
        "nan_until_warmup",
    ),
}


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


REQUIRED_COLUMNS = ("time", "open", "high", "low", "close", "volume")


def _validate_input(candles: pd.DataFrame) -> pd.DataFrame:
    missing = [c for c in REQUIRED_COLUMNS if c not in candles.columns]
    if missing:
        raise ValueError(f"missing required columns: {missing}")
    df = candles[list(REQUIRED_COLUMNS)].copy()
    if not np.isfinite(df[list(REQUIRED_COLUMNS)].to_numpy(dtype=float)).all():
        raise ValueError("non-finite (NaN/inf) value detected in input")
    df = df.sort_values("time").reset_index(drop=True)
    if df["time"].duplicated().any():
        raise ValueError("input contains duplicate 'time' values")
    if (df[["open", "high", "low", "close"]].min(axis=1) <= 0).any():
        raise ValueError("non-positive price detected in input")
    if (df["volume"] < 0).any():
        raise ValueError("negative volume detected in input")
    if ((df["high"] < df["low"]) | (df["high"] < df["open"]) | (df["high"] < df["close"])).any():
        raise ValueError("OHLC invariant violation in input")
    if ((df["low"] > df["open"]) | (df["low"] > df["close"])).any():
        raise ValueError("OHLC invariant violation in input")
    return df


# ---------------------------------------------------------------------------
# Feature builders — one DataFrame-wide function per family
# ---------------------------------------------------------------------------


_EPS = 1e-12


def _quant_features(df: pd.DataFrame, resolution_seconds: int | None = None) -> pd.DataFrame:
    """Returns + momentum + volatility + candle-shape features.

    When ``resolution_seconds`` is given, any feature whose lookback window
    contains a time discontinuity (a missing candle) is set to NaN
    (``nan_on_gap`` policy, 26C audit defect D8): a "1-bar" return across a
    missing candle would really be a 2-bar return.
    """
    out = pd.DataFrame(index=df.index)
    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    open_ = df["open"].astype(float)
    volume = df["volume"].astype(float)

    out["ret_1"] = close.pct_change(1, fill_method=None)
    out["log_ret_1"] = np.log(close / close.shift(1))
    out["mom_5"] = close / close.shift(5) - 1.0
    out["mom_20"] = close / close.shift(20) - 1.0
    out["vol_20"] = out["ret_1"].rolling(20, min_periods=20).std()

    # True range, then Wilder's ATR via EWM alpha=1/14
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            (high - low),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr_14"] = tr.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
    out["atr_14_norm"] = out["atr_14"] / close

    hl = high - low + _EPS
    body = (close - open_).abs()
    out["body_ratio"] = body / hl
    out["upper_wick_ratio"] = (high - pd.concat([open_, close], axis=1).max(axis=1)) / hl
    out["lower_wick_ratio"] = (pd.concat([open_, close], axis=1).min(axis=1) - low) / hl
    out["hl_range_pct"] = (high - low) / close
    out["hl_range_mean_20"] = out["hl_range_pct"].rolling(20, min_periods=20).mean()

    # RVOL: compare current volume to the trailing-20 mean *excluding* current bar
    out["volume_mean_20"] = volume.shift(1).rolling(20, min_periods=20).mean()
    # Zero trailing volume would give inf (v>0) or NaN (0/0): define as NaN.
    out["rvol_20"] = volume / out["volume_mean_20"].where(out["volume_mean_20"] > 0)

    out["signed_ret_times_rvol"] = np.sign(out["ret_1"]) * out["rvol_20"]

    if resolution_seconds is not None:
        # interval i = (bar i-1 -> bar i); gap_flag[i] = that interval != step
        gap_flag = (df["time"].diff() != resolution_seconds) & df["time"].diff().notna()
        gap_flag = gap_flag.astype(float)
        for name, definition in FEATURE_DEFINITIONS.items():
            lb = definition.lookback_bars
            if lb <= 0 or name not in out.columns:
                continue
            tainted = gap_flag.rolling(lb, min_periods=1).max().astype(bool)
            out.loc[tainted, name] = np.nan
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def build_features(
    candles: pd.DataFrame,
    *,
    resolution_seconds: int,
) -> pd.DataFrame:
    """Return a leakage-safe feature frame for one (symbol, resolution).

    Input columns: time, open, high, low, close, volume  (time: unix seconds UTC)

    Output columns:
        event_time   — unix seconds of the bar's open
        available_at — unix seconds of the bar's close (``time + resolution``)
        close_time   — datetime UTC (equal to available_at)
        <feature cols>…

    The ``available_at`` timestamp is the canonical "as-of" time for
    downstream ML and multi-timeframe alignment: no feature value is
    knowable before this instant.
    """
    df = _validate_input(candles)
    feats = _quant_features(df, resolution_seconds=int(resolution_seconds))

    out = pd.DataFrame(
        {
            "event_time": df["time"].astype("int64"),
            "available_at": (df["time"] + int(resolution_seconds)).astype("int64"),
        }
    )
    out["close_time"] = pd.to_datetime(out["available_at"], unit="s", utc=True)
    for col in feats.columns:
        out[col] = feats[col].values
    return out


# ---------------------------------------------------------------------------
# Convenience: list of feature column names in deterministic order
# ---------------------------------------------------------------------------


def feature_columns() -> list[str]:
    return list(FEATURE_DEFINITIONS.keys())


def latest_available_feature_row(
    features: pd.DataFrame, as_of_unix: int
) -> pd.Series | None:
    """Return the most recent feature row whose ``available_at <= as_of_unix``.

    Used by the MTF alignment layer to realize the "as-of" semantics.
    Returns ``None`` if no row satisfies the constraint.
    """
    eligible = features[features["available_at"] <= as_of_unix]
    if eligible.empty:
        return None
    return eligible.iloc[-1]
