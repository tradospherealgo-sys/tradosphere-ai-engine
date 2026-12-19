# Task 26D + 26E Independent Verification & Remediation Report

**Audit Date:** 2026-12-19  
**Repository:** `/Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine`  
**Branch / HEAD:** `main` @ `aaed2df` (uncommitted working-tree changes preserved; no commits or pushes made)  
**Environment:** macOS, isolated Python `3.12.13` venv (`pandas==2.3.3`, `pyarrow==21.0.0`, `numpy==2.5.5`, `pytest==9.2.0`, `fastapi==0.168.1`) — Windows `.venv` untouched.  
**Scope:** Independent verification and in-scope remediation through Task 26E only. **Task 26F was NOT started.**

---

## 1. Executive Verdict

**Overall Verdict: `CONDITIONAL PASS`**

| Component | Verdict | Summary |
|---|---|---|
| Task 26C — Quantitative Features (15) | **CONDITIONAL PASS** | Independently verified against plain-Python oracle on synthetic + real data; causally safe. Remediated non-finite input validation, `pct_change(fill_method=None)`, and `volume_mean_20` description. Known limitation: Wilder `atr_14` EWM carries gap TR past the 14-bar `nan_on_gap` mask (max `3.94%` on `XRPUSD 5m` due to upstream pagination gaps). |
| Task 26D — Structural & SMC Features (21) | **CONDITIONAL PASS** | All 21 features (including liquidity sweeps using `sweep_lookback_bars=None`) are causally safe and prefix-stable on synthetic regimes and real candles. Remediated unsorted/duplicate/non-finite input handling and bad-resolution check. Known limitations: `detect_bos_and_choch` oldest-vs-most-recent docstring mismatch; SMC does not break across missing-bar gaps; simultaneous opposite-direction sweep tie-break order. |
| 12 Feature Parquet Datasets & Reproducibility | **CONDITIONAL PASS** | All 12 files (`BTCUSD`, `ETHUSD`, `XRPUSD` × `5m`, `15m`, `1h`, `4h`) pass schema, ordering, uniqueness, finiteness, manifest, and **12/12 byte-for-byte SHA-256 regeneration reproducibility**. Conditional because upstream `data/candles/` contains deterministic single-bar pagination gaps from Task 26B (`scripts/backfill_candles.py`, `MAX_ROWS_PER_PAGE = 1800`). |
| Task 26E — Label Design (`docs/ml/26E_LABEL_DESIGN.md`) | **CONDITIONAL PASS** | Original prose contained critical errors (6× vs 2.44× cost ratio, 33% vs 60.7% net break-even, missing 3×3/4×4 class cells, inverted gap-fill text, infeasible 60%+5×10% CV geometry, embargo conflict, deadband contradiction, misattributed 58 gaps). All superseded by the new `## 26D/26E audit amendments` section matching `tests/ml_label_reference.py`. |
| Causality & Leakage Verification | **PASS** | Zero look-ahead or leakage defects found across all 36 ML features, MTF as-of alignment, and the amended Task 26E oracle. |
| Integration & Regression Suite | **PASS** | Focused ML + integration tests: **307 passed, 1 skipped**. Full regression suite after fixes: **597 passed, 7 skipped, 1 warning**. All 7 skips are expected opt-in live/PostgreSQL tests. |
| Live Exchange / DB / Endurance Tests | **BLOCKED** (not executed) | Not run in this offline macOS audit environment (PostgreSQL URLs and `DELTA_LIVE_TEST=1` unset; Windows `.venv` not executable on macOS). |

No critical causality or leakage defect remains in the 36 ML features or the amended Task 26E specification. Proceeding to Task 26F is **not recommended until human review approves** fixing the Task 26B pagination gap bug (or explicitly accepting `INVALID_GAP_IN_HORIZON` dropping up to `7.95%` of `5m` rows at `H=144`).

---

## 2. Initial Repository State

Recorded prior to any edits (all existing changes preserved verbatim):

- **Branch:** `* main` (tracking `origin/main`)
- **Recent commits:**
  - `aaed2df` Build complete Tradosphere AI engine
  - `19128f4` first commit
  - `72b736a` chore: establish Tradosphere AI foundation
- **Modified tracked files:**
  - `.gitignore` (+6 lines ignoring `data/candles/` and `data/features/`)
  - `app/main.py` (+32 lines wiring `intelligence_router` and `DeltaMarketFeedClient` / `LiveOrderFlowService` lifecycle)
  - `app/strategy/swings.py` (53 lines diff: `lookback_bars: int | None = 20`, full-scan `lookback_bars=None` mode, O(dist) loop rewrite)
  - `requirements-dev.txt` (+7 lines adding `pandas>=2.2,<3.0` and `pyarrow>=16.0,<22.0`)
- **Untracked files/directories:**
  - `app/api/intelligence.py`, `app/exchange/delta_market_feed.py`, `app/intelligence/`, `app/ml/`
  - `data/` (contains ignored `data/candles/`, `data/features/`, plus unignored `data/features_pre_26audit_backup/`)
  - `docs/` (`docs/ml/26E_LABEL_DESIGN.md`)
  - `scripts/backfill_candles.py`, `scripts/build_features.py`, `scripts/validate_candles.py`
  - `tests/ml_label_reference.py`, `tests/test_app_live_order_flow_wiring.py`, `tests/test_backfill_candles.py`, `tests/test_delta_market_feed.py`, `tests/test_intelligence.py`, `tests/test_liquidity_sweep_causality.py`, `tests/test_ml_features.py`, `tests/test_ml_features_audit.py`, `tests/test_ml_label_spec.py`, `tests/test_ml_structural.py`, `tests/test_ml_structural_audit.py`, `tests/test_validate_candles.py`
