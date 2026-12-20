# Task 26E-FINAL — ML Dataset & Label Readiness Audit Report

**Date:** 2026-12-19  
**Repository:** `/Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine`  
**Branch / HEAD:** `main` @ `aaed2df` (no commits or pushes made)  
**Environment:** macOS, isolated Python `3.12.13` venv (`pandas==2.3.3`, `pyarrow==21.0.0`, `numpy==2.5.5`, `pytest==9.2.0`) — Windows `.venv` untouched.  
**Scope:** Final ML dataset & label-readiness audit prior to Task 26F. **Task 26F was NOT started.**

---

## 1. Executive Summary

- **Task 26E-FINAL Status:** **`COMPLETE`**
- **Task 26F Decision:** **`GO`** *(subject to human sign-off on Phase-1 scope and empirical cost/slippage validation during Task 26F)*
- **All four remaining concerns resolved:**
  1. **Manifest completeness (`PASS`):** `data/features/manifest.json` now documents all **39** columns (`3` identifiers/timestamps + `15` quantitative + `21` structural) with groups, definitions, inputs, lookbacks, availability rules, causality constraints, missingness semantics, training requirements, and feature versions (`manifest_schema_version = "26e.1.0"`). All legacy keys preserved.
  2. **Label documentation (`PASS`):** `docs/ml/26E_LABEL_DESIGN.md` Amendment A4, §5.2, and A7 updated to reflect the empirically verified Delta Exchange India contract (inclusive `[start, end]`, descending response, `got_max + step` cursor advancement, `0` gaps across all 12 promoted datasets).
  3. **4h structural NaNs (`EXPLAINED`):** Zero implementation or dataset defects across all `12 × 36 = 432` `(symbol, TF, feature)` combinations. Every `nearest_*` NaN matches `active_*_count == 0` identically; the asymmetric bullish vs. bearish absence on `4h` (`30.05%`–`42.92%` bullish OB zero bars vs. `4.79%`–`6.94%` bearish OB zero bars) reflects the real 2025–2026 downtrending regime where bullish zones below price are mitigated/invalidated while bearish zones above price accumulate.
  4. **Training eligibility (`PASS`):** Implemented deterministic, non-mutating, non-imputing `evaluate_training_eligibility()` in `app/ml/eligibility.py`, separating 3 identifier/timestamp cols, 15 required quant features, and 21 optional structural features. Across all 12 promoted datasets, **99.09%–99.97%** of rows are eligible under the default policy (`0` timestamp/duplicate/inf/zone errors).

---

## 2. Initial Repository State

- Branch: `main`, HEAD commit: `aaed2df1aa9f453ee25693de418d72dd10711da5`
- Pre-existing modified tracked files (all preserved): `.gitignore`, `app/main.py`, `app/strategy/swings.py`, `requirements-dev.txt`
- Pre-existing untracked files preserved: `app/api/intelligence.py`, `app/exchange/delta_market_feed.py`, `app/intelligence/`, `app/ml/`, `data/`, `docs/`, `scripts/`, related `tests/`.
- Protected files untouched: `.env`, credentials, DB, Windows `.venv`, `data/candles/*`, `data/features/*.parquet`, `data/backups_pre_26b_hf_promotion_20261219T131848Z/`, `data/staging_26b_hf/`.

---

## 3. Files Inspected and Modified

### Modified
- [structural.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/app/ml/structural.py) — added `STRUCTURAL_FEATURE_VERSION = "26d.1.0"`, `StructuralFeatureDefinition`, and `STRUCTURAL_FEATURE_DEFINITIONS` (all 21 structural features derived strictly from code).
- [dataset.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/app/ml/dataset.py) — added `MANIFEST_SCHEMA_VERSION = "26e.1.0"`, `QUANT_FEATURE_VERSION = "26c.1.0"`, `IDENTIFIER_TIMESTAMP_COLUMNS`, `QUANT_FEATURE_REQUIRED_INPUTS`, `build_feature_catalog()`, and `enrich_manifest_metadata()`; wired into `build_dataset()`.
- [manifest.json](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/data/features/manifest.json) — metadata-only enrichment via `enrich_manifest_metadata()` (all legacy keys verified unchanged; zero Parquet files touched or regenerated).
- [26E_LABEL_DESIGN.md](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/docs/ml/26E_LABEL_DESIGN.md) — updated §5.2 (inline `SUPERSEDED` pointer preserving original text), Amendment A4 (empirically verified inclusive/descending/`got_max + step` contract), and A7 (marked Task 26B-HF/26B-HF-P backfill repair complete).

