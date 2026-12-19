"""Dataset builder (Task 26C §10) — parquet in, parquet out.

Reads the verified historical candles under ``data/candles/`` and
emits causal feature parquet files under ``data/features/`` with a
manifest that pins input file SHA-256, feature definitions, row
counts, warm-up exclusions and missing-value statistics.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import pandas as pd

from app.ml.features import FEATURE_DEFINITIONS, build_features, feature_columns
from app.ml.structural import (
    STRUCTURAL_FEATURE_COLUMNS,
    STRUCTURAL_FEATURE_DEFINITIONS,
    build_structural_features,
)

DATASET_VERSION = "26d.1.0"
MANIFEST_SCHEMA_VERSION = "26e.1.0"
QUANT_FEATURE_VERSION = "26c.1.0"

QUANT_FEATURE_REQUIRED_INPUTS: dict[str, tuple[str, ...]] = {
    "ret_1": ("close", "time"),
    "log_ret_1": ("close", "time"),
    "mom_5": ("close", "time"),
    "mom_20": ("close", "time"),
    "vol_20": ("close", "time"),
    "atr_14": ("high", "low", "close", "time"),
    "atr_14_norm": ("high", "low", "close", "time"),
    "body_ratio": ("open", "high", "low", "close"),
    "upper_wick_ratio": ("open", "high", "low", "close"),
    "lower_wick_ratio": ("open", "high", "low", "close"),
    "hl_range_pct": ("high", "low", "close"),
    "hl_range_mean_20": ("high", "low", "close", "time"),
    "volume_mean_20": ("volume", "time"),
    "rvol_20": ("volume", "time"),
    "signed_ret_times_rvol": ("close", "volume", "time"),
}

IDENTIFIER_TIMESTAMP_COLUMNS: dict[str, dict] = {
    "event_time": {
        "name": "event_time",
        "role": "identifier_timestamp",
        "model_input": False,
        "dtype": "int64",
        "timezone": "UTC",
        "description": "Candle open timestamp in unix seconds UTC.",
        "feature_version": DATASET_VERSION,
    },
    "available_at": {
        "name": "available_at",
        "role": "identifier_timestamp",
        "model_input": False,
        "dtype": "int64",
        "timezone": "UTC",
        "description": "Candle close timestamp (event_time + resolution_seconds) in unix seconds UTC; canonical causal as-of key.",
        "feature_version": DATASET_VERSION,
    },
    "close_time": {
        "name": "close_time",
        "role": "identifier_timestamp",
        "model_input": False,
        "dtype": "datetime64[ns, UTC]",
        "timezone": "UTC",
        "description": "UTC datetime representation of available_at.",
        "feature_version": DATASET_VERSION,
    },
}


def build_feature_catalog() -> dict[str, dict]:
    """Build the complete 39-column catalog distinguishing metadata from model features."""
    catalog: dict[str, dict] = {}
    for col, meta in IDENTIFIER_TIMESTAMP_COLUMNS.items():
        catalog[col] = dict(meta)

    for name, fdef in FEATURE_DEFINITIONS.items():
        catalog[name] = {
            "name": name,
            "role": "model_feature",
            "model_input": True,
            "group": "quantitative",
            "training_requirement": "required",
            "description": fdef.description,
            "required_inputs": list(QUANT_FEATURE_REQUIRED_INPUTS[name]),
            "lookback_bars": fdef.lookback_bars,
            "available_at_rule": "bar.available_at (event_time + resolution_seconds)",
            "causality_constraint": "uses only bars with close_time <= bar.available_at; NaN if window spans a missing-candle gap",
            "missing_policy": (
                "nan_on_zero_trailing_volume_and_warmup_and_gap"
                if name in ("rvol_20", "signed_ret_times_rvol")
                else ("zero_on_zero_range_bar" if name in ("body_ratio", "upper_wick_ratio", "lower_wick_ratio", "hl_range_pct") else "nan_until_warmup_and_on_gap")
            ),
            "feature_version": QUANT_FEATURE_VERSION,
        }

    for name, sdef in STRUCTURAL_FEATURE_DEFINITIONS.items():
        catalog[name] = {
            "name": name,
            "role": "model_feature",
            "model_input": True,
            "group": sdef.group,
            "training_requirement": "optional",
            "description": sdef.description,
            "required_inputs": list(sdef.required_inputs),
            "lookback_bars": sdef.lookback_bars,
            "lookback_description": sdef.lookback_description,
            "available_at_rule": sdef.available_at_rule,
            "causality_constraint": sdef.causality_constraint,
            "missing_policy": sdef.missing_policy,
            "missing_semantics": sdef.missing_semantics,
            "feature_version": sdef.feature_version,
        }
    return catalog


def enrich_manifest_metadata(manifest: dict) -> dict:
    """Attach complete 39-column metadata fields while preserving existing keys."""
    out = dict(manifest)
    out["manifest_schema_version"] = MANIFEST_SCHEMA_VERSION
    out["column_count"] = len(IDENTIFIER_TIMESTAMP_COLUMNS) + len(FEATURE_DEFINITIONS) + len(STRUCTURAL_FEATURE_DEFINITIONS)
    out["quantitative_feature_count"] = len(FEATURE_DEFINITIONS)
    out["structural_feature_count"] = len(STRUCTURAL_FEATURE_DEFINITIONS)
    out["model_feature_count"] = len(FEATURE_DEFINITIONS) + len(STRUCTURAL_FEATURE_DEFINITIONS)
    out["identifier_timestamp_columns"] = {k: dict(v) for k, v in IDENTIFIER_TIMESTAMP_COLUMNS.items()}
    out["structural_feature_definitions"] = {
        k: {
            **asdict(v),
            "required_inputs": list(v.required_inputs),
        }
        for k, v in STRUCTURAL_FEATURE_DEFINITIONS.items()
    }
    out["feature_catalog"] = build_feature_catalog()
    return out

RESOLUTION_SECONDS: dict[str, int] = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600, "1d": 86400,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class DatasetStats:
    symbol: str
    resolution: str
    input_path: str
    input_sha256: str
    output_path: str
    output_sha256: str
    row_count: int
    first_available_at: int | None
    last_available_at: int | None
    warmup_rows_dropped: int
    missing_value_counts: dict[str, int] = field(default_factory=dict)
    feature_columns: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------


def build_dataset(
    *,
    candles_root: Path,
    features_root: Path,
    symbols: Iterable[str],
    resolutions: Iterable[str],
    drop_warmup: bool = True,
) -> dict:
    """Generate feature parquet files + a manifest.  Returns the manifest dict.

    * **Does not** mutate ``candles_root``.
    * Writes under ``features_root / <symbol> / <res>.parquet`` atomically.
    * Drops warm-up rows where every rolling feature is NaN, when
      ``drop_warmup=True`` (default).  Records the number dropped.
    """
    candles_root = Path(candles_root)
    features_root = Path(features_root)
    features_root.mkdir(parents=True, exist_ok=True)

    datasets: list[DatasetStats] = []
    for symbol in symbols:
        for res in resolutions:
            step = RESOLUTION_SECONDS[res]
            in_path = candles_root / symbol / f"{res}.parquet"
            if not in_path.exists():
                continue
            candles = pd.read_parquet(in_path)
            features = build_features(candles, resolution_seconds=step)
            # 26D: structural features via the SMC adapter — one scan per
            # (symbol, TF), causally snapshotted per bar.
            structural = build_structural_features(
                candles, symbol=symbol, resolution=res  # type: ignore[arg-type]
            )
            features = features.merge(
                structural.drop(columns=["event_time", "close_time"]),
                on="available_at",
                how="left",
                validate="one_to_one",
            )
            cols = feature_columns() + list(STRUCTURAL_FEATURE_COLUMNS)

            warmup_dropped = 0
            if drop_warmup:
                all_nan_mask = features[cols].isna().all(axis=1)
                warmup_dropped = int(all_nan_mask.sum())
                features = features.loc[~all_nan_mask].reset_index(drop=True)

            out_path = features_root / symbol / f"{res}.parquet"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_path.with_suffix(".parquet.tmp")
            features.to_parquet(tmp, index=False)
            tmp.replace(out_path)

            missing_counts = {c: int(features[c].isna().sum()) for c in cols}

            datasets.append(
                DatasetStats(
                    symbol=symbol,
                    resolution=res,
                    input_path=str(in_path),
                    input_sha256=_sha256(in_path),
                    output_path=str(out_path),
                    output_sha256=_sha256(out_path),
                    row_count=int(len(features)),
                    first_available_at=int(features["available_at"].iloc[0]) if len(features) else None,
                    last_available_at=int(features["available_at"].iloc[-1]) if len(features) else None,
                    warmup_rows_dropped=warmup_dropped,
                    missing_value_counts=missing_counts,
                    feature_columns=cols,
                )
            )

    manifest = enrich_manifest_metadata(
        {
            "dataset_version": DATASET_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "feature_definitions": {k: asdict(v) for k, v in FEATURE_DEFINITIONS.items()},
            "historical_order_flow": "unavailable",
            "historical_order_flow_reason": (
                "Delta Exchange India publishes no historical public trade tape "
                "or L2 snapshots; forward-only collection required (see 26A audit). "
                "No column in this dataset is derived from historical order flow."
            ),
            "datasets": [asdict(d) for d in datasets],
        }
    )

    manifest_path = features_root / "manifest.json"
    tmp = manifest_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2))
    tmp.replace(manifest_path)
    return manifest
