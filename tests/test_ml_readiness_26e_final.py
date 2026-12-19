"""Task 26E-FINAL verification tests: manifest completeness, label-doc
consistency, structural missingness invariants, and deterministic training
eligibility evaluation.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.ml.dataset import (
    IDENTIFIER_TIMESTAMP_COLUMNS as MANIFEST_META_COLS,
    MANIFEST_SCHEMA_VERSION,
    RESOLUTION_SECONDS,
)
from app.ml.eligibility import (
    ALL_EXPECTED_COLUMNS,
    ALWAYS_DEFINED_STRUCTURAL_FEATURES,
    IDENTIFIER_TIMESTAMP_COLUMNS,
    OPTIONAL_STRUCTURAL_FEATURES,
    PREFIX_EVENT_STRUCTURAL_FEATURES,
    REQUIRED_QUANT_FEATURES,
    ZONE_VALUE_PAIRS,
    evaluate_training_eligibility,
    get_model_feature_columns,
)
from app.ml.features import feature_columns
from app.ml.structural import STRUCTURAL_FEATURE_COLUMNS, STRUCTURAL_FEATURE_DEFINITIONS

REPO = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO / "data" / "features" / "manifest.json"
LABEL_DOC_PATH = REPO / "docs" / "ml" / "26E_LABEL_DESIGN.md"


def _synthetic_eligible_frame(n: int = 40, step: int = 300, start: int = 1_700_000_000) -> pd.DataFrame:
    ev = start + np.arange(n, dtype=np.int64) * step
    av = ev + step
    data: dict[str, object] = {
        "event_time": ev,
        "available_at": av,
        "close_time": pd.to_datetime(av, unit="s", utc=True),
    }
    for col in REQUIRED_QUANT_FEATURES:
        data[col] = np.full(n, 0.01, dtype=float)
    for col in ALWAYS_DEFINED_STRUCTURAL_FEATURES:
        data[col] = np.ones(n, dtype=float)
    for col in PREFIX_EVENT_STRUCTURAL_FEATURES:
        data[col] = np.full(n, 2.0, dtype=float)
    for cnt_col, val_cols in ZONE_VALUE_PAIRS:
        data[cnt_col] = np.full(n, 1.0, dtype=float)
        for vc in val_cols:
            data[vc] = np.full(n, 0.005, dtype=float)
    return pd.DataFrame(data)[list(ALL_EXPECTED_COLUMNS)]


# ---------------------------------------------------------------------------
# Workstream A — Manifest completeness & schema/version validation
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not MANIFEST_PATH.exists(), reason="feature manifest absent")
def test_manifest_documents_all_39_columns_and_preserves_legacy_fields():
    m = json.loads(MANIFEST_PATH.read_text())
    for legacy_key in (
        "dataset_version",
        "generated_at",
        "feature_definitions",
        "historical_order_flow",
        "historical_order_flow_reason",
        "datasets",
    ):
        assert legacy_key in m, f"missing legacy key {legacy_key}"

    assert m["manifest_schema_version"] == MANIFEST_SCHEMA_VERSION
    assert m["column_count"] == 39
    assert m["quantitative_feature_count"] == 15
    assert m["structural_feature_count"] == 21
    assert m["model_feature_count"] == 36
    assert m["historical_order_flow"] == "unavailable"

    assert set(m["identifier_timestamp_columns"].keys()) == set(MANIFEST_META_COLS.keys())
    assert set(m["feature_definitions"].keys()) == set(feature_columns())
    assert set(m["structural_feature_definitions"].keys()) == set(STRUCTURAL_FEATURE_COLUMNS)
    assert set(m["structural_feature_definitions"].keys()) == set(STRUCTURAL_FEATURE_DEFINITIONS.keys())

    catalog = m["feature_catalog"]
    assert set(catalog.keys()) == set(ALL_EXPECTED_COLUMNS)

    model_cols = [k for k, v in catalog.items() if v["role"] == "model_feature"]
    meta_cols = [k for k, v in catalog.items() if v["role"] == "identifier_timestamp"]
    assert len(model_cols) == 36
    assert len(meta_cols) == 3
    assert all(not catalog[c]["model_input"] for c in meta_cols)
    assert all(catalog[c]["model_input"] for c in model_cols)

    valid_groups = {"quantitative", "market_structure", "order_block", "fair_value_gap", "liquidity"}
    required_entry_fields = {
        "name",
        "role",
        "model_input",
        "description",
        "feature_version",
    }
    required_model_fields = {
        "group",
        "training_requirement",
        "required_inputs",
        "lookback_bars",
        "available_at_rule",
        "causality_constraint",
        "missing_policy",
    }
    for name, entry in catalog.items():
        assert required_entry_fields.issubset(entry.keys()), f"{name} missing base metadata"
        if entry["role"] == "model_feature":
            assert required_model_fields.issubset(entry.keys()), f"{name} missing model metadata"
            assert entry["group"] in valid_groups
            assert entry["training_requirement"] in ("required", "optional")


@pytest.mark.skipif(not MANIFEST_PATH.exists(), reason="feature manifest absent")
def test_manifest_matches_all_12_promoted_parquet_schemas():
    m = json.loads(MANIFEST_PATH.read_text())
    assert len(m["datasets"]) == 12
    catalog_cols = set(m["feature_catalog"].keys())
    for d in m["datasets"]:
        p = Path(d["output_path"])
        assert p.exists(), f"missing dataset {p}"
        df = pd.read_parquet(p)
        assert list(df.columns) == list(ALL_EXPECTED_COLUMNS)
        assert set(df.columns) == catalog_cols
        assert len(df) == d["row_count"]


# ---------------------------------------------------------------------------
# Workstream B — Label design documentation consistency
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not LABEL_DOC_PATH.exists(), reason="label design doc absent")
def test_label_design_doc_reflects_verified_pagination_contract():
    text = LABEL_DOC_PATH.read_text()
    lower = text.lower()
    assert "26b-hf" in lower
    assert "inclusive" in lower
    assert "descending" in lower
    assert "got_max + step" in text
    assert "1766141169" in text
    assert "0.000%" in text
    # Original §5.2 sentence must carry an explicit SUPERSEDED pointer.
    assert "superseded by" in lower
    # Ensure A4 does not still claim exclusive-end caused the gaps.
    a4_section = text.split("### A4.")[1].split("### A5.")[0].lower()
    assert "were **not** caused by an\nexclusive `end` parameter" in a4_section or "not** caused by an exclusive" in a4_section.replace("\n", " ")


# ---------------------------------------------------------------------------
# Workstream C — Structural missingness invariants on promoted datasets
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not MANIFEST_PATH.exists(), reason="feature manifest absent")
def test_all_12_promoted_datasets_preserve_structural_missingness_invariants():
    m = json.loads(MANIFEST_PATH.read_text())
    for d in m["datasets"]:
        df = pd.read_parquet(d["output_path"])
        # Always-defined structural features have zero NaNs.
        assert not df[list(ALWAYS_DEFINED_STRUCTURAL_FEATURES)].isna().any().any()
        # Active-zone nearest_* values are NaN iff count == 0.
        for cnt_col, val_cols in ZONE_VALUE_PAIRS:
            zero_mask = df[cnt_col] == 0
            for vc in val_cols:
                assert (df[vc].isna() == zero_mask).all(), f"{d['symbol']} {d['resolution']} {vc}"
        # Event-history features have contiguous prefix-only NaNs.
        for col in PREFIX_EVENT_STRUCTURAL_FEATURES:
            nulls = int(df[col].isna().sum())
            first_valid = int(df.index[df[col].notna()][0])
            assert first_valid == nulls, f"{d['symbol']} {d['resolution']} {col}"


# ---------------------------------------------------------------------------
# Workstream D — Deterministic training eligibility evaluation
# ---------------------------------------------------------------------------


def test_model_feature_columns_never_include_identifiers_or_timestamps():
    cols = get_model_feature_columns()
    assert len(cols) == 36
    assert not (set(cols) & set(IDENTIFIER_TIMESTAMP_COLUMNS))
    reduced = get_model_feature_columns(include_non_stationary_prices=False)
    assert len(reduced) == 32
    assert "nearest_bull_ob_mid_price" not in reduced


def test_eligibility_excludes_warmup_and_missing_quant_without_imputation():
    df = _synthetic_eligible_frame(30)
    df.loc[:19, "mom_20"] = np.nan
    df.loc[25, "rvol_20"] = np.nan
    before = df.copy()
    rep = evaluate_training_eligibility(df, resolution_seconds=300)
    assert rep.total_rows == 30
    assert rep.excluded_rows == 21
    assert rep.eligible_rows == 9
    assert rep.exclusion_reasons == {"missing_required_quant_feature": 21}
    assert rep.per_feature_missingness["mom_20"] == 20
    assert rep.per_feature_missingness["rvol_20"] == 1
    # Never mutates or silently imputes input DataFrame.
    pd.testing.assert_frame_equal(df, before)


def test_eligibility_preserves_legitimate_missing_active_zone_features():
    df = _synthetic_eligible_frame(20)
    df.loc[5:12, "active_bull_ob_count"] = 0.0
    df.loc[5:12, ["nearest_bull_ob_dist_pct", "nearest_bull_ob_mid_price"]] = np.nan
    rep = evaluate_training_eligibility(df, resolution_seconds=300)
    assert rep.eligible_rows == 20
    assert rep.excluded_rows == 0
    # Missingness is still honestly reported (never silently zeroed).
    assert rep.per_feature_missingness["nearest_bull_ob_dist_pct"] == 8
    assert df.loc[5, "nearest_bull_ob_dist_pct"] != 0.0


def test_eligibility_excludes_inconsistent_zone_state():
    df = _synthetic_eligible_frame(10)
    df.loc[2, "active_bull_ob_count"] = 0.0
    # Leave nearest_bull_ob_dist_pct finite -> inconsistent!
    df.loc[4, "active_bear_fvg_count"] = 2.0
    df.loc[4, "nearest_bear_fvg_size_pct"] = np.nan
    rep = evaluate_training_eligibility(df, resolution_seconds=300)
    assert rep.exclusion_reasons == {"inconsistent_zone_state": 2}
    assert not rep.eligible_mask.loc[2] and not rep.eligible_mask.loc[4]


def test_eligibility_excludes_inf_duplicate_misaligned_out_of_order_and_future_rows():
    df = _synthetic_eligible_frame(20, step=300)
    df.loc[1, "ret_1"] = np.inf
    df.loc[2, "nearest_bull_fvg_dist_pct"] = -np.inf
    # Misaligned available_at - event_time != 300
    df.loc[4, "event_time"] = df.loc[4, "event_time"] - 10
    # Duplicate timestamp pair (rows 6 and 7)
    df.loc[7, ["event_time", "available_at", "close_time"]] = df.loc[6, ["event_time", "available_at", "close_time"]]
    # Out-of-order row (row 10 earlier than row 9)
    df.loc[10, "event_time"] = df.loc[9, "event_time"] - 150
    df.loc[10, "available_at"] = df.loc[9, "available_at"] - 150
    df.loc[10, "close_time"] = pd.to_datetime(int(df.loc[10, "available_at"]), unit="s", utc=True)

    cutoff = int(df.loc[15, "available_at"])
    rep = evaluate_training_eligibility(df, resolution_seconds=300, as_of_unix=cutoff)
    assert rep.exclusion_reasons["infinite_feature_value"] == 2
    assert rep.exclusion_reasons["misaligned_timestamp"] >= 1
    assert rep.exclusion_reasons["duplicate_timestamp"] == 2
    assert rep.exclusion_reasons["out_of_order_timestamp"] >= 1
    assert rep.exclusion_reasons["after_as_of_cutoff"] == 4
    assert not rep.eligible_mask.loc[1]
    assert not rep.eligible_mask.loc[2]
    assert not rep.eligible_mask.loc[4]
    assert not rep.eligible_mask.loc[6] and not rep.eligible_mask.loc[7]
    assert not rep.eligible_mask.loc[10]
    assert not rep.eligible_mask.loc[16:].any()


def test_eligibility_optional_require_prior_structural_events():
    df = _synthetic_eligible_frame(15)
    df.loc[:4, "bars_since_last_choch"] = np.nan
    r_default = evaluate_training_eligibility(df, resolution_seconds=300)
    r_strict = evaluate_training_eligibility(
        df, resolution_seconds=300, require_prior_structural_events=True
    )
    assert r_default.eligible_rows == 15
    assert r_strict.eligible_rows == 10
    assert r_strict.exclusion_reasons == {"missing_prior_structural_event": 5}


def test_eligibility_is_deterministic_and_validates_schema():
    df = _synthetic_eligible_frame(15)
    df.loc[:2, "mom_5"] = np.nan
    r1 = evaluate_training_eligibility(df, resolution_seconds=300)
    r2 = evaluate_training_eligibility(df, resolution_seconds=300)
    assert r1.eligible_rows == r2.eligible_rows
    assert r1.exclusion_reasons == r2.exclusion_reasons
    assert r1.per_feature_missingness == r2.per_feature_missingness
    pd.testing.assert_series_equal(r1.eligible_mask, r2.eligible_mask)

    with pytest.raises(ValueError, match="missing required"):
        evaluate_training_eligibility(df.drop(columns=["ret_1"]), resolution_seconds=300)
    with pytest.raises(ValueError, match="resolution_seconds"):
        evaluate_training_eligibility(df, resolution_seconds=0)


@pytest.mark.skipif(not MANIFEST_PATH.exists(), reason="feature manifest absent")
def test_eligibility_across_all_12_promoted_datasets():
    m = json.loads(MANIFEST_PATH.read_text())
    for d in m["datasets"]:
        sym, res = d["symbol"], d["resolution"]
        df = pd.read_parquet(d["output_path"])
        rep = evaluate_training_eligibility(
            df, resolution_seconds=RESOLUTION_SECONDS[res], symbol=sym, resolution=res
        )
        assert rep.total_rows == len(df)
        assert rep.eligible_rows + rep.excluded_rows == rep.total_rows
        assert set(rep.exclusion_reasons.keys()).issubset({"missing_required_quant_feature"})
        assert rep.eligibility_rate > 0.99
