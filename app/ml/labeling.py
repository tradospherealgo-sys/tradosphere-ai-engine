"""Causal triple-barrier ML label generation pipeline (Task 26F).

Implements the approved, amended Task 26E specification documented in
``docs/ml/26E_LABEL_DESIGN.md`` (Amendments A1-A7) and matches the
differential oracle in ``tests/ml_label_reference.py``.

No model training, no live API calls, no frontend/API wiring, and no
modification of historical candle or feature Parquet files.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Sequence

import numpy as np
import pandas as pd

from app.ml.dataset import RESOLUTION_SECONDS
from app.ml.eligibility import evaluate_training_eligibility

logger = logging.getLogger(__name__)

LABEL_SPEC_VERSION = "26e.1.0"
LABEL_PIPELINE_VERSION = "26f.1.0"

PHASE1_SYMBOLS: tuple[str, ...] = ("BTCUSD", "ETHUSD")
PHASE1_TIMEFRAMES: tuple[str, ...] = ("15m", "1h")
PHASE1_MEDIUM_HORIZONS: dict[str, int] = {
    "15m": 24,  # 6 h
    "1h": 24,   # 24 h
}
ALL_DESIGN_HORIZONS: dict[str, dict[str, int]] = {
    "15m": {"H_S": 8, "H_M": 24, "H_L": 96},
    "1h": {"H_S": 6, "H_M": 24, "H_L": 72},
}

DEFAULT_COST_ROUND_TRIP = 0.0012  # 0.05% taker * 2 + 1 bp slippage * 2
DEFAULT_TAKER_FEE_PER_SIDE = 0.0005
DEFAULT_SLIPPAGE_PER_SIDE = 0.0001
DEFAULT_K_TP = 2.0
DEFAULT_K_SL = 1.0
DEFAULT_MIN_TP_COST_MULTIPLE = 1.0

VolAnchorMode = Literal["atr_with_vol20_fallback", "vol_20", "parkinson_20"]
AmbiguityRule = Literal["conservative", "close_sign"]

LABEL_OUTPUT_COLUMNS: tuple[str, ...] = (
    "symbol",
    "timeframe",
    "timestamp",
    "available_at",
    "horizon",
    "entry_time",
    "entry_price",
    "label",
    "long_barrier_outcome",
    "short_barrier_outcome",
    "long_exit_offset",
    "short_exit_offset",
    "long_exit_time",
    "short_exit_time",
    "long_exit_price",
    "short_exit_price",
    "exit_time",
    "exit_price",
    "exit_reason",
    "gross_return_long",
    "gross_return_short",
    "net_return_long",
    "net_return_short",
    "gross_return",
    "estimated_cost",
    "net_return",
    "volatility_anchor",
    "volatility_source",
    "tp_multiplier",
    "sl_multiplier",
    "t1",
    "conflict_both_tp",
    "label_status",
    "specification_version",
)


@dataclass(frozen=True)
class LabelConfig:
    """Immutable configuration for a single triple-barrier labeling run."""

    horizon_bars: int
    k_tp: float = DEFAULT_K_TP
    k_sl: float = DEFAULT_K_SL
    cost_round_trip: float = DEFAULT_COST_ROUND_TRIP
    taker_fee_per_side: float = DEFAULT_TAKER_FEE_PER_SIDE
    slippage_per_side: float = DEFAULT_SLIPPAGE_PER_SIDE
    min_tp_cost_multiple: float = DEFAULT_MIN_TP_COST_MULTIPLE
    vol_anchor: VolAnchorMode = "atr_with_vol20_fallback"
    ambiguity_rule: AmbiguityRule = "conservative"
    parkinson_window: int = 20

    def validate(self) -> None:
        if self.horizon_bars < 1:
            raise ValueError(f"horizon_bars must be >= 1 (got {self.horizon_bars})")
        if not np.isfinite(self.k_tp) or self.k_tp <= 0:
            raise ValueError(f"k_tp must be finite and > 0 (got {self.k_tp})")
        if not np.isfinite(self.k_sl) or self.k_sl <= 0:
            raise ValueError(f"k_sl must be finite and > 0 (got {self.k_sl})")
        if not np.isfinite(self.cost_round_trip) or self.cost_round_trip < 0:
            raise ValueError(f"cost_round_trip must be finite and >= 0 (got {self.cost_round_trip})")
        if not np.isfinite(self.min_tp_cost_multiple) or self.min_tp_cost_multiple < 0:
            raise ValueError(f"min_tp_cost_multiple must be finite and >= 0 (got {self.min_tp_cost_multiple})")
        if self.vol_anchor not in ("atr_with_vol20_fallback", "vol_20", "parkinson_20"):
            raise ValueError(f"unsupported vol_anchor: {self.vol_anchor!r}")
        if self.ambiguity_rule not in ("conservative", "close_sign"):
            raise ValueError(f"unsupported ambiguity_rule: {self.ambiguity_rule!r}")
        if self.parkinson_window < 2:
            raise ValueError(f"parkinson_window must be >= 2 (got {self.parkinson_window})")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_json_canonical(payload: dict) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _validate_candles(candles: pd.DataFrame, step: int) -> None:
    req = ("time", "open", "high", "low", "close", "volume")
    missing = [c for c in req if c not in candles.columns]
    if missing:
        raise ValueError(f"candles missing required columns: {missing}")
    if candles.empty:
        raise ValueError("candles frame is empty")
    raw = candles[list(req)].to_numpy(dtype=float)
    if not np.isfinite(raw).all():
        raise ValueError("non-finite (NaN/inf) value detected in candles")
    t = candles["time"].to_numpy(dtype=np.int64)
    if np.any(np.diff(t) == 0) or pd.Series(t).duplicated().any():
        raise ValueError("duplicate timestamps detected in candles")
    if not np.all(np.diff(t) > 0):
        raise ValueError("candles must be strictly sorted ascending by 'time'")
    ohlc = candles[["open", "high", "low", "close"]].to_numpy(dtype=float)
    if (ohlc <= 0).any():
        raise ValueError("non-positive OHLC price detected in candles")
    if (candles["volume"].to_numpy(dtype=float) < 0).any():
        raise ValueError("negative volume detected in candles")
    h, l, o, c = (candles[k].to_numpy(dtype=float) for k in ("high", "low", "open", "close"))
    if np.any((h < l) | (h < o) | (h < c) | (l > o) | (l > c)):
        raise ValueError("OHLC invariant violation detected in candles")
    if step <= 0:
        raise ValueError(f"step must be > 0 (got {step})")


def _compute_parkinson_vol(
    time_arr: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    *,
    step: int,
    window: int,
) -> np.ndarray:
    """Strictly causal Parkinson high-low volatility over trailing ``window`` bars."""
    log_hl_sq = np.log(high / low) ** 2
    s = pd.Series(log_hl_sq)
    denom = 4.0 * math.log(2.0)
    park = np.sqrt(s.rolling(window, min_periods=window).mean() / denom).to_numpy(dtype=float)
    # Apply nan_on_gap across window intervals.
    gap = np.zeros(len(time_arr), dtype=float)
    gap[1:] = (np.diff(time_arr) != step).astype(float)
    tainted = pd.Series(gap).rolling(window, min_periods=1).max().to_numpy(dtype=bool)
    park[tainted] = np.nan
    return park


def _resolve_volatility_anchor(
    time_arr: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    features: pd.DataFrame,
    *,
    step: int,
    config: LabelConfig,
) -> tuple[np.ndarray, list[str]]:
    n = len(time_arr)
    if config.vol_anchor == "parkinson_20":
        sigma = _compute_parkinson_vol(
            time_arr, high, low, step=step, window=config.parkinson_window
        )
        sources = ["parkinson_20" if (np.isfinite(x) and x > 0) else "unavailable" for x in sigma]
        return sigma, sources

    if "vol_20" not in features.columns:
        raise ValueError("features frame missing required column 'vol_20'")
    vol20 = features["vol_20"].to_numpy(dtype=float)

    if config.vol_anchor == "vol_20":
        sigma = np.where(np.isfinite(vol20) & (vol20 > 0), vol20, np.nan)
        sources = ["vol_20" if np.isfinite(x) else "unavailable" for x in sigma]
        return sigma, sources

    if "atr_14_norm" not in features.columns:
        raise ValueError("features frame missing required column 'atr_14_norm'")
    atr = features["atr_14_norm"].to_numpy(dtype=float)
    sigma = np.full(n, np.nan, dtype=float)
    sources: list[str] = []
    for i in range(n):
        if np.isfinite(atr[i]) and atr[i] > 0:
            sigma[i] = atr[i]
            sources.append("atr_14_norm")
        elif np.isfinite(vol20[i]) and vol20[i] > 0:
            sigma[i] = vol20[i]
            sources.append("vol_20")
        else:
            sources.append("unavailable")
    return sigma, sources


def _simulate_side(
    direction: int,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    entry: float,
    sigma: float,
    t: int,
    config: LabelConfig,
) -> tuple[str, int, float]:
    """Simulate a single long (+1) or short (-1) triple-barrier trade on t+1..t+H."""
    tp = entry * (1.0 + direction * config.k_tp * sigma)
    sl = entry * (1.0 - direction * config.k_sl * sigma)

    for off in range(1, config.horizon_bars + 1):
        b = t + off
        if direction == 1:
            tp_touch = h[b] >= tp
            sl_touch = l[b] <= sl
            open_tp = o[b] >= tp
            open_sl = o[b] <= sl
        else:
            tp_touch = l[b] <= tp
            sl_touch = h[b] >= sl
            open_tp = o[b] <= tp
            open_sl = o[b] >= sl

        if open_tp:
            return "TP", off, float(tp)
        if open_sl:
            return "SL", off, float(o[b])
        if tp_touch and sl_touch:
            if config.ambiguity_rule == "conservative":
                return "SL_AMBIGUOUS", off, float(sl)
            # Heuristic sensitivity only (NOT default): bar close >= open assumes UP first.
            up_first = c[b] >= o[b]
            if direction == 1:
                return ("TP", off, float(tp)) if up_first else ("SL", off, float(sl))
            return ("SL", off, float(sl)) if up_first else ("TP", off, float(tp))
        if sl_touch:
            return "SL", off, float(sl)
        if tp_touch:
            return "TP", off, float(tp)

    return "MH", config.horizon_bars, float(c[t + config.horizon_bars])


def _exit_reason_from_outcomes(
    long_kind: str, short_kind: str, *, conflict_both_tp: bool
) -> str:
    if conflict_both_tp:
        return "BOTH_TP_CONFLICT"
    if long_kind == "TP" and short_kind != "TP":
        return "LONG_TP"
    if short_kind == "TP" and long_kind != "TP":
        return "SHORT_TP"
    if "SL_AMBIGUOUS" in (long_kind, short_kind):
        return "AMBIGUOUS_SL"
    if long_kind == "SL" and short_kind == "SL":
        return "BOTH_SL"
    if long_kind == "MH" and short_kind == "MH":
        return "TIMEOUT_MH"
    return "SL_AND_MH"


def generate_labels(
    candles: pd.DataFrame,
    features: pd.DataFrame,
    *,
    symbol: str,
    timeframe: str,
    config: LabelConfig,
) -> pd.DataFrame:
    """Generate causal triple-barrier labels for one ``(symbol, timeframe)``.

    Input invariants:
    * ``candles`` must be strictly ascending, duplicate-free, finite, valid OHLCV.
    * ``features`` must have identical row alignment on ``event_time`` == ``candles['time']``
      and ``available_at`` == ``candles['time'] + step``.

    Every input row yields one output row preserving stable row identity.
    Invalid rows carry ``label = pd.NA`` and an explicit ``INVALID_*`` status —
    never silently coerced to ``NEUTRAL`` (0).
    """
    if timeframe not in RESOLUTION_SECONDS:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    config.validate()
    step = RESOLUTION_SECONDS[timeframe]
    _validate_candles(candles, step)

    for col in ("event_time", "available_at"):
        if col not in features.columns:
            raise ValueError(f"features missing required column {col!r}")
    if len(features) != len(candles):
        raise ValueError(
            f"row count mismatch between candles ({len(candles)}) and features ({len(features)})"
        )

    time_arr = candles["time"].to_numpy(dtype=np.int64)
    ev_arr = features["event_time"].to_numpy(dtype=np.int64)
    av_arr = features["available_at"].to_numpy(dtype=np.int64)
    if not np.array_equal(time_arr, ev_arr):
        raise ValueError("candles.time and features.event_time are not aligned")
    if not np.array_equal(time_arr + step, av_arr):
        raise ValueError("features.available_at does not equal event_time + step")

    o = candles["open"].to_numpy(dtype=float)
    h = candles["high"].to_numpy(dtype=float)
    l = candles["low"].to_numpy(dtype=float)
    c = candles["close"].to_numpy(dtype=float)
    n = len(time_arr)

    sigma_arr, vol_sources = _resolve_volatility_anchor(
        time_arr, h, l, features, step=step, config=config
    )

    # Precompute contiguous-step flags: gap_before[i] is True iff time[i]-time[i-1] != step.
    step_ok = np.diff(time_arr) == step
    H = config.horizon_bars
    cost = float(config.cost_round_trip)

    rows: list[dict[str, object]] = []
    for t in range(n):
        ts = int(time_arr[t])
        av = int(av_arr[t])
        sig = float(sigma_arr[t])
        vsrc = vol_sources[t]

        invalid_reason = ""
        if not np.isfinite(sig) or sig <= 0.0:
            invalid_reason = "INVALID_SIGMA"
        elif t + 1 >= n:
            invalid_reason = "INVALID_PARTIAL_HORIZON"
        elif time_arr[t + 1] != ts + step:
            invalid_reason = "INVALID_ENTRY_BAR_MISSING"
        elif t + H >= n:
            invalid_reason = "INVALID_PARTIAL_HORIZON"
        elif not bool(step_ok[t : t + H].all()):
            invalid_reason = "INVALID_GAP_IN_HORIZON"
        elif config.k_tp * sig <= config.min_tp_cost_multiple * cost:
            invalid_reason = "INVALID_TP_BELOW_COST"

        if invalid_reason:
            rows.append(
                {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "timestamp": ts,
                    "available_at": av,
                    "horizon": H,
                    "entry_time": pd.NA,
                    "entry_price": np.nan,
                    "label": pd.NA,
                    "long_barrier_outcome": "INVALID",
                    "short_barrier_outcome": "INVALID",
                    "long_exit_offset": pd.NA,
                    "short_exit_offset": pd.NA,
                    "long_exit_time": pd.NA,
                    "short_exit_time": pd.NA,
                    "long_exit_price": np.nan,
                    "short_exit_price": np.nan,
                    "exit_time": pd.NA,
                    "exit_price": np.nan,
                    "exit_reason": invalid_reason,
                    "gross_return_long": np.nan,
                    "gross_return_short": np.nan,
                    "net_return_long": np.nan,
                    "net_return_short": np.nan,
                    "gross_return": np.nan,
                    "estimated_cost": cost,
                    "net_return": np.nan,
                    "volatility_anchor": sig if np.isfinite(sig) else np.nan,
                    "volatility_source": vsrc,
                    "tp_multiplier": float(config.k_tp),
                    "sl_multiplier": float(config.k_sl),
                    "t1": pd.NA,
                    "conflict_both_tp": False,
                    "label_status": invalid_reason,
                    "specification_version": LABEL_SPEC_VERSION,
                }
            )
            continue

        entry = float(o[t + 1])
        entry_time = int(time_arr[t + 1])
        l_kind, l_off, l_px = _simulate_side(+1, o, h, l, c, entry, sig, t, config)
        s_kind, s_off, s_px = _simulate_side(-1, o, h, l, c, entry, sig, t, config)

        conflict = l_kind == "TP" and s_kind == "TP"
        if l_kind == "TP" and s_kind != "TP":
            cls = 1
        elif s_kind == "TP" and l_kind != "TP":
            cls = -1
        else:
            cls = 0

        entry_close = entry_time + step
        l_close = int(time_arr[t + l_off]) + step
        s_close = int(time_arr[t + s_off]) + step
        t1 = max(entry_close, l_close, s_close)

        gross_l = (l_px - entry) / entry
        gross_s = (entry - s_px) / entry
        net_l = gross_l - cost
        net_s = gross_s - cost

        if cls == 1:
            exit_px, gross_r, net_r = l_px, gross_l, net_l
        elif cls == -1:
            exit_px, gross_r, net_r = s_px, gross_s, net_s
        else:
            exit_px, gross_r, net_r = np.nan, np.nan, np.nan

        rows.append(
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "timestamp": ts,
                "available_at": av,
                "horizon": H,
                "entry_time": entry_time,
                "entry_price": entry,
                "label": cls,
                "long_barrier_outcome": l_kind,
                "short_barrier_outcome": s_kind,
                "long_exit_offset": l_off,
                "short_exit_offset": s_off,
                "long_exit_time": l_close,
                "short_exit_time": s_close,
                "long_exit_price": l_px,
                "short_exit_price": s_px,
                "exit_time": t1,
                "exit_price": exit_px,
                "exit_reason": _exit_reason_from_outcomes(
                    l_kind, s_kind, conflict_both_tp=conflict
                ),
                "gross_return_long": gross_l,
                "gross_return_short": gross_s,
                "net_return_long": net_l,
                "net_return_short": net_s,
                "gross_return": gross_r,
                "estimated_cost": cost,
                "net_return": net_r,
                "volatility_anchor": sig,
                "volatility_source": vsrc,
                "tp_multiplier": float(config.k_tp),
                "sl_multiplier": float(config.k_sl),
                "t1": t1,
                "conflict_both_tp": conflict,
                "label_status": "VALID",
                "specification_version": LABEL_SPEC_VERSION,
            }
        )

    df = pd.DataFrame(rows, columns=list(LABEL_OUTPUT_COLUMNS))
    # Canonical deterministic dtypes
    df["symbol"] = df["symbol"].astype("string")
    df["timeframe"] = df["timeframe"].astype("string")
    df["timestamp"] = df["timestamp"].astype("int64")
    df["available_at"] = df["available_at"].astype("int64")
    df["horizon"] = df["horizon"].astype("int32")
    df["entry_time"] = df["entry_time"].astype("Int64")
    df["label"] = df["label"].astype("Int8")
    df["long_barrier_outcome"] = df["long_barrier_outcome"].astype("string")
    df["short_barrier_outcome"] = df["short_barrier_outcome"].astype("string")
    df["long_exit_offset"] = df["long_exit_offset"].astype("Int32")
    df["short_exit_offset"] = df["short_exit_offset"].astype("Int32")
    df["long_exit_time"] = df["long_exit_time"].astype("Int64")
    df["short_exit_time"] = df["short_exit_time"].astype("Int64")
    df["exit_time"] = df["exit_time"].astype("Int64")
    df["exit_reason"] = df["exit_reason"].astype("string")
    df["volatility_source"] = df["volatility_source"].astype("string")
    df["t1"] = df["t1"].astype("Int64")
    df["conflict_both_tp"] = df["conflict_both_tp"].astype("bool")
    df["label_status"] = df["label_status"].astype("string")
    df["specification_version"] = df["specification_version"].astype("string")
    return df


# ---------------------------------------------------------------------------
# Purged expanding-window walk-forward CV metadata
# ---------------------------------------------------------------------------


def build_walk_forward_splits(
    labels_df: pd.DataFrame,
    *,
    timeframe: str,
    horizon_bars: int,
    n_folds: int = 4,
    min_train_frac: float = 0.60,
    test_frac: float = 0.10,
    embargo_bars: int | None = None,
) -> dict:
    """Build leakage-safe expanding-window walk-forward split metadata.

    Operates on valid labeled rows ordered chronologically by ``available_at``:
    * Purge: drop any train row ``i`` whose ``t1[i] >= test_start``.
    * Embargo (pre-test direction in expanding walk-forward): drop any train
      row ``i`` whose ``available_at[i] >= test_start - embargo_seconds``.
      There are no post-test training rows in expanding walk-forward CV, so
      ``post_test_embargo_count`` is always ``0``.
    """
    if timeframe not in RESOLUTION_SECONDS:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    if n_folds < 1:
        raise ValueError(f"n_folds must be >= 1 (got {n_folds})")
    if min_train_frac <= 0 or test_frac <= 0:
        raise ValueError("min_train_frac and test_frac must be > 0")
    if min_train_frac + n_folds * test_frac > 1.0 + 1e-12:
        raise ValueError(
            f"infeasible fold geometry: {min_train_frac}+{n_folds}*{test_frac}="
            f"{min_train_frac + n_folds * test_frac:.4f} > 1.0"
        )

    step = RESOLUTION_SECONDS[timeframe]
    emb_bars = horizon_bars if embargo_bars is None else int(embargo_bars)
    if emb_bars < 0:
        raise ValueError(f"embargo_bars must be >= 0 (got {emb_bars})")
    embargo_seconds = emb_bars * step

    valid = labels_df[labels_df["label_status"] == "VALID"].sort_values("available_at").reset_index(drop=True)
    dt = valid["available_at"].to_numpy(dtype=np.int64)
    t1 = valid["t1"].to_numpy(dtype=np.int64)
    n = len(valid)
    if n < 10:
        raise ValueError(f"insufficient valid labeled rows for splits: {n}")

    folds: list[dict] = []
    for k in range(n_folds):
        a = int(round((min_train_frac + k * test_frac) * n))
        b = int(round((min_train_frac + (k + 1) * test_frac) * n))
        if a <= 0 or b <= a:
            raise ValueError(f"empty fold {k}: [{a}, {b}) for n={n}")
        test_start_ts = int(dt[a])
        test_end_ts = int(dt[b - 1])
        pre_idx = np.arange(0, a)
        purge_mask = t1[pre_idx] >= test_start_ts
        embargo_mask = dt[pre_idx] >= (test_start_ts - embargo_seconds)
        keep_mask = (~purge_mask) & (~embargo_mask)
        train_idx = pre_idx[keep_mask]
        assert len(train_idx) > 0, f"fold {k} left zero training rows after purge/embargo"
        assert (t1[train_idx] < test_start_ts).all()
        assert (dt[train_idx] < test_start_ts - embargo_seconds).all()

        folds.append(
            {
                "fold": k,
                "train_count": int(len(train_idx)),
                "train_first_available_at": int(dt[train_idx[0]]),
                "train_last_available_at": int(dt[train_idx[-1]]),
                "train_max_t1": int(t1[train_idx].max()),
                "purged_count": int(purge_mask.sum()),
                "embargoed_count": int(embargo_mask.sum()),
                "embargo_only_count": int((embargo_mask & (~purge_mask)).sum()),
                "post_test_embargo_count": 0,
                "validation_count": int(b - a),
                "validation_first_available_at": test_start_ts,
                "validation_last_available_at": test_end_ts,
                "purge_boundary_rule": "t1 < validation_first_available_at",
                "embargo_boundary_rule": f"available_at < validation_first_available_at - {embargo_seconds}",
            }
        )

    return {
        "scheme": "expanding_window_purged_walk_forward",
        "timeframe": timeframe,
        "horizon_bars": horizon_bars,
        "n_folds": n_folds,
        "min_train_frac": min_train_frac,
        "test_frac": test_frac,
        "embargo_bars": emb_bars,
        "embargo_seconds": embargo_seconds,
        "valid_sample_count": n,
        "shuffled": False,
        "folds": folds,
    }


# ---------------------------------------------------------------------------
# Summary statistics & sensitivity configs
# ---------------------------------------------------------------------------


def summarize_labels(df: pd.DataFrame, *, cost_round_trip: float) -> dict:
    """Compute exact distribution, collision, gap-through, and cost-impact metrics."""
    total = len(df)
    valid = df[df["label_status"] == "VALID"]
    invalid = df[df["label_status"] != "VALID"]
    n_valid = len(valid)

    status_counts = {str(k): int(v) for k, v in df["label_status"].value_counts().items()}
    reason_counts = {str(k): int(v) for k, v in valid["exit_reason"].value_counts().items()} if n_valid else {}

    n_long = int((valid["label"] == 1).sum())
    n_short = int((valid["label"] == -1).sum())
    n_neutral = int((valid["label"] == 0).sum())
    n_invalid_gap = int((df["label_status"] == "INVALID_GAP_IN_HORIZON").sum())
    n_unresolved_ambig = int((valid["exit_reason"] == "AMBIGUOUS_SL").sum()) if n_valid else 0

    # Gross vs net return diagnostics (positive net vs positive gross on LONG/SHORT)
    dir_rows = valid[valid["label"].isin([1, -1])]
    n_dir = len(dir_rows)
    gross_pos = int((dir_rows["gross_return"] > 0).sum()) if n_dir else 0
    net_pos = int((dir_rows["net_return"] > 0).sum()) if n_dir else 0
    avg_gross_l = float(valid["gross_return_long"].mean()) if n_valid else None
    avg_net_l = float(valid["net_return_long"].mean()) if n_valid else None
    avg_gross_s = float(valid["gross_return_short"].mean()) if n_valid else None
    avg_net_s = float(valid["net_return_short"].mean()) if n_valid else None

    # Average holding duration (bars, using max of long/short offsets = resolution span)
    if n_valid:
        hold_bars = np.maximum(
            valid["long_exit_offset"].to_numpy(dtype=float),
            valid["short_exit_offset"].to_numpy(dtype=float),
        )
        avg_hold_bars = float(np.mean(hold_bars))
        med_sigma = float(valid["volatility_anchor"].median())
        tp_mult = float(valid["tp_multiplier"].iloc[0])
        sl_mult = float(valid["sl_multiplier"].iloc[0])
        tp_dist = tp_mult * med_sigma
        sl_dist = sl_mult * med_sigma
        net_be = float((sl_dist + cost_round_trip) / (tp_dist + sl_dist)) if (tp_dist + sl_dist) > 0 else None
    else:
        avg_hold_bars = med_sigma = tp_dist = sl_dist = net_be = None

    # Gap-through-barrier count (exit price strictly worse than barrier for SL, or open beyond barrier)
    # Count exact collisions (SL_AMBIGUOUS on either side)
    collisions = int(
        ((valid["long_barrier_outcome"] == "SL_AMBIGUOUS") | (valid["short_barrier_outcome"] == "SL_AMBIGUOUS")).sum()
    ) if n_valid else 0

    return {
        "total_observations": total,
        "valid_rows": n_valid,
        "invalid_rows": int(len(invalid)),
        "label_coverage_pct": round(n_valid / total * 100.0, 4) if total else 0.0,
        "long_count": n_long,
        "short_count": n_short,
        "neutral_count": n_neutral,
        "long_pct_of_valid": round(n_long / n_valid * 100.0, 4) if n_valid else 0.0,
        "short_pct_of_valid": round(n_short / n_valid * 100.0, 4) if n_valid else 0.0,
        "neutral_pct_of_valid": round(n_neutral / n_valid * 100.0, 4) if n_valid else 0.0,
        "invalid_gap_count": n_invalid_gap,
        "invalid_gap_pct": round(n_invalid_gap / total * 100.0, 4) if total else 0.0,
        "ambiguous_collision_count": collisions,
        "ambiguous_collision_pct_of_valid": round(collisions / n_valid * 100.0, 4) if n_valid else 0.0,
        "unresolved_ambiguous_neutral_count": n_unresolved_ambig,
        "unresolved_pct_of_valid": round(n_unresolved_ambig / n_valid * 100.0, 4) if n_valid else 0.0,
        "avg_holding_bars": round(avg_hold_bars, 4) if avg_hold_bars is not None else None,
        "estimated_cost_round_trip": cost_round_trip,
        "median_volatility_anchor": round(med_sigma, 6) if med_sigma is not None else None,
        "median_tp_distance": round(tp_dist, 6) if tp_dist is not None else None,
        "median_sl_distance": round(sl_dist, 6) if sl_dist is not None else None,
        "median_tp_over_cost": round(tp_dist / cost_round_trip, 4) if (tp_dist is not None and cost_round_trip > 0) else None,
        "median_sl_over_cost": round(sl_dist / cost_round_trip, 4) if (sl_dist is not None and cost_round_trip > 0) else None,
        "median_net_breakeven_hit_rate": round(net_be, 4) if net_be is not None else None,
        "directional_rows": n_dir,
        "directional_gross_positive": gross_pos,
        "directional_net_positive": net_pos,
        "avg_gross_return_long": round(avg_gross_l, 8) if avg_gross_l is not None else None,
        "avg_net_return_long": round(avg_net_l, 8) if avg_net_l is not None else None,
        "avg_gross_return_short": round(avg_gross_s, 8) if avg_gross_s is not None else None,
        "avg_net_return_short": round(avg_net_s, 8) if avg_net_s is not None else None,
        "class_imbalance_ratio_max_min": (
            round(max(n_long, n_short, n_neutral) / max(1, min(n_long, n_short, n_neutral)), 4)
            if n_valid else None
        ),
        "status_counts": status_counts,
        "exit_reason_counts": reason_counts,
    }


def _count_gap_through_events(
    candles: pd.DataFrame, labels: pd.DataFrame, config: LabelConfig
) -> dict[str, int]:
    """Count how many valid rows experienced an open beyond TP or SL on exit bar."""
    valid = labels[labels["label_status"] == "VALID"]
    o = candles["open"].to_numpy(dtype=float)
    ts_to_idx = {int(t): i for i, t in enumerate(candles["time"].to_numpy(dtype=np.int64))}
    gap_tp = 0
    gap_sl = 0
    for ts, entry, sig, l_off, s_off in zip(
        valid["timestamp"].to_numpy(dtype=np.int64),
        valid["entry_price"].to_numpy(dtype=float),
        valid["volatility_anchor"].to_numpy(dtype=float),
        valid["long_exit_offset"].to_numpy(dtype=int),
        valid["short_exit_offset"].to_numpy(dtype=int),
        strict=True,
    ):
        t = ts_to_idx[int(ts)]
        l_tp = entry * (1.0 + config.k_tp * sig)
        l_sl = entry * (1.0 - config.k_sl * sig)
        s_tp = entry * (1.0 - config.k_tp * sig)
        s_sl = entry * (1.0 + config.k_sl * sig)
        ob_l = o[t + int(l_off)]
        ob_s = o[t + int(s_off)]
        if ob_l >= l_tp or ob_s <= s_tp:
            gap_tp += 1
        if ob_l <= l_sl or ob_s >= s_sl:
            gap_sl += 1
    return {"gap_through_tp_rows": gap_tp, "gap_through_sl_rows": gap_sl}


def sensitivity_configs_for_timeframe(timeframe: str) -> list[tuple[str, LabelConfig]]:
    """Return the six Task 26E §12 sensitivity families (non-default + default baseline)."""
    h_map = ALL_DESIGN_HORIZONS[timeframe]
    hm = h_map["H_M"]
    return [
        # Baseline (H_M, 2.0/1.0, atr_with_vol20_fallback, 12 bps, conservative)
        ("default_baseline", LabelConfig(horizon_bars=hm)),
        # 1. Barrier multipliers
        ("barrier_1p5_0p75", LabelConfig(horizon_bars=hm, k_tp=1.5, k_sl=0.75)),
        ("barrier_3p0_1p5", LabelConfig(horizon_bars=hm, k_tp=3.0, k_sl=1.5)),
        # 2. Volatility anchors
        ("vol_only_vol20", LabelConfig(horizon_bars=hm, vol_anchor="vol_20")),
        ("vol_parkinson_20", LabelConfig(horizon_bars=hm, vol_anchor="parkinson_20")),
        # 3. Horizon lengths
        ("horizon_short", LabelConfig(horizon_bars=h_map["H_S"])),
        ("horizon_long", LabelConfig(horizon_bars=h_map["H_L"])),
        # 4. Cost models
        ("cost_6bps", LabelConfig(horizon_bars=hm, cost_round_trip=0.0006, taker_fee_per_side=0.0002, slippage_per_side=0.0001)),
        ("cost_25bps", LabelConfig(horizon_bars=hm, cost_round_trip=0.0025, taker_fee_per_side=0.0010, slippage_per_side=0.00025)),
        # 5. Same-bar ambiguity rule
        ("ambiguity_close_sign", LabelConfig(horizon_bars=hm, ambiguity_rule="close_sign")),
    ]


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)
    return _sha256_file(path)


def _atomic_write_json(payload: dict, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(path)
    return _sha256_file(path)


def build_label_datasets(
    *,
    candles_root: Path,
    features_root: Path,
    labels_root: Path,
    symbols: Sequence[str] = PHASE1_SYMBOLS,
    timeframes: Sequence[str] = PHASE1_TIMEFRAMES,
    run_sensitivity: bool = True,
) -> dict:
    """Orchestrate Phase 1 label generation, splits, sensitivity, and manifests.

    * Never mutates ``candles_root`` or ``features_root``.
    * Writes atomically under ``labels_root/{production,sensitivity,splits}/``.
    * Emits ``manifest.json`` and ``coverage_report.json``.
    """
    candles_root = Path(candles_root)
    features_root = Path(features_root)
    labels_root = Path(labels_root)
    labels_root.mkdir(parents=True, exist_ok=True)

    production_entries: list[dict] = []
    coverage_entries: list[dict] = []
    split_entries: list[dict] = []
    sensitivity_entries: list[dict] = []

    for sym in symbols:
        for tf in timeframes:
            if tf not in PHASE1_MEDIUM_HORIZONS:
                raise ValueError(f"timeframe {tf!r} not in Phase 1 horizon table")
            step = RESOLUTION_SECONDS[tf]
            cp = candles_root / sym / f"{tf}.parquet"
            fp = features_root / sym / f"{tf}.parquet"
            if not cp.exists():
                raise FileNotFoundError(f"missing candle parquet: {cp}")
            if not fp.exists():
                raise FileNotFoundError(f"missing feature parquet: {fp}")

            c_sha = _sha256_file(cp)
            f_sha = _sha256_file(fp)
            candles = pd.read_parquet(cp)
            features = pd.read_parquet(fp)

            elig = evaluate_training_eligibility(
                features, resolution_seconds=step, symbol=sym, resolution=tf
            )
            hm = PHASE1_MEDIUM_HORIZONS[tf]
            cfg = LabelConfig(horizon_bars=hm)
            logger.info("generating Phase 1 labels symbol=%s tf=%s H=%d", sym, tf, hm)
            labels_df = generate_labels(candles, features, symbol=sym, timeframe=tf, config=cfg)
            assert not labels_df["timestamp"].duplicated().any()
            assert not np.isinf(labels_df.select_dtypes("floating").to_numpy(dtype=float)).any()

            out_path = labels_root / "production" / sym / tf / f"H_{hm}_tp{cfg.k_tp}_sl{cfg.k_sl}.parquet"
            out_sha = _atomic_write_parquet(labels_df, out_path)
            stats = summarize_labels(labels_df, cost_round_trip=cfg.cost_round_trip)
            gap_through = _count_gap_through_events(candles, labels_df, cfg)
            stats.update(gap_through)

            # Joined eligibility (valid label AND eligible feature vector)
            joined_ok = int((elig.eligible_mask.to_numpy() & (labels_df["label_status"] == "VALID").to_numpy()).sum())

            production_entries.append(
                {
                    "symbol": sym,
                    "timeframe": tf,
                    "horizon_name": "H_M",
                    "horizon_bars": hm,
                    "config": asdict(cfg),
                    "source_candle_path": str(cp),
                    "source_candle_sha256": c_sha,
                    "source_feature_path": str(fp),
                    "source_feature_sha256": f_sha,
                    "output_path": str(out_path),
                    "output_sha256": out_sha,
                    "feature_eligible_rows": elig.eligible_rows,
                    "joined_eligible_and_valid_label_rows": joined_ok,
                    "summary": stats,
                }
            )
            coverage_entries.append(
                {
                    "symbol": sym,
                    "timeframe": tf,
                    "total_rows": stats["total_observations"],
                    "valid_labels": stats["valid_rows"],
                    "invalid_labels": stats["invalid_rows"],
                    "label_coverage_pct": stats["label_coverage_pct"],
                    "feature_eligible_rows": elig.eligible_rows,
                    "joined_eligible_and_valid_label_rows": joined_ok,
                    "status_counts": stats["status_counts"],
                }
            )

            # Walk-forward splits: default embargo=H and sensitivity embargo=2H.
            for emb_tag, emb_bars in (("embargo_1H", hm), ("embargo_2H", 2 * hm)):
                split = build_walk_forward_splits(
                    labels_df,
                    timeframe=tf,
                    horizon_bars=hm,
                    n_folds=4,
                    min_train_frac=0.60,
                    test_frac=0.10,
                    embargo_bars=emb_bars,
                )
                split_path = labels_root / "splits" / f"{sym}_{tf}_H{hm}_{emb_tag}.json"
                split_sha = _atomic_write_json(split, split_path)
                split_entries.append(
                    {
                        "symbol": sym,
                        "timeframe": tf,
                        "tag": emb_tag,
                        "embargo_bars": emb_bars,
                        "path": str(split_path),
                        "sha256": split_sha,
                        "folds_count": split["n_folds"],
                        "valid_sample_count": split["valid_sample_count"],
                    }
                )

            if run_sensitivity:
                for name, scfg in sensitivity_configs_for_timeframe(tf):
                    sdf = generate_labels(candles, features, symbol=sym, timeframe=tf, config=scfg)
                    spath = (
                        labels_root / "sensitivity" / sym / tf
                        / f"{name}_H{scfg.horizon_bars}.parquet"
                    )
                    ssha = _atomic_write_parquet(sdf, spath)
                    sstats = summarize_labels(sdf, cost_round_trip=scfg.cost_round_trip)
                    sstats.update(_count_gap_through_events(candles, sdf, scfg))
                    sensitivity_entries.append(
                        {
                            "symbol": sym,
                            "timeframe": tf,
                            "scenario": name,
                            "config": asdict(scfg),
                            "output_path": str(spath),
                            "output_sha256": ssha,
                            "summary": sstats,
                        }
                    )

    if run_sensitivity:
        sens_path = labels_root / "sensitivity" / "sensitivity_summary.json"
        _atomic_write_json({"scenarios": sensitivity_entries}, sens_path)

    cov_payload = {
        "specification_version": LABEL_SPEC_VERSION,
        "pipeline_version": LABEL_PIPELINE_VERSION,
        "phase1_scope": {"symbols": list(symbols), "timeframes": list(timeframes), "horizon": "H_M"},
        "datasets": coverage_entries,
    }
    _atomic_write_json(cov_payload, labels_root / "coverage_report.json")

    deterministic_body = {
        "specification_version": LABEL_SPEC_VERSION,
        "pipeline_version": LABEL_PIPELINE_VERSION,
        "phase1_scope": {"symbols": list(symbols), "timeframes": list(timeframes), "horizon": "H_M"},
        "fee_slippage_assumptions": {
            "taker_fee_per_side": DEFAULT_TAKER_FEE_PER_SIDE,
            "slippage_per_side": DEFAULT_SLIPPAGE_PER_SIDE,
            "cost_round_trip": DEFAULT_COST_ROUND_TRIP,
        },
        "output_columns": list(LABEL_OUTPUT_COLUMNS),
        "production_datasets": [
            {k: v for k, v in d.items() if k not in ("source_candle_path", "source_feature_path", "output_path")}
            for d in production_entries
        ],
        "walk_forward_splits": [
            {k: v for k, v in s.items() if k != "path"}
            for s in split_entries
        ],
        "sensitivity_count": len(sensitivity_entries),
    }
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "canonical_content_sha256": _sha256_json_canonical(deterministic_body),
        "specification_version": LABEL_SPEC_VERSION,
        "pipeline_version": LABEL_PIPELINE_VERSION,
        "phase1_scope": {"symbols": list(symbols), "timeframes": list(timeframes), "horizon": "H_M"},
        "fee_slippage_assumptions": deterministic_body["fee_slippage_assumptions"],
        "output_columns": list(LABEL_OUTPUT_COLUMNS),
        "production_datasets": production_entries,
        "walk_forward_splits": split_entries,
        "sensitivity_count": len(sensitivity_entries),
    }
    _atomic_write_json(manifest, labels_root / "manifest.json")
    return manifest
