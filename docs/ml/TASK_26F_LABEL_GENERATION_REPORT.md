# Task 26F — Causal ML Label Generation Report

**Date:** 2026-12-19  
**Repository:** `/Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine`  
**Branch / HEAD:** `main` @ `aaed2df` (no commits or pushes made)  
**Environment:** macOS, isolated Python `3.12.13` venv — Windows `.venv` untouched.  
**Specification / Pipeline Versions:** `specification_version = "26e.1.0"`, `pipeline_version = "26f.1.0"`  
**Status:** **`COMPLETE` — NO MODEL TRAINING PERFORMED. Task 27 NOT started.**

---

## 1. Executive Summary

Implemented and independently verified the production-quality, causal triple-barrier ML label-generation pipeline for **Phase 1 scope**:
- **Symbols:** `BTCUSD`, `ETHUSD` (no `XRPUSD`)
- **Timeframes:** `15m`, `1h` (no `5m`, no `4h`)
- **Horizon:** Medium (`H_M`) only — `24` bars on `15m` (`6h`), `24` bars on `1h` (`24h`)
- **Outputs:** 4 production label Parquets, 8 purged expanding-window walk-forward split JSONs (`embargo_1H` and `embargo_2H`), 40 sensitivity Parquets + summary JSON, `coverage_report.json`, and `manifest.json` under `data/labels/` (git-ignored).
- **Determinism:** `canonical_content_sha256 = 12eb1be73b0dd0cd10604c22f9ccaf5a324da27861bc2e86c86b710b6d82652e` — repeat generation into an independent directory matched **100% byte-for-byte** across the canonical manifest hash, 4/4 production Parquets, and 8/8 split JSONs.
- **Verification:** `90 passed` in focused labeling/spec tests (`0.86s`); **`655 passed, 7 skipped, 1 warning`** in the full repository regression suite (`71.52s`). All source candles, features, manifests, backups, and staging files remain **byte-for-byte unchanged**.
- **Next-stage Decision (Model Training & Evaluation):** **`GO`** *(note: label distributions alone do NOT prove predictability; baseline comparison against persistence, majority-class, and random-stratified benchmarks is mandatory in the next stage)*.

---

## 2. Design Compliance (`docs/ml/26E_LABEL_DESIGN.md`)

| Requirement | Implementation | Verified |
|---|---|---|
| Three-class target (`LONG=+1`, `SHORT=-1`, `NEUTRAL=0`) | Exact total function over independent `(LONG, SHORT)` outcomes | Differential oracle match (`test_ml_labeling.py`) |
| Entry timing | Strictly `candles[t+1].open` (`entry_time = candles[t+1].time`) | PASS |
| Volatility anchor | `atr_14_norm(t)` with causal `vol_20(t)` fallback (`INVALID_SIGMA` if both unavailable) | PASS |
| Default barrier multipliers | `k_TP = 2.0`, `k_SL = 1.0` | PASS |
| Cost model | `0.0012` round-trip (`0.05%` taker × 2 + `1 bp` slippage × 2); per-row cost guard `k_TP * σ > 1.0 * c` | PASS |
| Gap-through-barrier | Open at/beyond TP → TP at barrier; open at/beyond SL → SL at open (worse fill) | PASS |
| Same-bar collision | Conservative `SL_AMBIGUOUS` (stop-out at barrier); `close_sign` heuristic tested in sensitivity only | PASS |
| `INVALID` vs `NEUTRAL` | Invalid rows carry `label = pd.NA` and explicit `INVALID_*` status, never coerced to `0` | PASS |
| `t1` label availability | `max(close_time(t+1), long_exit_time, short_exit_time)` | PASS |
| Purged walk-forward CV | Feasible 4-fold expanding window (`60%` min train, `4 × 10%` test), purge `t1 < test_start`, embargo `H` & `2H` | PASS |
| Separate label storage | Stored under `data/labels/`, git-ignored; never joined back into feature generation | PASS |

---

## 3. Implemented Modules & Files

- [labeling.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/app/ml/labeling.py) — reusable Python API (`LabelConfig`, `generate_labels`, `build_walk_forward_splits`, `summarize_labels`, `sensitivity_configs_for_timeframe`, `build_label_datasets`).
- [generate_labels.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/scripts/generate_labels.py) — CLI with Phase-1 scope enforcement, structured logging, `--skip-sensitivity`, and atomic writes.
- [test_ml_labeling.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/tests/test_ml_labeling.py) — comprehensive unit, adversarial, causality, leakage, walk-forward, determinism, sensitivity, and oracle differential tests.
- [.gitignore](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/.gitignore) — added `data/labels/`.
- [TASK_26F_LABEL_GENERATION_REPORT.md](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/docs/ml/TASK_26F_LABEL_GENERATION_REPORT.md) — this report.