### Added
- [eligibility.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/app/ml/eligibility.py) — deterministic training-row eligibility evaluation module (no labels, no training, no mutation/imputation).
- [test_ml_readiness_26e_final.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/tests/test_ml_readiness_26e_final.py) — 12 tests covering manifest completeness, label-doc consistency, structural missingness invariants across all 12 promoted datasets, and eligibility edge cases.
- [TASK_26E_FINAL_READINESS_REPORT.md](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/docs/ml/TASK_26E_FINAL_READINESS_REPORT.md) — this report.

---

## 4. Complete Feature Manifest Inventory (39 Columns)

`data/features/manifest.json` now reports `manifest_schema_version: "26e.1.0"`, `dataset_version: "26d.1.0"`, `column_count: 39`, `model_feature_count: 36` (`quantitative_feature_count: 15`, `structural_feature_count: 21`), `historical_order_flow: "unavailable"`.

| Group | Count | Version | Training Role | Columns |
|---|---:|---|---|---|
| `identifier_timestamp` | 3 | `26d.1.0` | Excluded (`model_input=False`) | `event_time`, `available_at`, `close_time` |
| `quantitative` | 15 | `26c.1.0` | `required` (`model_input=True`) | `ret_1`, `log_ret_1`, `mom_5`, `mom_20`, `vol_20`, `atr_14`, `atr_14_norm`, `body_ratio`, `upper_wick_ratio`, `lower_wick_ratio`, `hl_range_pct`, `hl_range_mean_20`, `volume_mean_20`, `rvol_20`, `signed_ret_times_rvol` |
| `market_structure` | 7 | `26d.1.0` | `optional` (`model_input=True`) | `last_swing_high_price`, `last_swing_low_price`, `dist_to_last_swing_high_pct`, `dist_to_last_swing_low_pct`, `bars_since_last_bos`, `bars_since_last_choch`, `structural_trend` |
| `order_block` | 6 | `26d.1.0` | `optional` (`model_input=True`) | `active_bull_ob_count`, `active_bear_ob_count`, `nearest_bull_ob_dist_pct`, `nearest_bear_ob_dist_pct`, `nearest_bull_ob_mid_price`, `nearest_bear_ob_mid_price` |
| `fair_value_gap` | 6 | `26d.1.0` | `optional` (`model_input=True`) | `active_bull_fvg_count`, `active_bear_fvg_count`, `nearest_bull_fvg_dist_pct`, `nearest_bear_fvg_dist_pct`, `nearest_bull_fvg_size_pct`, `nearest_bear_fvg_size_pct` |
| `liquidity` | 2 | `26d.1.0` | `optional` (`model_input=True`) | `bars_since_last_liquidity_sweep`, `last_liquidity_sweep_direction` |

Every entry in `feature_catalog` records `name`, `role`, `model_input`, `description`, `feature_version`, and (for all 36 model features) `group`, `training_requirement`, `required_inputs`, `lookback_bars`, `available_at_rule`, `causality_constraint`, and `missing_policy`. Verified against all 12 promoted Parquet schemas (`test_manifest_matches_all_12_promoted_parquet_schemas`).

---

## 5. Corrected A4 Label Documentation

`docs/ml/26E_LABEL_DESIGN.md` now records the empirically verified Task 26B-HF findings with zero contradictions:
- **Range semantics (observed):** `start` and `end` are **inclusive** (`start <= time <= end`) on candle open timestamps.
- **Response ordering (observed):** descending (newest first), returning `>= 2,006` bars per request.
- **Root cause (verified):** unaligned `start = 1766141169` (`% 300 = 69`) + `cursor = max(cursor + chunk_span, got_max + step)` jumped past `1766681100` on every 1,800-bar page boundary (correcting the superseded exclusive-`end` hypothesis).
- **Pagination rule:** advance strictly from `got_max + step` with loop/progress guards and in-window deduplication.
- **Post-promotion status:** `0` missing bars across all 12 promoted datasets; `INVALID_GAP_IN_HORIZON` = `0.000%`. Original §5.2 text retained with an inline `SUPERSEDED` notice, and A7 updated to reflect completed re-backfill. Mathematical label methodology was untouched; no labels were generated.