- **Ignored top-level paths present:** `.claude/`, `.env`, `.pytest_cache/`, `.runtime/`, `.venv/`, `backups/`, `data/candles/`, `data/features/`, `frontend/dist/`, `frontend/node_modules/`, `logs/`, `node_modules/`, `scripts/setup_postgres.ps1.bak`, `__pycache__/` dirs.
- **Unmodified protected artifacts:** `.env`, credentials, database, private APIs, live trading code, Windows `.venv`, `data/candles/`, `data/features/`.

---

## 3. Files Inspected and Modified

### Inspected (read-only)
- ML package: `app/ml/__init__.py`, `app/ml/features.py`, `app/ml/alignment.py`, `app/ml/dataset.py`, `app/ml/structural.py`
- Strategy & Intelligence: `app/strategy/swings.py`, `app/strategy/setup_generator.py`, `app/intelligence/__init__.py`, `app/intelligence/smc.py`, `app/intelligence/market_structure.py`, `app/intelligence/fusion.py`, `app/intelligence/volume.py`, `app/intelligence/order_flow.py`, `app/intelligence/live_order_flow.py`, `app/intelligence/schemas.py`
- API & Exchange: `app/api/intelligence.py`, `app/api/market_data.py`, `app/exchange/delta_market_feed.py`, `app/exchange/delta_rest.py`, `app/main.py`
- Scripts & Config: `scripts/build_features.py`, `scripts/backfill_candles.py`, `requirements.txt`, `requirements-dev.txt`, `README.md`
- Docs & Data Metadata: `docs/ml/26E_LABEL_DESIGN.md`, `data/features/manifest.json`, `data/candles/manifest.json`, `data/candles/coverage_report.json`, `data/candles/_reconciled.json`
- Tests: `tests/test_ml_features.py`, `tests/test_ml_features_audit.py`, `tests/test_ml_structural.py`, `tests/test_ml_structural_audit.py`, `tests/test_liquidity_sweep_causality.py`, `tests/test_ml_label_spec.py`, `tests/ml_label_reference.py`, `tests/test_intelligence.py`, `tests/test_app_live_order_flow_wiring.py`

### Modified during remediation (in scope only)
- [features.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/app/ml/features.py) — reject non-finite inputs, pass `fill_method=None` to `pct_change`, clarify `volume_mean_20` description
- [structural.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/app/ml/structural.py) — validate `resolution`, reject non-finite inputs, sort by `time`, reject duplicate `time`
- [26E_LABEL_DESIGN.md](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/docs/ml/26E_LABEL_DESIGN.md) — replaced premature `PASS` verdict with `CONDITIONAL PASS` and added `## 26D/26E audit amendments`
- [test_ml_features_audit.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/tests/test_ml_features_audit.py) — added non-finite input and `volume_mean_20` description regression tests
- [test_ml_structural_audit.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/tests/test_ml_structural_audit.py) — added unsorted input, duplicate time, non-finite input, and unsupported resolution regression tests
- [26D_26E_INDEPENDENT_VERIFICATION_REPORT.md](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/docs/ml/26D_26E_INDEPENDENT_VERIFICATION_REPORT.md) — this report

*Zero Parquet files, manifest files, raw candle files, `.env`, DB, or Windows `.venv` files were modified.*

---

## 4. Task 26C Findings (Quantitative Features)

1. **Independent Oracle Check:** All 15 features match an independent plain-Python (no pandas rolling/ewm) oracle in `tests/test_ml_features_audit.py` on synthetic series (with and without gaps and zero-volume bars) and real candles (`BTCUSD 4h`, `ETHUSD 1h`, `XRPUSD 15m`) to `rtol=1e-9, atol=1e-12` with identical NaN masks.
2. **Current-candle inclusion/exclusion:**
   - `rvol_20` and `volume_mean_20` use `volume.shift(1).rolling(20, min_periods=20).mean()` — strictly prior 20 bars, excluding current bar `t`.
   - Zero trailing volume yields `NaN` (not `inf`); verified across all 10 zero-trailing-volume bars in `BTCUSD 5m`.
   - Zero-range candles (`high == low`) yield `0.0` for `body_ratio`, `upper_wick_ratio`, `lower_wick_ratio`, `hl_range_pct` via `_EPS = 1e-12` (verified on 147 zero-range rows in `BTCUSD 5m` and 416 in `XRPUSD 5m`). Non-zero-range candles satisfy `body_ratio + upper_wick_ratio + lower_wick_ratio ≈ 1.0` (`4h` max error `1.17e-14` BTC, `2.78e-13` ETH, `3.03e-10` XRP).
3. **Timestamp & MTF Alignment:**
   - `event_time` = bar open (unix sec UTC); `available_at` = `event_time + resolution_seconds`; `close_time` = UTC datetime matching `available_at`.
   - `align_mtf` uses `pd.merge_asof(..., direction="backward", allow_exact_matches=True)` on `available_at`, preventing open higher-TF bars from leaking into lower-TF rows, with staleness cap `staleness_multiplier * higher_tf_step` (default `3×`). Verified brute-force and under future higher-TF perturbation.
   - Minor note: `align_mtf` does not validate duplicate/NaN `available_at` and intentionally retains `available_at__<tf>` even when feature columns are nulled due to staleness.
4. **Defects Found & Fixed:**
   - **C1 (FIXED):** `_validate_input` accepted `NaN` and `inf` values in OHLCV (`NaN <= 0` evaluates `False`). Passing `NaN` close caused `close.pct_change(1)` to silently forward-fill and emit `ret_1 = 0.0` (with pandas `FutureWarning`). Passing `inf` high emitted `hl_range_pct = inf`. Fixed by validating `np.isfinite(...)` on all 6 required columns and passing `fill_method=None`.
   - **C2 (FIXED):** `FEATURE_DEFINITIONS["volume_mean_20"].description` read `"20-bar mean of volume"`, omitting exclusion of bar `t`. Updated to `"20-bar mean of volume (prior 20 bars, excluding t)"`.