---

## 4. Label Output Schema (34 Columns)

Every input bar produces exactly one output row preserving stable identity:
- **Identifiers / timing:** `symbol`, `timeframe`, `timestamp` (`event_time`), `available_at`, `horizon`, `entry_time` (`Int64`), `entry_price`, `exit_time` (`Int64`, `= t1`), `t1` (`Int64`), `specification_version`.
- **Targets & outcomes:** `label` (`Int8` nullable: `+1`/`0`/`-1`/`<NA>`), `long_barrier_outcome`, `short_barrier_outcome`, `exit_reason`, `conflict_both_tp` (`bool`), `label_status` (`VALID` or `INVALID_*`).
- **Per-side exit detail (Amendment A5):** `long_exit_offset`, `short_exit_offset`, `long_exit_time`, `short_exit_time`, `long_exit_price`, `short_exit_price`, plus winning-side `exit_price` (`NaN` for `NEUTRAL`/`INVALID`).
- **Returns & cost:** `gross_return_long`, `gross_return_short`, `net_return_long`, `net_return_short`, winning-side `gross_return`, `estimated_cost`, winning-side `net_return`.
- **Volatility & config:** `volatility_anchor`, `volatility_source` (`atr_14_norm`/`vol_20`/`parkinson_20`/`unavailable`), `tp_multiplier`, `sl_multiplier`.

---

## 5. Barrier-Resolution Logic

- Independent LONG (`+1`) and SHORT (`-1`) simulations over bars `t+1 .. t+H`:
  - `open_tp` → `("TP", off, tp)`
  - `open_sl` → `("SL", off, open[b])`
  - `tp_touch and sl_touch` → `("SL_AMBIGUOUS", off, sl)` (default conservative)
  - `sl_touch` → `("SL", off, sl)`
  - `tp_touch` → `("TP", off, tp)`
  - timeout → `("MH", H, close[t+H])`
- Class mapping: `LONG` iff `L=TP ∧ S≠TP`; `SHORT` iff `S=TP ∧ L≠TP`; `NEUTRAL` otherwise (`BOTH_SL`, `SL_AND_MH`, `TIMEOUT_MH`, `AMBIGUOUS_SL`, `BOTH_TP_CONFLICT`).
- Cost guard (`k_TP * σ <= min_tp_cost_multiple * cost`) rejects sub-cost rows as `INVALID_TP_BELOW_COST`. Per Amendment A2, class selection is strictly barrier-based (no return deadband).

---

## 6. Cost Model & Unconditional Return Diagnostics

Assumed round-trip cost `c = 0.0012` (`12 bps` = `0.05%` taker × 2 + `1 bp` slippage × 2).

| Symbol | TF | Med `σ` | TP (`2σ`) | TP/`c` | SL (`1σ`) | SL/`c` | Net BE `p_BE` | Avg Gross L / S | Avg Net L / S |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| BTCUSD | 15m | 0.002783 | 0.557% | 4.64× | 0.278% | 2.32× | **47.71%** | `-0.014%` / `+0.011%` | `-0.134%` / `-0.109%` |
| BTCUSD | 1h  | 0.005880 | 1.176% | 9.80× | 0.588% | 4.90× | **40.14%** | `-0.037%` / `+0.046%` | `-0.157%` / `-0.074%` |
| ETHUSD | 15m | 0.003694 | 0.739% | 6.16× | 0.369% | 3.08× | **44.16%** | `-0.017%` / `+0.017%` | `-0.137%` / `-0.103%` |
| ETHUSD | 1h  | 0.007844 | 1.569% | 13.07× | 0.784% | 6.54× | **38.43%** | `-0.048%` / `+0.072%` | `-0.168%` / `-0.048%` |

- On all directional rows (`LONG` or `SHORT`), `gross_return > 0` and `net_return > 0` hold for **100%** of TP-winning trades (guaranteed by the `INVALID_TP_BELOW_COST` guard).
- Unconditional average **net** return is negative on both LONG and SHORT across all 4 datasets — confirming that blind unconditional entry loses to 12 bps costs and only selective conditional signals can overcome fees/slippage.