---

## 6. Missingness Analysis — All 12 Promoted Datasets

All **432** `(symbol, TF, feature)` combinations were audited (`ALL_12_MISSINGNESS_INVARIANTS_OK=True`):
- Every **quantitative** NaN is pure warm-up (`1` for `ret_1`/`log_ret_1`, `5` for `mom_5`, `13` for `atr_14`/`atr_14_norm`, `19` for `hl_range_mean_20`, `20` for `mom_20`/`vol_20`/`volume_mean_20`/`rvol_20`/`signed_ret_times_rvol`), plus genuine zero-trailing-volume bars on `5m` (`10` `BTCUSD`, `12` `ETHUSD`, `12` `XRPUSD` in `rvol_20`/`signed_ret_times_rvol`).
- All **6 always-defined structural features** (`structural_trend`, 4 `active_*_count`, `last_liquidity_sweep_direction`) have **0 NaNs** across all 12 datasets.
- All **7 event-history features** (`last_swing_*`, `dist_to_last_swing_*`, `bars_since_*`) have **100% contiguous prefix-only NaNs** (category 1/2/4: legitimate wait for first confirmed event).
- All **8 active-zone features** (`nearest_*_ob_*`, `nearest_*_fvg_*`) have **NaN iff corresponding `active_*_count == 0`** (`exact_match=True` on all 12 datasets, category 3: no active zone exists).

| Symbol | TF | Rows | Required Quant Eligible | Quant + Prior Events | Strict All 36 Non-Null |
|---|---|---:|---:|---:|---:|
| BTCUSD | 5m  | 105,120 | 105,090 (99.97%) | 105,070 (99.95%) | 98,662 (93.86%) |
| BTCUSD | 15m |  35,040 |  35,020 (99.94%) |  34,968 (99.79%) | 31,367 (89.52%) |
| BTCUSD | 1h  |   8,760 |   8,740 (99.77%) |   8,710 (99.43%) |  6,589 (75.22%) |
| BTCUSD | 4h  |   2,190 |   2,170 (99.09%) |   2,168 (99.00%) |  1,414 (64.57%) |
| ETHUSD | 5m  | 105,120 | 105,088 (99.97%) | 105,063 (99.95%) | 97,827 (93.06%) |
| ETHUSD | 15m |  35,040 |  35,020 (99.94%) |  35,007 (99.91%) | 31,936 (91.14%) |
| ETHUSD | 1h  |   8,760 |   8,740 (99.77%) |   8,715 (99.49%) |  6,597 (75.31%) |
| ETHUSD | 4h  |   2,190 |   2,170 (99.09%) |   2,160 (98.63%) |  1,409 (64.34%) |
| XRPUSD | 5m  | 105,120 | 105,088 (99.97%) | 105,028 (99.91%) | 99,398 (94.56%) |
| XRPUSD | 15m |  35,040 |  35,020 (99.94%) |  34,997 (99.88%) | 30,406 (86.78%) |
| XRPUSD | 1h  |   8,760 |   8,740 (99.77%) |   8,710 (99.43%) |  6,001 (68.50%) |
| XRPUSD | 4h  |   2,190 |   2,170 (99.09%) |   2,133 (97.40%) |  1,119 (51.10%) |

---

## 7. Detailed Explanation of 4h Structural NaN Rates