5. **Known Limitations (not changed to preserve published 26C contract):**
   - **C3 (`atr_14` post-gap Wilder EWM carryover):** `nan_on_gap` masks bars `i..i+13` after a gap, but `tr.ewm(alpha=1/14, adjust=False)` retains `(13/14)^14 ≈ 35.4%` of the gap-bridging `TR` on recovery bar `i+14`. Measured relative difference vs. replacing gap `TR` with `high - low`:
     - `BTCUSD 5m`: max `3.51%`, p99 `0.063%`, `149` rows `>1%`, `874` rows `>0.1%`
     - `ETHUSD 5m`: max `2.99%`, p99 `0.076%`, `108` rows `>1%`, `940` rows `>0.1%`
     - `XRPUSD 5m`: max `3.94%`, p99 `0.118%`, `150` rows `>1%`, `1118` rows `>0.1%`
     - `BTCUSD 15m`: max `2.26%` (`29` rows `>1%`); `ETHUSD 15m`: `2.19%` (`19`); `XRPUSD 15m`: `1.69%` (`25`); `1h`: max `0.36%`–`0.99%` (`0` rows `>1%`); `4h`: `0.00%`.
     - Resolving the upstream pagination gaps in Task 26B removes the trigger entirely.
   - **C4 (`dataset.py` manifest completeness):** `data/features/manifest.json` lists `feature_definitions` for the 15 quantitative features only and omits metadata definitions for the 21 structural features.
   - **C5 (Minor over-taint):** `nan_on_gap` with `lookback_bars=20` conservatively taints 1 extra bar on `hl_range_mean_20` (bars `i-19..i` only span 19 intervals) and checks interval `i` on `volume_mean_20` (conservative, never leaky).

---

## 5. Task 26D Findings (Structural, SMC & Liquidity Sweeps)

### Liquidity-Sweep Causality Investigation (Critical)
- **Root Cause:** `detect_liquidity_sweeps` defaults to `lookback_bars=20` (and `build_smc_report` defaults to `sweep_lookback_bars=50`), computing `start_idx = max(0, total - lookback_bars)`. That window is **anchored to the end of the series**, so the reported sweep history depends on where the dataset ends — **NOT prefix-stable**.
  - On real `BTCUSD 4h` (2,188 bars): `lookback_bars=50` returns **4** sweeps and **fails** prefix equivalence at bar `1000` (`False`).
  - With `lookback_bars=None` (full-series scan): `BTCUSD 4h` returns **207** sweeps and **passes** prefix equivalence at bar `1000` (`True`).
- **Verification of Working-Tree Rewrite (`app/strategy/swings.py`):**
  - Differential oracle test (`test_rewrite_matches_legacy_detector_exactly`) confirms the rewritten O(dist) loop matches the legacy git HEAD detector identically across 6 seeds × 5 lookbacks × 3 tolerance configs (including `min_penetration_pct > 0` and `reclaim_tolerance_pct > 0`).
  - Prefix equivalence (`lookback_bars=None`) passes across 8 synthetic seeds × 4 cuts (`150, 300, 450, 600`), 4 adversarial perturbation seeds, and real candles (`BTCUSD 4h`, `ETHUSD 1h`, `XRPUSD 15m`).
  - `app/ml/structural.py` passes `sweep_lookback_bars=None`, so **both ML sweep features are genuinely causal and prefix-stable**.
  - Live callers (`fusion.py`, `setup_generator.py`, `market_data.py`) retain their end-anchored defaults intentionally for "recent sweeps" queries; any future historical/backtest caller MUST pass `sweep_lookback_bars=None` / `lookback_bars=None`.

### Other Task 26D Checks
- **Comparison against `data/features_pre_26audit_backup/`:** 28 columns changed between pre-audit backup and current `data/features/` (`BTCUSD 4h/1h/5m`), confirming earlier fixes D1–D8 (direction strings `"bullish"`/`"bearish"`, `lookback_bars=None`, OB break-close availability, mitigation `+step`, `bars_since_*` in bars, CHoCH trend flip, `rvol_20` zero-volume NaN, and `nan_on_gap`).
- **Order-block availability:** Confirmed `confirmed_at = brk.break_candle_close_time.timestamp()`, never `origin_close_time`.
- **Mitigation / invalidation timing:** Engine stores candle open time; adapter shifts by `+step` so zones remain active through the prior bar close and drop strictly at the mitigating/invalidating candle's close.
- **Defects Found & Fixed:**
  - **S1 (FIXED):** `build_structural_features` did not validate `resolution in _STEP`, did not check `NaN`/`inf`, did not check duplicate `time`, and **did not sort `candles_df` by `time`** (verified unsorted input produced non-monotonic `available_at`). Fixed to validate, reject non-finite/duplicate inputs, and sort chronologically before building `NormalizedCandle` objects.
- **Known Limitations (documented, not altered):**
  - **S2 (`detect_bos_and_choch` docstring contradiction):** `app/intelligence/smc.py` line 64 states `"most recent confirmed opposite-side swing extreme"`, whereas code iterates `sorted_swings` ascending (oldest unbroken confirmed swing first), matching line 69 (`"first encountered in time-sorted swing order"`). Causal and prefix-stable, but semantics differ from line 64.
  - **S3 (SMC across missing-bar gaps):** Unlike `app/api/market_data.py` (which checks `not has_internal_gap`), `detect_confirmed_swings`, `detect_fair_value_gaps`, and `detect_order_blocks` operate on adjacent array elements even across missing bars.
  - **S4 (`last_liquidity_sweep_direction` simultaneous opposite-direction sweeps):** Real `BTCUSD 4h` data contains **2** candles where both a swing high and a swing low are swept on the same bar (out of 165 sweep candles, 32 multi-sweep). Python's stable sort preserves `swings` order (high before low at same `bar_index`), so the last event overwrites `last_sign`. Deterministic and prefix-stable, though arbitrary semantically. Note also sign convention: `+1` = up-sweep (swing high swept, bearish reclaim), `-1` = down-sweep (swing low swept, bullish reclaim).
  - **S5 (`bars_since_*` units across gaps):** Uses calendar seconds `(ct - last_ts) / step` rather than observed bar index difference (matches docstring).

