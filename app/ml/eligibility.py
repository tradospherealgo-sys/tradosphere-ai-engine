"""Deterministic training-row eligibility evaluation (Task 26E-FINAL).

Separates every column in the 39-column feature Parquet schema into:

* ``IDENTIFIER_TIMESTAMP_COLUMNS`` (3) — must NEVER enter the model matrix.
* ``REQUIRED_QUANT_FEATURES`` (15) — must all be finite for row eligibility.
* ``OPTIONAL_STRUCTURAL_FEATURES`` (21) — may legitimately be ``NaN`` when no
  prior confirmed event or no active unmitigated zone exists (do NOT impute
  missing structural values to zero; do NOT drop active-zone absences or
  downtrending regimes will be systematically excluded).

No labels are generated, no models are trained, and input DataFrames are
never modified or imputed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from app.ml.features import feature_columns
from app.ml.structural import STRUCTURAL_FEATURE_COLUMNS

IDENTIFIER_TIMESTAMP_COLUMNS: tuple[str, ...] = (
    "event_time",
    "available_at",
    "close_time",
)

REQUIRED_QUANT_FEATURES: tuple[str, ...] = tuple(feature_columns())
OPTIONAL_STRUCTURAL_FEATURES: tuple[str, ...] = tuple(STRUCTURAL_FEATURE_COLUMNS)

ALWAYS_DEFINED_STRUCTURAL_FEATURES: tuple[str, ...] = (
    "structural_trend",
    "active_bull_ob_count",
    "active_bear_ob_count",
    "active_bull_fvg_count",
    "active_bear_fvg_count",
    "last_liquidity_sweep_direction",
)

PREFIX_EVENT_STRUCTURAL_FEATURES: tuple[str, ...] = (
    "last_swing_high_price",
    "last_swing_low_price",
    "dist_to_last_swing_high_pct",
    "dist_to_last_swing_low_pct",
    "bars_since_last_bos",
    "bars_since_last_choch",
    "bars_since_last_liquidity_sweep",
)

ZONE_VALUE_PAIRS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("active_bull_ob_count", ("nearest_bull_ob_dist_pct", "nearest_bull_ob_mid_price")),
    ("active_bear_ob_count", ("nearest_bear_ob_dist_pct", "nearest_bear_ob_mid_price")),
    ("active_bull_fvg_count", ("nearest_bull_fvg_dist_pct", "nearest_bull_fvg_size_pct")),
    ("active_bear_fvg_count", ("nearest_bear_fvg_dist_pct", "nearest_bear_fvg_size_pct")),
)

NON_STATIONARY_PRICE_FEATURES: tuple[str, ...] = (
    "last_swing_high_price",
    "last_swing_low_price",
    "nearest_bull_ob_mid_price",
    "nearest_bear_ob_mid_price",
)

ALL_EXPECTED_COLUMNS: tuple[str, ...] = (
    *IDENTIFIER_TIMESTAMP_COLUMNS,
    *REQUIRED_QUANT_FEATURES,
    *OPTIONAL_STRUCTURAL_FEATURES,
)


def get_model_feature_columns(*, include_non_stationary_prices: bool = True) -> list[str]:
    """Return model-input feature names only (never identifiers/timestamps)."""
    cols = [*REQUIRED_QUANT_FEATURES, *OPTIONAL_STRUCTURAL_FEATURES]
    if include_non_stationary_prices:
        return cols
    excluded = set(NON_STATIONARY_PRICE_FEATURES)
    return [c for c in cols if c not in excluded]


@dataclass(frozen=True)
class EligibilityReport:
    """Immutable audit summary returned by :func:`evaluate_training_eligibility`."""

    total_rows: int
    eligible_rows: int
    excluded_rows: int
    eligibility_rate: float
    exclusion_reasons: dict[str, int]
    per_feature_missingness: dict[str, int]
    eligible_mask: pd.Series = field(repr=False)
    symbol: str | None = None
    resolution: str | None = None


def evaluate_training_eligibility(
    features: pd.DataFrame,
    *,
    resolution_seconds: int,
    as_of_unix: int | None = None,
    require_prior_structural_events: bool = False,
    symbol: str | None = None,
    resolution: str | None = None,
) -> EligibilityReport:
    """Deterministically evaluate which feature rows are eligible for ML training.

    Rules (applied without mutating or imputing ``features``):
    1. All 39 expected columns must be present.
    2. Timestamp integrity: finite ``event_time``/``available_at``, non-null UTC
       ``close_time`` matching ``available_at``, ``available_at - event_time == step``,
       no duplicate ``event_time`` or ``available_at``, strictly increasing
       ``available_at`` (out-of-order rows excluded), and if ``as_of_unix`` is
       given, ``available_at <= as_of_unix``.
    3. No ``+inf`` / ``-inf`` in any of the 36 model feature columns.
    4. All 15 required quantitative features must be non-NaN.
    5. All 6 always-defined structural features must be non-NaN.
    6. Active-zone consistency: ``nearest_*`` is NaN iff corresponding
       ``active_*_count == 0``.
    7. If ``require_prior_structural_events=True``, the 7 prefix event columns
       must also be non-NaN.  Default is ``False``.

    Active-zone ``nearest_*`` NaNs are explicitly PRESERVED as legitimate
    structural absence (never imputed to zero, never forced-dropped).
    """
    if resolution_seconds <= 0:
        raise ValueError(f"resolution_seconds must be > 0 (got {resolution_seconds})")
    missing_cols = [c for c in ALL_EXPECTED_COLUMNS if c not in features.columns]
    if missing_cols:
        raise ValueError(f"missing required feature dataset columns: {missing_cols}")

    n = len(features)
    idx = features.index
    if n == 0:
        return EligibilityReport(
            total_rows=0,
            eligible_rows=0,
            excluded_rows=0,
            eligibility_rate=0.0,
            exclusion_reasons={},
            per_feature_missingness={c: 0 for c in get_model_feature_columns()},
            eligible_mask=pd.Series([], index=idx, dtype=bool),
            symbol=symbol,
            resolution=resolution,
        )

    ev = pd.to_numeric(features["event_time"], errors="coerce")
    av = pd.to_numeric(features["available_at"], errors="coerce")
    ct = features["close_time"]

    bad_ts_null_or_inf = ~(np.isfinite(ev.to_numpy(float)) & np.isfinite(av.to_numpy(float)))
    bad_ts_null_or_inf |= ct.isna().to_numpy()

    # Compare close_time UTC epoch seconds safely where non-null.
    ct_misaligned = np.zeros(n, dtype=bool)
    if pd.api.types.is_datetime64_any_dtype(ct):
        valid_ct = ct.notna()
        if valid_ct.any():
            ct_utc = pd.to_datetime(ct[valid_ct], utc=True)
            # Handle second/millisecond/microsecond/nanosecond resolution timestamps cleanly.
            unit = getattr(ct_utc.dtype, "unit", "ns")
            divisor = {"s": 1, "ms": 10**3, "us": 10**6, "ns": 10**9}.get(unit, 10**9)
            ct_sec = ct_utc.astype("int64") // divisor
            av_valid = av[valid_ct].to_numpy(float)
            mis = ~(np.isfinite(av_valid) & (ct_sec.to_numpy(float) == av_valid))
            ct_misaligned[valid_ct.to_numpy()] = mis
    else:
        ct_misaligned[:] = True

    step_misaligned = np.zeros(n, dtype=bool)
    finite_pair = np.isfinite(ev.to_numpy(float)) & np.isfinite(av.to_numpy(float))
    step_misaligned[finite_pair] = (
        (av.to_numpy(float)[finite_pair] - ev.to_numpy(float)[finite_pair]) != float(resolution_seconds)
    )
    misaligned_ts = step_misaligned | ct_misaligned

    dup_ts = (ev.duplicated(keep=False) | av.duplicated(keep=False)).to_numpy()

    # Strict monotonic ordering check relative to running prior max available_at.
    av_arr = av.to_numpy(float)
    out_of_order = np.zeros(n, dtype=bool)
    running_max = -np.inf
    for i in range(n):
        v = av_arr[i]
        if not np.isfinite(v):
            continue
        if v <= running_max:
            out_of_order[i] = True
        else:
            running_max = v

    after_cutoff = np.zeros(n, dtype=bool)
    if as_of_unix is not None:
        after_cutoff[np.isfinite(av_arr)] = av_arr[np.isfinite(av_arr)] > float(as_of_unix)

    model_cols = get_model_feature_columns()
    model_vals = features[model_cols].to_numpy(dtype=float)
    has_inf = np.isinf(model_vals).any(axis=1)

    req_quant_missing = features[list(REQUIRED_QUANT_FEATURES)].isna().any(axis=1).to_numpy()
    always_struct_missing = features[list(ALWAYS_DEFINED_STRUCTURAL_FEATURES)].isna().any(axis=1).to_numpy()

    zone_inconsistent = np.zeros(n, dtype=bool)
    for cnt_col, val_cols in ZONE_VALUE_PAIRS:
        cnt = features[cnt_col].to_numpy(dtype=float)
        zero_or_nan = (~np.isfinite(cnt)) | (cnt <= 0)
        for vc in val_cols:
            is_na = features[vc].isna().to_numpy()
            zone_inconsistent |= (is_na != zero_or_nan)

    prefix_event_missing = np.zeros(n, dtype=bool)
    if require_prior_structural_events:
        prefix_event_missing = features[list(PREFIX_EVENT_STRUCTURAL_FEATURES)].isna().any(axis=1).to_numpy()

    reasons_map: dict[str, np.ndarray] = {
        "invalid_timestamp": bad_ts_null_or_inf,
        "misaligned_timestamp": misaligned_ts,
        "duplicate_timestamp": dup_ts,
        "out_of_order_timestamp": out_of_order,
        "after_as_of_cutoff": after_cutoff,
        "infinite_feature_value": has_inf,
        "missing_required_quant_feature": req_quant_missing,
        "missing_always_defined_structural": always_struct_missing,
        "inconsistent_zone_state": zone_inconsistent,
    }
    if require_prior_structural_events:
        reasons_map["missing_prior_structural_event"] = prefix_event_missing

    excluded = np.zeros(n, dtype=bool)
    exclusion_counts: dict[str, int] = {}
    for reason, mask in reasons_map.items():
        cnt = int(mask.sum())
        if cnt:
            exclusion_counts[reason] = cnt
        excluded |= mask

    eligible_mask = pd.Series(~excluded, index=idx, dtype=bool)
    eligible_rows = int(eligible_mask.sum())
    per_feature_missingness = {c: int(features[c].isna().sum()) for c in model_cols}

    return EligibilityReport(
        total_rows=n,
        eligible_rows=eligible_rows,
        excluded_rows=n - eligible_rows,
        eligibility_rate=(eligible_rows / n) if n else 0.0,
        exclusion_reasons=exclusion_counts,
        per_feature_missingness=per_feature_missingness,
        eligible_mask=eligible_mask,
        symbol=symbol,
        resolution=resolution,
    )