| Symbol | Feature (pair) | Non-Null | Null Rows (%) | Pre-First | Post-First (`count==0`) | Active Count Mean / Max | Zero Runs / Max Run | Category |
|---|---|---:|---:|---:|---:|---|---|---|
| BTCUSD | `nearest_bull_ob_*` | 1,532 | 658 (30.05%) | 16 | 642 | 6.37 / 30 | 30 / 93 bars | 3 — No active zone |
| BTCUSD | `nearest_bear_ob_*` | 2,038 | 152 (6.94%) | 22 | 130 | 12.08 / 26 | 5 / 53 bars | 3 — No active zone |
| BTCUSD | `nearest_bull_fvg_*` | 1,727 | 463 (21.14%) | 32 | 431 | 3.45 / 13 | 34 / 51 bars | 3 — No active zone |
| BTCUSD | `nearest_bear_fvg_*` | 2,045 | 145 (6.62%) | 20 | 125 | 8.72 / 19 | 8 / 39 bars | 3 — No active zone |
| ETHUSD | `nearest_bull_ob_*` | 1,524 | 666 (30.41%) | 11 | 655 | 5.81 / 20 | 28 / 78 bars | 3 — No active zone |
| ETHUSD | `nearest_bear_ob_*` | 2,048 | 142 (6.48%) | 24 | 118 | 18.70 / 38 | 4 / 89 bars | 3 — No active zone |
| ETHUSD | `nearest_bull_fvg_*` | 1,754 | 436 (19.91%) | 16 | 420 | 3.06 / 13 | 32 / 36 bars | 3 — No active zone |
| ETHUSD | `nearest_bear_fvg_*` | 2,055 | 135 (6.16%) | 20 | 115 | 8.95 / 16 | 8 / 24 bars | 3 — No active zone |
| XRPUSD | `nearest_bull_ob_*` | 1,250 | 940 (42.92%) | 57 | 883 | 3.25 / 17 | 28 / 154 bars | 3 — No active zone |
| XRPUSD | `nearest_bear_ob_*` | 2,085 | 105 (4.79%) | 21 | 84 | 11.35 / 28 | 5 / 36 bars | 3 — No active zone |
| XRPUSD | `nearest_bull_fvg_*` | 1,360 | 830 (37.90%) | 5 | 825 | 2.05 / 10 | 57 / 67 bars | 3 — No active zone |
| XRPUSD | `nearest_bear_fvg_*` | 2,091 | 99 (4.52%) | 13 | 86 | 7.06 / 17 | 8 / 32 bars | 3 — No active zone |

**Root Cause (zero defects):** During the 2025–2026 downtrending regime, bullish OBs and bullish FVGs sit below spot and get mitigated/invalidated repeatedly (max zero-run up to `154` 4h bars ≈ 25.7 days on `XRPUSD`), while bearish OBs and bearish FVGs sit above spot and stay active (`mean 11–19` bearish OBs). Dropping rows with missing `nearest_*` zones (`strict_all_36`) would discard **35%–49%** of `4h` rows and create severe **downtrend regime-selection bias**. Filling them with `0.0` would falsely encode "price sitting directly on an active zone midpoint." They must remain `NaN`, paired with their existing `active_*_count` columns as explicit absence indicators.

Prefix-only event-history NaNs on `4h` (category 1/2/4 — legitimate wait for first confirmed event):
- `BTCUSD 4h`: `last_swing_high` 14 (0.64%), `last_swing_low` 15 (0.68%), `bars_since_last_bos` 16 (0.73%), `bars_since_last_choch` 22 (1.00%), `bars_since_last_liquidity_sweep` 15 (0.68%)
- `ETHUSD 4h`: `last_swing_high` 9 (0.41%), `last_swing_low` 15 (0.68%), `bars_since_last_bos` 11 (0.50%), `bars_since_last_choch` 24 (1.10%), `bars_since_last_liquidity_sweep` 30 (1.37%)
- `XRPUSD 4h`: `last_swing_high` 8 (0.37%), `last_swing_low` 15 (0.68%), `bars_since_last_bos` 21 (0.96%), `bars_since_last_choch` 57 (2.60%), `bars_since_last_liquidity_sweep` 20 (0.91%)

---

## 8 & 9. Required/Optional Feature Policy & Training Eligibility Implementation

Implemented in [eligibility.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/app/ml/eligibility.py) (`evaluate_training_eligibility`, `get_model_feature_columns`):
- **A. Required quantitative (15):** must all be finite (`notna` and not `inf`).
- **B. Optional structural (21):** 6 always-defined (must be non-NaN), 7 prefix-event (nullable before first event; optional `require_prior_structural_events=True` flag provided), 8 active-zone (`NaN` iff `active_*_count == 0` strictly enforced).
- **C. Identifiers/timestamps (3):** `event_time`, `available_at`, `close_time` — excluded from `get_model_feature_columns()`.
- Also enforces finite/aligned/non-duplicate/strictly-monotonic timestamps, optional `as_of_unix` future cutoff, zero `+inf`/`-inf` across all 36 features, zero mutation/imputation, and deterministic output.
- Helper `get_model_feature_columns(include_non_stationary_prices=False)` omits the 4 raw price levels (`last_swing_high_price`, `last_swing_low_price`, `nearest_bull_ob_mid_price`, `nearest_bear_ob_mid_price`) for scale-invariant training in 26F.