---

## 6. Task 26E Mathematical Review (`docs/ml/26E_LABEL_DESIGN.md`)

Independently checked every equation, table, edge case, and CV formula. The following **11 defects** were found in the original design prose and remediated via `## 26D/26E audit amendments` (matching `tests/ml_label_reference.py`):

1. **Wrong 5m cost ratio (§4.3):** Claimed `TP = 0.29%` is `"six times c"` for `c = 0.0012`. Actual: `0.00292 / 0.0012 = 2.44×` (`c/TP = 41.1%`). SL distance (`1.0σ = 0.146%`) was omitted entirely: `SL/c = 1.22×` (`c/SL = 82.1%`). Full 3-symbol × 4-TF table computed from actual Parquet medians:
   - `BTCUSD`: `5m` TP `2.44×` / SL `1.22×` / net BE `60.7%`; `15m` TP `4.61×` / SL `2.31×` / net BE `47.8%`; `1h` TP `9.81×` / SL `4.90×` / net BE `40.1%`; `4h` TP `19.89×` / SL `9.95×` / net BE `36.7%`.
   - `ETHUSD`: `5m` TP `3.27×` / SL `1.63×` / net BE `53.7%`; `15m` TP `6.15×` / SL `3.08×` / net BE `44.2%`; `1h` TP `13.08×` / SL `6.54×` / net BE `38.4%`; `4h` TP `27.17×` / SL `13.59×` / net BE `35.8%`.
   - `XRPUSD`: `5m` TP `3.39×` / SL `1.70×` / net BE `53.0%`; `15m` TP `6.40×` / SL `3.20×` / net BE `43.7%`; `1h` TP `13.59×` / SL `6.79×` / net BE `38.2%`; `4h` TP `28.68×` / SL `14.34×` / net BE `35.7%`.
2. **Wrong net-of-cost break-even hit rate (§3.3):** Claimed `"near 33%"` (gross 0-cost `1/(1+2)`). Net of 12 bps cost, `p_BE = (SL + c)/(TP + SL)` ranges from `60.7%` (`BTCUSD 5m`) to `35.7%` (`XRPUSD 4h`).
3. **Incomplete class-resolution table (§3.1):** Omitted `(SL, SL)`, `(SL, MH)`, `(MH, SL)`, `(TP, MH)`, `(MH, TP)`, and `SL_AMBIGUOUS` combinations; inaccurately stated `(TP, TP)` is universally impossible (possible when `k_TP < k_SL`). Amended to a total 4×4 function: `LONG` iff `L=TP ∧ S≠TP`; `SHORT` iff `S=TP ∧ L≠TP`; `NEUTRAL` otherwise.
4. **Inverted gap-through fill wording (§4.2):** Claimed barrier fill is `"optimistic for TP, pessimistic for SL"` on overshoot. For a gap *through* a limit TP, barrier fill is **pessimistic**; for a gap *through* a stop SL, barrier fill is **optimistic**. Amended to open-beyond-TP → barrier price, open-beyond-SL → bar open (worse fill), open-between + both extremes → `SL_AMBIGUOUS`.
5. **Wrong gap root-cause attribution (§5.2):** Claimed `"58 confirmed exchange-wide gaps at 5m"`. Verified in §8 below that **every single gap across all 12 files** sits at exact 0-based offset `1799`, spacing `1800` (`MAX_ROWS_PER_PAGE = 1800` in `scripts/backfill_candles.py`).
6. **Gap skipping vs. `INVALID_GAP_IN_HORIZON` (§5.2 vs. §5.5):** Amended so any missing bar inside `[t, t+H]` marks the row `INVALID_GAP_IN_HORIZON` (`valid=False, cls=None`), strictly separated from valid `NEUTRAL`. Note impact on current `BTCUSD` candles:
   - `5m`: `H=12` → `696` (`0.66%`), `H=36` → `2,088` (`1.99%`), `H=144` → `8,352` (`7.95%`).
   - `15m`: `H=8` → `152` (`0.43%`), `H=24` → `456` (`1.30%`), `H=96` → `1,824` (`5.21%`).
   - `1h`: `H=6` → `24` (`0.27%`), `H=24` → `96` (`1.10%`), `H=72` → `288` (`3.29%`).
   - `4h`: `H=6` → `6` (`0.27%`), `H=18` → `18` (`0.82%`), `H=42` → `42` (`1.92%`).
7. **Ambiguous scalar exit schema & `t1` (§6, §13.2):** Single scalar `exit_*` columns cannot represent two sides exiting on different bars; `exit_reason` conflicted between strings (§6) and `int8` (§13.2). Amended `t1 = max(close(t+1), close(L_exit), close(S_exit))` and recommended per-side columns for 26F.
8. **Infeasible CV fold geometry (§7.3):** `0.60 + 5 × 0.10 = 1.10 > 1.00`. Amended to feasible geometry (e.g., 4×10% after 60%, or 5×8% after 60%).
9. **Contradictory embargo definitions (§7.1 vs. §7.3):** Expanding-window walk-forward has no post-test training rows, and pre-test `t1 < test_start` already enforces an `H+1`-bar gap (making `embargo <= (H+1)*step` redundant).
10. **Deadband contradiction (§1 vs. §4.4):** Removed unimplemented deadband phrase from `NEUTRAL`.
11. **Cost guard (§4.3):** Changed `k_TP < 1` guard to per-row `k_TP * σ(t) > min_tp_cost_multiple * c`.
12. **Stale reference fixed:** `tests/ml_label_reference.py` referenced section `"26D/26E audit amendments"`, which previously did not exist in `docs/ml/26E_LABEL_DESIGN.md`; it now exists and matches verbatim.

---

## 7. Full 36-Feature Audit Matrix

All features are indexed by `available_at = event_time + step` (bar close, unix sec UTC). Missing-value counts verified against `data/features/manifest.json`.

### Task 26C — Quantitative Features (15)