---

## 7. Purged Expanding-Window Walk-Forward Split Geometry

Feasible 4-fold geometry (`0.60 + 4 × 0.10 = 1.00`, `shuffled = False`, `post_test_embargo_count = 0`). Purge rule: `t1 < validation_first_available_at`. Embargo rule: `available_at < validation_first_available_at - embargo_seconds`.

| Dataset | Valid | Embargo | Fold 0 (tr / purg / emb_only / val) | Fold 1 | Fold 2 | Fold 3 |
|---|---:|---|---|---|---|---|
| BTCUSD 15m | 34,766 | `1H` (24) | 20,836 / 21 / 3 / 3,476 | 24,312 / 8 / 16 / 3,477 | 27,789 / 10 / 14 / 3,476 | 31,265 / 15 / 9 / 3,477 |
| BTCUSD 15m | 34,766 | `2H` (48) | 20,812 / 21 / 27 / 3,476 | 24,288 / 8 / 40 / 3,477 | 27,765 / 10 / 38 / 3,476 | 31,241 / 15 / 33 / 3,477 |
| BTCUSD 1h  |  8,723 | `1H` (24) | 5,210 / 9 / 15 / 872 | 6,082 / 5 / 19 / 872 | 6,954 / 3 / 21 / 873 | 7,827 / 7 / 17 / 872 |
| BTCUSD 1h  |  8,723 | `2H` (48) | 5,186 / 9 / 39 / 872 | 6,058 / 5 / 43 / 872 | 6,930 / 3 / 45 / 873 | 7,803 / 7 / 41 / 872 |
| ETHUSD 15m | 34,993 | `1H` (24) | 20,972 / 5 / 19 / 3,499 | 24,471 / 17 / 7 / 3,499 | 27,970 / 21 / 3 / 3,500 | 31,470 / 11 / 13 / 3,499 |
| ETHUSD 15m | 34,993 | `2H` (48) | 20,948 / 5 / 43 / 3,499 | 24,447 / 17 / 31 / 3,499 | 27,946 / 21 / 27 / 3,500 | 31,446 / 11 / 37 / 3,499 |
| ETHUSD 1h  |  8,723 | `1H` (24) | 5,210 / 10 / 14 / 872 | 6,082 / 9 / 15 / 872 | 6,954 / 8 / 16 / 873 | 7,827 / 5 / 19 / 872 |
| ETHUSD 1h  |  8,723 | `2H` (48) | 5,186 / 10 / 38 / 872 | 6,058 / 9 / 39 / 872 | 6,930 / 8 / 40 / 873 | 7,803 / 5 / 43 / 872 |

---

## 8 & 9. Production Dataset Counts & Class Distributions (`H_M = 24`)

| Symbol | TF | Total | Valid (%) | Invalid | Feat Eligible | Joined OK | LONG (%) | SHORT (%) | NEUTRAL (%) | Imbalance | Avg Hold | Collisions (%) | Gap TP / SL |
|---|---|---:|---|---:|---:|---:|---|---|---|---:|---:|---|---|
| BTCUSD | 15m | 35,040 | 34,766 (99.22%) | 274 | 35,020 | 34,759 | 10,406 (29.93%) | 10,987 (31.60%) | 13,373 (38.47%) | 1.29 | 9.49 bars | 221 (0.64%) | 37 / 55 |
| BTCUSD | 1h  |  8,760 |  8,723 (99.58%) |  37 |  8,740 |  8,716 |  2,596 (29.76%) |  2,859 (32.78%) |  3,268 (37.46%) | 1.26 | 9.17 bars |  93 (1.07%) |  9 /  9 |
| ETHUSD | 15m | 35,040 | 34,993 (99.87%) |  47 | 35,020 | 34,986 | 10,441 (29.84%) | 11,156 (31.88%) | 13,396 (38.28%) | 1.28 | 9.70 bars | 209 (0.60%) | 62 / 70 |
| ETHUSD | 1h  |  8,760 |  8,723 (99.58%) |  37 |  8,740 |  8,716 |  2,618 (30.01%) |  2,883 (33.05%) |  3,222 (36.94%) | 1.23 | 9.28 bars |  54 (0.62%) |  9 / 14 |