---

## 10. Test Results & Exact Commands

- **Focused readiness, ML, backfill & validator suite:**  
  `pytest -q tests/test_ml_readiness_26e_final.py tests/test_ml_features.py tests/test_ml_features_audit.py tests/test_ml_structural.py tests/test_ml_structural_audit.py tests/test_liquidity_sweep_causality.py tests/test_ml_label_spec.py tests/test_backfill_candles.py tests/test_validate_candles.py`  
  → **`317 passed in 7.93s`** (0 failed, 0 skipped, 0 warnings)
- **Full repository regression suite:**  
  `pytest -q --tb=short`  
  → **`637 passed, 7 skipped, 1 warning in 74.36s`**
  - 7 skips (all expected opt-in external/DB): `DELTA_LIVE_TEST=1` (1), `TEST_DATABASE_URL` (4), `BACKUP_TEST_DATABASE_URL` (2).
  - 1 warning: `StarletteDeprecationWarning` inside `fastapi/testclient.py` (`httpx` vs `httpx2`).

---

## 11 & 12. Before/After SHA-256 Integrity & Backup/Staging Preservation

- **All 12 promoted candle Parquets (`data/candles/*/*.parquet`):** **12/12 IDENTICAL** to initial baseline.
- **`data/candles/manifest.json` (`2d8bc7d7...`) & `coverage_report.json` (`a9d4a4c6...`):** **IDENTICAL** to initial baseline.
- **All 12 promoted feature Parquets (`data/features/*/*.parquet`):** **12/12 IDENTICAL** to initial baseline.
- **`data/features/manifest.json`:** intentionally updated (metadata-only enrichment, all legacy fields preserved): `9227aaf8ca06315bf56eb892215eb08f3ccfe912b19932b92c62cba801e3e79c` → `4cf63f3532ed4e8718494af321e0fb802883a3aa91092895d24c14160d1a1512`.
- **Backups (`data/backups_pre_26b_hf_promotion_20261219T131848Z/`):** 12 candle Parquets present & untouched.
- **Staging (`data/staging_26b_hf/`):** 12 candle + 12 feature Parquets present & untouched.

---

## 13. Remaining Limitations (Non-Blocking for 26F Start)

1. `detect_bos_and_choch` in `app/intelligence/smc.py` has a minor line-64 vs. line-69 docstring discrepancy (oldest unbroken confirmed swing first; causal and prefix-stable).
2. `BTCUSD 4h` has 2 candles with simultaneous opposite-direction liquidity sweeps (deterministic tie-break, arbitrary semantic priority).
3. Delta India actual account fee schedule, XRPUSD/ETHUSD slippage, and worst-case OHLCV fill sensitivity require empirical validation during Task 26F.
4. `4h` has `2,170` eligible rows (`BTCUSD`/`ETHUSD`/`XRPUSD`) — small sample size relative to `15m` (`35,020`) and `1h` (`8,740`); confirm Phase-1 scope (`BTCUSD`/`ETHUSD` at `15m`/`1h`) before training.
5. Offline macOS environment did not run opt-in live Delta WS / PostgreSQL / backup / endurance tests.
6. Cleanup of `data/staging_26b_hf/` and backup directories remains a human decision.

---

## 14. Explicit GO / NO-GO Decision for Task 26F

**DECISION: `GO` for Task 26F (label generation & baseline modeling implementation).**

All data-integrity, pagination, causality, missingness, manifest, label-documentation, and training-eligibility gates are satisfied with reproducible evidence. Task 26F should begin with the label-generation script differential-tested against `tests/ml_label_reference.py` and using `app/ml/eligibility.py` (never dropping rows for legitimate `active_*_count == 0` structural absence, never silently imputing NaNs to zero, and keeping `event_time`/`available_at`/`close_time` out of the model matrix).

**Task 26F has NOT been started. Waiting for human review and approval.**