| # | Feature | Formula / Method | Source | Lookback | Available At | Missing Behaviour | Causality | Training Approved |
|---|---|---|---|---:|---|---|---|---|
| 1 | `ret_1` | `close_t / close_{t-1} - 1` | OHLCV `close` | 1 | `t + step` | NaN on warmup & gap | Causal | **YES** |
| 2 | `log_ret_1` | `ln(close_t / close_{t-1})` | OHLCV `close` | 1 | `t + step` | NaN on warmup & gap | Causal | **YES** |
| 3 | `mom_5` | `close_t / close_{t-5} - 1` | OHLCV `close` | 5 | `t + step` | NaN on warmup & gap | Causal | **YES** |
| 4 | `mom_20` | `close_t / close_{t-20} - 1` | OHLCV `close` | 20 | `t + step` | NaN on warmup & gap | Causal | **YES** |
| 5 | `vol_20` | sample std (`ddof=1`) of `ret_1` over `[t-19, t]` | OHLCV `close` | 20 | `t + step` | NaN on warmup & gap | Causal | **YES** |
| 6 | `atr_14` | Wilder EWM(`alpha=1/14, adjust=False, min_periods=14`) of TR | OHLCV `H,L,C` | 14 | `t + step` | NaN on warmup & 14 bars post-gap (EWM carryover after) | Causal | **CONDITIONAL** (post-gap EWM carryover ≤3.94% on 5m) |
| 7 | `atr_14_norm` | `atr_14 / close_t` | OHLCV `H,L,C` | 14 | `t + step` | Same as `atr_14` | Causal | **CONDITIONAL** (same as `atr_14`) |
| 8 | `body_ratio` | `abs(close - open) / (high - low + 1e-12)` | OHLCV `O,H,L,C` | 0 | `t + step` | `0.0` on zero-range bar | Causal | **YES** |
| 9 | `upper_wick_ratio` | `(high - max(open, close)) / (high - low + 1e-12)` | OHLCV `O,H,L,C` | 0 | `t + step` | `0.0` on zero-range bar | Causal | **YES** |
| 10 | `lower_wick_ratio` | `(min(open, close) - low) / (high - low + 1e-12)` | OHLCV `O,H,L,C` | 0 | `t + step` | `0.0` on zero-range bar | Causal | **YES** |
| 11 | `hl_range_pct` | `(high - low) / close_t` | OHLCV `H,L,C` | 0 | `t + step` | `0.0` on zero-range bar | Causal | **YES** |
| 12 | `hl_range_mean_20` | mean of `hl_range_pct` over `[t-19, t]` | OHLCV `H,L,C` | 20 | `t + step` | NaN on warmup & gap | Causal | **YES** |
| 13 | `volume_mean_20` | mean of `volume` over `[t-20, t-1]` (excl. `t`) | OHLCV `volume` | 20 | `t + step` | NaN on warmup & gap | Causal | **YES** |
| 14 | `rvol_20` | `volume_t / volume_mean_20` (`NaN` if mean `<= 0`) | OHLCV `volume` | 20 | `t + step` | NaN on warmup, gap, or 0 trailing vol | Causal | **YES** |
| 15 | `signed_ret_times_rvol` | `sign(ret_1) * rvol_20` | OHLCV `close,volume` | 20 | `t + step` | NaN if `ret_1` or `rvol_20` NaN | Causal | **YES** |

### Task 26D — Structural / SMC Features (21)