**Exit reason breakdown (valid rows):**
- `BTCUSD 15m`: `SHORT_TP=10,987`, `LONG_TP=10,406`, `BOTH_SL=9,970`, `SL_AND_MH=2,931`, `TIMEOUT_MH=251`, `AMBIGUOUS_SL=221`
- `BTCUSD 1h`:  `SHORT_TP=2,859`, `LONG_TP=2,596`, `BOTH_SL=2,509`, `SL_AND_MH=556`, `TIMEOUT_MH=110`, `AMBIGUOUS_SL=93`
- `ETHUSD 15m`: `SHORT_TP=11,156`, `LONG_TP=10,441`, `BOTH_SL=9,798`, `SL_AND_MH=3,106`, `TIMEOUT_MH=283`, `AMBIGUOUS_SL=209`
- `ETHUSD 1h`:  `SHORT_TP=2,883`, `LONG_TP=2,618`, `BOTH_SL=2,455`, `SL_AND_MH=608`, `TIMEOUT_MH=105`, `AMBIGUOUS_SL=54`

---

## 10. Sensitivity Analysis Results (40 Scenarios under `data/labels/sensitivity/`)

All 6 Task 26E §12 sensitivity dimensions were evaluated (40 Parquets + `sensitivity_summary.json`; embargo `2H` reported in §7 above):

### BTCUSD 15m
| Scenario | H | Valid (%) | LONG % | SHORT % | NEUTRAL % | Ambig | Avg Hold | Net BE |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| `default_baseline` | 24 | 34,766 (99.22%) | 29.93% | 31.60% | 38.47% | 221 | 9.49 | 0.4771 |
| `barrier_1p5_0p75` | 24 | 34,227 (97.68%) | 31.53% | 33.47% | 35.00% | 415 | 6.22 | 0.5230 |
| `barrier_3p0_1p5`  | 24 | 34,960 (99.77%) | 23.72% | 26.30% | 49.99% |  69 | 14.93 | 0.4294 |
| `vol_only_vol20`   | 24 | 33,360 (95.21%) | 31.45% | 33.39% | 35.16% | 722 | 5.16 | 0.5540 |
| `vol_parkinson_20` | 24 | 33,552 (95.75%) | 31.35% | 33.28% | 35.37% | 592 | 5.30 | 0.5477 |
| `horizon_short`    |  8 | 34,782 (99.26%) | 20.32% | 21.77% | 57.91% | 174 | 5.99 | 0.4770 |
| `horizon_long`     | 96 | 34,694 (99.01%) | 32.20% | 33.92% | 33.88% | 228 | 11.25 | 0.4772 |
| `cost_6bps`        | 24 | 35,000 (99.89%) | 29.97% | 31.65% | 38.39% | 224 | 9.47 | 0.4055 |
| `cost_25bps`       | 24 | 31,976 (91.26%) | 29.35% | 31.84% | 38.81% | 213 | 9.65 | 0.6169 |
| `ambiguity_close_sign` | 24 | 34,766 (99.22%) | 30.12% | 31.75% | 38.13% | 0 | 9.49 | 0.4771 |

### BTCUSD 1h
| Scenario | H | Valid (%) | LONG % | SHORT % | NEUTRAL % | Ambig | Avg Hold | Net BE |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| `default_baseline` | 24 | 8,723 (99.58%) | 29.76% | 32.78% | 37.46% |  93 | 9.17 | 0.4014 |
| `barrier_1p5_0p75` | 24 | 8,723 (99.58%) | 30.99% | 33.22% | 35.79% | 200 | 6.32 | 0.4240 |
| `barrier_3p0_1p5`  | 24 | 8,723 (99.58%) | 24.09% | 28.43% | 47.48% |  19 | 14.50 | 0.3787 |
| `vol_only_vol20`   | 24 | 8,704 (99.36%) | 30.63% | 32.73% | 36.64% | 328 | 5.15 | 0.4407 |
| `vol_parkinson_20` | 24 | 8,716 (99.50%) | 30.07% | 33.27% | 36.66% | 264 | 5.59 | 0.4312 |
| `horizon_short`    |  6 | 8,741 (99.78%) | 15.84% | 18.45% | 65.70% |  66 | 4.88 | 0.4013 |
| `horizon_long`     | 72 | 8,675 (99.03%) | 32.58% | 34.02% | 33.41% |  93 | 10.26 | 0.4015 |
| `cost_6bps`        | 24 | 8,723 (99.58%) | 29.76% | 32.78% | 37.46% |  93 | 9.17 | 0.3673 |
| `cost_25bps`       | 24 | 8,715 (99.49%) | 29.71% | 32.81% | 37.49% |  93 | 9.18 | 0.4750 |
| `ambiguity_close_sign` | 24 | 8,723 (99.58%) | 30.07% | 33.08% | 36.85% | 0 | 9.17 | 0.4014 |