| # | Feature | Formula / Method | Source | Lookback | Available At | Missing Behaviour | Causality | Training Approved |
|---|---|---|---|---:|---|---|---|---|
| 16 | `last_swing_high_price` | Latest confirmed fractal swing high (`L=3, R=3`) | `SMCReport.swings` | ≥7 bars | `swing.confirmed_at <= ct` | NaN before 1st confirmed high | Causal | **YES** |
| 17 | `last_swing_low_price` | Latest confirmed fractal swing low (`L=3, R=3`) | `SMCReport.swings` | ≥7 bars | `swing.confirmed_at <= ct` | NaN before 1st confirmed low | Causal | **YES** |
| 18 | `dist_to_last_swing_high_pct` | `(last_sh - close) / close` | Swings + `close` | ≥7 bars | `swing.confirmed_at <= ct` | NaN before 1st confirmed high | Causal | **YES** |
| 19 | `dist_to_last_swing_low_pct` | `(last_sl - close) / close` | Swings + `close` | ≥7 bars | `swing.confirmed_at <= ct` | NaN before 1st confirmed low | Causal | **YES** |
| 20 | `bars_since_last_bos` | `(ct - last_bos_close) / step` | `structure_events` (`BOS`) | ≥7 bars | `break_candle_close_time <= ct` | NaN before 1st BOS | Causal | **CONDITIONAL** (oldest-swing break rule; gap-naive) |
| 21 | `bars_since_last_choch` | `(ct - last_choch_close) / step` | `structure_events` (`CHoCH`) | ≥7 bars | `break_candle_close_time <= ct` | NaN before 1st CHoCH | Causal | **CONDITIONAL** (same) |
| 22 | `structural_trend` | `+1` bullish / `-1` bearish last BOS or CHoCH, `0` none | `structure_events` | ≥7 bars | `break_candle_close_time <= ct` | `0.0` before 1st break | Causal | **CONDITIONAL** (same) |
| 23 | `active_bull_ob_count` | Count of active unmitigated/uninvalidated bull OBs | `order_blocks` | ≥7+LB | `break_close <= ct < min(mit,inv)+step` | `0.0` when none active | Causal | **YES** |
| 24 | `active_bear_ob_count` | Count of active unmitigated/uninvalidated bear OBs | `order_blocks` | ≥7+LB | `break_close <= ct < min(mit,inv)+step` | `0.0` when none active | Causal | **YES** |
| 25 | `nearest_bull_ob_dist_pct` | `(nearest_mid - close) / close` | `order_blocks` + `close` | ≥7+LB | Same as #23 | NaN when count=0 (up to 42.96% on `XRPUSD 4h`) | Causal | **CONDITIONAL** (high NaN rate on 4h; handle missingness) |
| 26 | `nearest_bear_ob_dist_pct` | `(nearest_mid - close) / close` | `order_blocks` + `close` | ≥7+LB | Same as #24 | NaN when count=0 | Causal | **CONDITIONAL** (same) |
| 27 | `nearest_bull_ob_mid_price` | Midpoint `(low+high)/2` of nearest active bull OB | `order_blocks` | ≥7+LB | Same as #23 | NaN when count=0 | Causal | **CONDITIONAL** (non-stationary price level; use dist_pct for ML) |
| 28 | `nearest_bear_ob_mid_price` | Midpoint `(low+high)/2` of nearest active bear OB | `order_blocks` | ≥7+LB | Same as #24 | NaN when count=0 | Causal | **CONDITIONAL** (non-stationary price level) |
| 29 | `active_bull_fvg_count` | Count of active unmitigated bull FVGs | `fair_value_gaps` | 3 bars | `confirmed_at <= ct < mit+step` | `0.0` when none active | Causal | **YES** |
| 30 | `active_bear_fvg_count` | Count of active unmitigated bear FVGs | `fair_value_gaps` | 3 bars | `confirmed_at <= ct < mit+step` | `0.0` when none active | Causal | **YES** |
| 31 | `nearest_bull_fvg_dist_pct` | `(nearest_mid - close) / close` | `fair_value_gaps` + `close` | 3 bars | Same as #29 | NaN when count=0 | Causal | **YES** |
| 32 | `nearest_bear_fvg_dist_pct` | `(nearest_mid - close) / close` | `fair_value_gaps` + `close` | 3 bars | Same as #30 | NaN when count=0 | Causal | **YES** |
| 33 | `nearest_bull_fvg_size_pct` | `(high - low) / close` of nearest active bull FVG | `fair_value_gaps` + `close` | 3 bars | Same as #29 | NaN when count=0 | Causal | **YES** |
| 34 | `nearest_bear_fvg_size_pct` | `(high - low) / close` of nearest active bear FVG | `fair_value_gaps` + `close` | 3 bars | Same as #30 | NaN when count=0 | Causal | **YES** |
| 35 | `bars_since_last_liquidity_sweep` | `(ct - last_sweep_close) / step` (`lookback_bars=None`) | `liquidity_sweeps` | ≥7 bars | `sweep_candle_close_time <= ct` | NaN before 1st sweep | Causal | **YES** |
| 36 | `last_liquidity_sweep_direction` | `+1` up-sweep (`bearish` reclaim), `-1` down-sweep (`bullish` reclaim), `0` none | `liquidity_sweeps` | ≥7 bars | `sweep_candle_close_time <= ct` | `0.0` before 1st sweep | Causal | **CONDITIONAL** (same-bar tie-break on 2 `BTCUSD 4h` bars) |

*Historical order-flow features:* **None emitted** (`historical_order_flow="unavailable"` in manifest).

---

## 8. Dataset Integrity and Reproducibility Results

All 12 datasets (`BTCUSD`, `ETHUSD`, `XRPUSD` × `5m`, `15m`, `1h`, `4h`) were checked independently and fully regenerated into a scratch directory.

| Symbol | TF | Rows | Raw Gaps | Gap Pattern (0-based) | Inf | Warmup Dropped | Worst Quant NaN | Worst Struct NaN | Feature SHA-256 (prefix) | Byte-Identical Repro |
|---|---|---:|---:|---|---:|---:|---|---|---|---|
| BTCUSD | 5m  | 105,061 | 58 | offset `1799`, step `1800` | 0 | 0 | `rvol_20` (1,190 / 1.13%) | `nearest_bull_ob_dist_pct` (3,999 / 3.81%) | `aa3dcb1d920d` | **True** |
| BTCUSD | 15m |  35,020 | 19 | offset `1799`, step `1800` | 0 | 0 | `mom_20` (400 / 1.14%) | `nearest_bull_ob_dist_pct` (2,550 / 7.28%) | `b7aa111ae9db` | **True** |
| BTCUSD | 1h  |   8,755 |  4 | offset `1799`, step `1800` | 0 | 0 | `mom_20` (100 / 1.14%) | `nearest_bull_ob_dist_pct` (1,599 / 18.26%) | `6f7425adf13f` | **True** |
| BTCUSD | 4h  |   2,188 |  1 | offset `1799` | 0 | 0 | `mom_20` (40 / 1.83%) | `nearest_bull_ob_dist_pct` (658 / 30.07%) | `ca06a91faabf` | **True** |
| ETHUSD | 5m  | 105,061 | 58 | offset `1799`, step `1800` | 0 | 0 | `rvol_20` (1,192 / 1.13%) | `nearest_bull_ob_dist_pct` (4,428 / 4.21%) | `3f6be9a4bd8b` | **True** |
| ETHUSD | 15m |  35,020 | 19 | offset `1799`, step `1800` | 0 | 0 | `mom_20` (400 / 1.14%) | `nearest_bull_ob_dist_pct` (1,998 / 5.71%) | `00243b413b79` | **True** |
| ETHUSD | 1h  |   8,755 |  4 | offset `1799`, step `1800` | 0 | 0 | `mom_20` (100 / 1.14%) | `nearest_bull_ob_dist_pct` (1,559 / 17.81%) | `fa6f708fd3f8` | **True** |
| ETHUSD | 4h  |   2,188 |  1 | offset `1799` | 0 | 0 | `mom_20` (40 / 1.83%) | `nearest_bull_ob_dist_pct` (666 / 30.44%) | `6ab1345d9e87` | **True** |
| XRPUSD | 5m  | 105,061 | 58 | offset `1799`, step `1800` | 0 | 0 | `rvol_20` (1,192 / 1.13%) | `nearest_bull_ob_dist_pct` (4,239 / 4.03%) | `7528fc9ea138` | **True** |
| XRPUSD | 15m |  35,020 | 19 | offset `1799`, step `1800` | 0 | 0 | `mom_20` (400 / 1.14%) | `nearest_bull_fvg_dist_pct` (3,086 / 8.81%) | `041e02500239` | **True** |
| XRPUSD | 1h  |   8,755 |  4 | offset `1799`, step `1800` | 0 | 0 | `mom_20` (100 / 1.14%) | `nearest_bull_ob_dist_pct` (1,976 / 22.57%) | `9224e971dd5b` | **True** |
| XRPUSD | 4h  |   2,188 |  1 | offset `1799` | 0 | 0 | `mom_20` (40 / 1.83%) | `nearest_bull_ob_dist_pct` (940 / 42.96%) | `c64b6b90b7fa` | **True** |

- **All 12 files:** exactly `39` columns (`event_time`, `available_at`, `close_time` + 15 quant + 21 struct), strictly increasing `available_at`, 0 duplicates, `available_at - event_time == step`, `close_time` matches `available_at`, 0 `inf` values, 0 all-NaN columns, `input_sha256`/`output_sha256`/`missing_value_counts` match `data/features/manifest.json` 100%, `structural_trend` and `last_liquidity_sweep_direction` contain all three values `{-1.0, 0.0, 1.0}`.
- **Raw candle checksums unchanged:** All 12 `data/candles/*/*.parquet` + 3 JSON metadata files verified byte-identical before and after the entire audit.
  - `BTCUSD`: `5m=3610ea29d115152a54d126bd83afa65e06d557baeedcd97bf46d4ad34d7d1344`, `15m=3a91d2ef12258507189557c6dfa32739159117ae3120066db6e84425408360d8`, `1h=8d56e20efd40f4a0a32778513f87771ccbee815d84ed0d8e60d748071972e6a0`, `4h=65d8ea73c0b094745fd169bb49b1da3636bd8723550fecf4307ebedc0d332883`
  - `ETHUSD`: `5m=e5e6adeb5c0dfa5ccee0cd273b66a4488ab88ab33855ee7c51b7421193ac8723`, `15m=63d5f6b2ef05ab4b923f1c72de1f28ae225f631a801fbb0c1bfee4ad1e8798f7`, `1h=529a1ba24b3f5934549667331050abaf4aa2c472cfa490b5936cabda42d2f176`, `4h=1e9564c1a434b223a7cddd1c82087cfcc7f422b031afee86d82bfb4a937cad93`
  - `XRPUSD`: `5m=97f4592b8e06d65b4a707344b0fddb8a858e927cac1606d76a0a5ecbb2361301`, `15m=314790e6b80555cd7a090ea8782014ca776f70eb0c5b53f7a80023b70d2b75b7`, `1h=18ccc9f4f2a2dad36ce6ed9a0b0aec18f3b4f9eb48665bee21f396fdd37123c4`, `4h=cca14403274c1711ba811b3a7510dca4214b57105e402c48e5647df598106d1e`
- **Upstream Task 26B Gap Root Cause:** In `scripts/backfill_candles.py`, `MAX_ROWS_PER_PAGE = 1800`, `chunk_end = min(end, cursor + chunk_span - step)`, and `cursor = max(cursor + chunk_span, got_max + step)`. Against an exclusive-`end` candle endpoint, bar `1799, 3599, ...` (every 1800th bar) is skipped on every single page boundary across all 3 symbols and 4 TFs. This is an acquisition bug, **not** exchange maintenance.

---

## 9. Causality and Leakage Results

- **26C Quant:** Truncation, prefix-equivalence (`4` seeds × `4` cuts), adversarial future perturbation, MTF no-open-HTF-bar, and MTF future-HTF perturbation all PASS.
- **26D Structural:** Full 21-column prefix-equivalence (`6` synthetic seeds × `5` cuts + real `BTCUSD 4h`, `ETHUSD 1h`, `XRPUSD 15m`) and adversarial future perturbation (`4` market regimes × `4` mutation modes + real candles) all PASS.
- **Liquidity Sweeps:** `lookback_bars=None` passes all prefix-equivalence and perturbation tests on synthetic and real candles; `lookback_bars=50` explicitly confirmed prefix-UNSTABLE (retained only for live tail queries).
- **26E Label Oracle (`tests/test_ml_label_spec.py`):** Next-bar open entry, ignored decision-bar extremes, barrier crossings, gap-through TP/SL, same-bar ambiguity (`SL_AMBIGUOUS`), `t1` waiting for slower side, future-beyond-horizon immunity, reproducibility, purging (including `t1 == test_start`), embargo redundancy, and chronological fold integrity all PASS.

---

## 10. Integration Test Results

Verified via isolated Python `3.12.13` venv (no live network/DB):
- `tests/test_intelligence.py` (SMC, market structure, volume, order flow, fusion) — PASS
- `tests/test_delta_market_feed.py` (public WS feed lifecycle, parsing, reconnects, dedupe) — PASS (`1` opt-in live test skipped)
- `tests/test_app_live_order_flow_wiring.py` (FastAPI lifespan + `/intelligence/report` endpoint) — PASS
  - Minor test-hygiene observation: line 117 has `assert of or True` (dead assertion), though line 122 enforces the strict unavailability-note absence check.
- `tests/test_backfill_candles.py` & `tests/test_validate_candles.py` — PASS
- `tests/test_ml_features.py`, `tests/test_ml_features_audit.py`, `tests/test_ml_structural.py`, `tests/test_ml_structural_audit.py`, `tests/test_liquidity_sweep_causality.py`, `tests/test_ml_label_spec.py` — PASS

Focused combined run after remediation: **`307 passed, 1 skipped, 1 warning in 18.43s`**.

---

## 11. Full Regression Results