### ETHUSD 15m
| Scenario | H | Valid (%) | LONG % | SHORT % | NEUTRAL % | Ambig | Avg Hold | Net BE |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| `default_baseline` | 24 | 34,993 (99.87%) | 29.84% | 31.88% | 38.28% | 209 | 9.70 | 0.4416 |
| `barrier_1p5_0p75` | 24 | 34,930 (99.69%) | 31.68% | 32.88% | 35.44% | 404 | 6.36 | 0.4776 |
| `barrier_3p0_1p5`  | 24 | 35,003 (99.89%) | 23.85% | 26.51% | 49.64% |  53 | 15.05 | 0.4055 |
| `vol_only_vol20`   | 24 | 34,510 (98.49%) | 31.30% | 32.94% | 35.76% | 780 | 5.06 | 0.5084 |
| `vol_parkinson_20` | 24 | 34,781 (99.26%) | 31.57% | 32.87% | 35.57% | 565 | 5.46 | 0.4966 |
| `horizon_short`    |  8 | 35,009 (99.91%) | 20.03% | 21.65% | 58.32% | 169 | 6.03 | 0.4416 |
| `horizon_long`     | 96 | 34,921 (99.66%) | 32.29% | 34.01% | 33.70% | 209 | 11.58 | 0.4418 |
| `cost_6bps`        | 24 | 35,003 (99.89%) | 29.85% | 31.87% | 38.28% | 209 | 9.70 | 0.3875 |
| `cost_25bps`       | 24 | 34,055 (97.19%) | 29.59% | 32.04% | 38.37% | 205 | 9.77 | 0.5554 |
| `ambiguity_close_sign` | 24 | 34,993 (99.87%) | 29.98% | 32.08% | 37.94% | 0 | 9.70 | 0.4416 |

### ETHUSD 1h
| Scenario | H | Valid (%) | LONG % | SHORT % | NEUTRAL % | Ambig | Avg Hold | Net BE |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| `default_baseline` | 24 | 8,723 (99.58%) | 30.01% | 33.05% | 36.94% |  54 | 9.28 | 0.3843 |
| `barrier_1p5_0p75` | 24 | 8,723 (99.58%) | 31.22% | 33.73% | 35.06% | 139 | 6.42 | 0.4013 |
| `barrier_3p0_1p5`  | 24 | 8,723 (99.58%) | 25.35% | 29.02% | 45.64% |  14 | 14.42 | 0.3673 |
| `vol_only_vol20`   | 24 | 8,716 (99.50%) | 30.94% | 33.50% | 35.56% | 290 | 5.17 | 0.4155 |
| `vol_parkinson_20` | 24 | 8,717 (99.51%) | 31.67% | 33.72% | 34.61% | 195 | 5.74 | 0.4065 |
| `horizon_short`    |  6 | 8,741 (99.78%) | 16.47% | 18.97% | 64.56% |  45 | 4.89 | 0.3843 |
| `horizon_long`     | 72 | 8,675 (99.03%) | 32.70% | 34.40% | 32.90% |  54 | 10.51 | 0.3844 |
| `cost_6bps`        | 24 | 8,723 (99.58%) | 30.01% | 33.05% | 36.94% |  54 | 9.28 | 0.3588 |
| `cost_25bps`       | 24 | 8,723 (99.58%) | 30.01% | 33.05% | 36.94% |  54 | 9.28 | 0.4396 |
| `ambiguity_close_sign` | 24 | 8,723 (99.58%) | 30.28% | 33.17% | 36.56% | 0 | 9.28 | 0.3843 |

*Key insight:* `atr_14_norm` yields **3–4× fewer ambiguous intrabar collisions** than `vol_20` or `parkinson_20`, validating it as the default anchor. Under `close_sign` heuristic, class percentages shift by only `0.15%–0.61%`.

---

## 11. Exclusion & Invalid-Gap Statistics