- **Baseline run (before remediation):** `593 passed, 7 skipped, 1 warning in 82.86s`
- **Intermediate `-rs` run (concurrent with `audit_extra.py`):** `1 failed, 358 passed, 7 skipped` — transient failure in `tests/test_task22_monitoring.py:28` (`assert 263.172 >= 229.297 + 40`, macOS RSS delta `33.88 MB` vs `40 MB` threshold while competing for memory/CPU). Passed on both clean full runs; unrelated to Task 26C–26E.
- **Final full run (after remediation):** **`597 passed, 7 skipped, 1 warning in 72.01s`** (+4 new regression tests, all passing).
- **Skip investigation (0 unexpected skips):**
  1. `tests/test_delta_market_feed.py:476` — `DELTA_LIVE_TEST=1` unset (opt-in live Delta WS smoke test)
  2. `tests/test_postgres_integration.py` (4 tests: lines 67, 80, 94, 111) — `TEST_DATABASE_URL` unset
  3. `tests/test_task22_backup.py` (2 tests: lines 38, 80) — `BACKUP_TEST_DATABASE_URL` and PostgreSQL client tools unset
- **Warning:** `StarletteDeprecationWarning` inside `fastapi/testclient.py` (`httpx` vs `httpx2`).

---

## 12. Defects Discovered and Fixes Applied

| ID | Location | Root Cause | Status | Verification |
|---|---|---|---|---|
| **C1** | `app/ml/features.py` | `_validate_input` missed `NaN`/`inf`; `pct_change(1)` silently forward-filled `NaN` (with `FutureWarning`) | **FIXED** | `test_build_features_rejects_nan_and_inf_inputs` |
| **C2** | `app/ml/features.py` | `volume_mean_20` description omitted `(prior 20 bars, excluding t)` | **FIXED** | `test_volume_mean_20_definition_documents_prior_window_exclusion` |
| **S1** | `app/ml/structural.py` | Missing resolution validation, non-finite/duplicate check, and chronological sort | **FIXED** | `test_structural_features_sorts_unsorted_input_identically`, `test_structural_features_rejects_duplicate_time_nan_and_bad_resolution` |
| **E1–E12** | `docs/ml/26E_LABEL_DESIGN.md` | Wrong 6× cost ratio, wrong 33% break-even, incomplete class table, inverted gap-fill text, infeasible 60%+5×10% folds, conflicting embargo, scalar exit schema, deadband conflict, gap misattribution, missing `26D/26E audit amendments` section | **FIXED** | Cross-checked against `tests/ml_label_reference.py` & `tests/test_ml_label_spec.py` |

---

## 13. Outstanding Blockers and Limitations (Out of Scope / Not Changed)

1. **Task 26B pagination boundary gaps (`scripts/backfill_candles.py`):** Drops bar `1799 + 1800k` on every page across all 12 files (`58`/`19`/`4`/`1` gaps). **Recommend fixing Task 26B backfill and re-pulling `data/candles/` + regenerating `data/features/` prior to Task 26F training.**
2. **`atr_14` post-gap Wilder EWM carryover:** Up to `3.94%` (`XRPUSD 5m`), decaying as `(13/14)^k`. Automatically resolved for pagination gaps once #1 is fixed.
3. **`app/intelligence/smc.py` `detect_bos_and_choch` docstring mismatch & gap-naive SMC:** Line 64 vs. line 69 docstring; swings/FVGs/OBs operate across array-adjacent bars when gaps exist.
4. **High 4h structural zone NaN rates:** Up to `42.96%` (`nearest_bull_ob_dist_pct`, `XRPUSD 4h`). Model pipelines in 26F must explicitly handle structural NaNs and avoid raw non-stationary `*_mid_price` features.
5. **Simultaneous opposite-direction sweeps (`BTCUSD 4h`, 2 candles):** Deterministic tie-break (`swings` order), arbitrary semantic priority.
6. **Dataset manifest metadata (`app/ml/dataset.py`):** `manifest.json` omits `structural_feature_definitions`.
7. **Live order-flow, PostgreSQL, backup, and endurance tests:** Not executed in this offline macOS audit (`BLOCKED` in current environment).
8. **OHLCV fill assumptions (`26E`):** Exact fee schedule, slippage (especially XRPUSD), and intrabar fill behavior cannot be validated from OHLCV alone.

---

## 14. Evidence Supporting Every PASS

- **36-feature causality & prefix stability:** `test_ml_features.py`, `test_ml_features_audit.py`, `test_ml_structural.py`, `test_ml_structural_audit.py`, `test_liquidity_sweep_causality.py`, plus scratch `audit_extra.py` on real `BTCUSD 4h`, `ETHUSD 1h`, `XRPUSD 15m`.
- **Byte-for-byte dataset reproducibility:** Scratch `audit_datasets.py` regenerated all 12 Parquet files with `byte_identical=True` across every `(symbol, resolution)` pair.
- **Raw data preservation:** `shasum -a 256` output before and after all audit steps matched for all 12 candle Parquets, all 3 candle JSON metadata files, all 12 feature Parquets, and `data/features/manifest.json`.
- **Executable label-policy verification:** `tests/test_ml_label_spec.py` + `tests/ml_label_reference.py` pass under the final `597 passed, 7 skipped` run.

---

## 15. Final Approval Recommendation

**Verdict: `CONDITIONAL PASS` — Hold Task 26F start pending human review.**

Recommended actions before launching Task 26F:
1. Review and approve the `## 26D/26E audit amendments` in `docs/ml/26E_LABEL_DESIGN.md`.
2. Decide whether to fix the `MAX_ROWS_PER_PAGE = 1800` pagination boundary bug in `scripts/backfill_candles.py` and re-backfill `data/candles/` + regenerate `data/features/` first (strongly recommended to recover the missing bars, eliminate `atr_14` post-gap carryover, and avoid losing `7.95%` of `5m` `H=144` rows to `INVALID_GAP_IN_HORIZON`).
3. Confirm Phase-1 model scope (`BTCUSD`/`ETHUSD` at `15m`/`1h` given `5m` net break-even hit rate of `60.7%` at 12 bps cost).

**Task 26F has NOT been started. Waiting for human review and approval.**