- `INVALID_GAP_IN_HORIZON`: **`0` (`0.000%`)** across ALL 4 production datasets and ALL 40 sensitivity runs (Task 26B-HF repair completely eliminated gap losses).
- `INVALID_SIGMA`: exactly `13` warm-up rows per dataset (`atr_14_norm` NaN through index 12, `vol_20` NaN through index 19).
- `INVALID_PARTIAL_HORIZON`: exactly `24` trailing rows per dataset (`H_M = 24`).
- `INVALID_TP_BELOW_COST`: `237` rows on `BTCUSD 15m` (`0.68%`), `10` rows on `ETHUSD 15m` (`0.03%`), `0` on `BTCUSD 1h` / `ETHUSD 1h` (default `12 bps`).

---

## 12 & 13. Causality, Leakage & Regression Results

- **Focused labeling + spec suite:** `pytest -q tests/test_ml_labeling.py tests/test_ml_label_spec.py` → **`90 passed in 0.86s`** (includes full row-by-row differential check against `tests/ml_label_reference.py`, future-bar perturbation beyond `t+H`, prefix equivalence, collision/gap/conflict/cost-guard, purge & embargo).
- **Full repository regression suite:** `pytest -q --tb=short` → **`655 passed, 7 skipped, 1 warning in 71.52s`**.
  - All 7 skips are expected opt-in external/DB tests (`DELTA_LIVE_TEST=1`, `TEST_DATABASE_URL`, `BACKUP_TEST_DATABASE_URL`).
  - 1 warning: `StarletteDeprecationWarning` inside `fastapi/testclient.py`.

---

## 14. SHA-256 Integrity Verification

- **Production label outputs (`data/labels/`):**
  - `BTCUSD/15m/H_24_tp2.0_sl1.0.parquet`: `839bd351423557199dfecc2621ad049f08fc8f4c5119b493c8ed4f3783e5c804`
  - `BTCUSD/1h/H_24_tp2.0_sl1.0.parquet`:  `4c31f3e5c93dac4e3f5060b583a33250e1776a6570c68a8eef715641d3e83a4c`
  - `ETHUSD/15m/H_24_tp2.0_sl1.0.parquet`: `c314979e183130edb1b93053995a76f7de6d7d8fb1ef50751fee7b59641dce93`
  - `ETHUSD/1h/H_24_tp2.0_sl1.0.parquet`:  `9b179074b2241725647049ae7085629213e55e44c1ae6abc6c0b80fde5586b65`
  - `manifest.json`: `0be324258798a45719ba7f4d449942e8d20bfc92893d0320e10e9f5767a762b0`
  - `canonical_content_sha256`: `12eb1be73b0dd0cd10604c22f9ccaf5a324da27861bc2e86c86b710b6d82652e` (**100% reproduced across independent rerun**)
  - `coverage_report.json`: `16306ed7854ed09bb3faa401f7f5d0f565659cdf31298778b11818102e0d1019`
- **Source datasets:** All 12 `data/candles/*/*.parquet`, all 12 `data/features/*/*.parquet`, `data/candles/manifest.json` (`2d8bc7d7...`), and `data/features/manifest.json` (`4cf63f35...`) are **100% SHA-256 identical** to preflight baseline.
- **Backups & staging:** 12 backup candle Parquets, 12 staged candle Parquets, and 12 staged feature Parquets remain intact and untouched.

---

## 15 & 16. Limitations & Remaining Blockers

- **Non-blocking limitations:**
  1. OHLCV fill assumptions (exact barrier fill on limit TP / stop SL; gap-open fill on gap-through SL) cannot model tick-level intrabar queues or order-book slippage.
  2. Delta India account-specific fee tiers and realized slippage require empirical confirmation before live deployment.
  3. Phase 1 covers 1 year (2025–2026, predominantly downtrending); out-of-regime generalization (strong bull / chop) is unproven until more regimes accumulate.
  4. `XRPUSD`, `5m`, and `4h` remain intentionally out of Phase 1 scope.
  5. Balanced label distributions do **not** imply predictive signal.
- **Blockers for next ML stage:** **None.**

---

## 17. Explicit GO / NO-GO Decision for Next Stage (Model Training & Evaluation)

**DECISION: `GO`**

The Phase 1 label datasets, purged expanding-window walk-forward splits, sensitivity benchmarks, and manifests are complete, deterministic, causally verified, and reconciled against unchanged source datasets. The next stage (baseline model training and out-of-sample evaluation) may proceed upon human approval, using `app/ml/eligibility.py` for row/column filtering, the precomputed split JSONs under `data/labels/splits/`, and mandatory comparison against persistence, majority-class, and random-stratified baselines.

**No models were trained. Waiting for human review and approval.**
