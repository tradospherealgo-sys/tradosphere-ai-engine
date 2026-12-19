# Task 26E — Predictive Label Generation Design

Status: **DESIGN-ONLY**. No code changes, no labels generated, no models trained.
Target consumer: Task 26F implementation.

---

## 0. Inputs this design assumes

- The 36-feature parquet files under `data/features/<SYMBOL>/<TF>.parquet` from Task 26D.
- Each row carries `event_time` (bar open, unix sec UTC) and `available_at`
  (bar close, unix sec UTC). The ML causality invariant is: a row's features
  depend only on bars with `close_time ≤ row.available_at`.
- Empirical per-TF volatility from the current dataset (BTCUSD):

  | TF  | median `vol_20` (std of per-bar return) | median `atr_14_norm` |
  |-----|-----------------------------------------|----------------------|
  | 5m  | 0.00098                                 | 0.00146              |
  | 15m | 0.00175                                 | 0.00277              |
  | 1h  | 0.00373                                 | 0.00588              |
  | 4h  | 0.00790                                 | 0.01194              |

  These drive the TP / SL sizing in §4.

---

## 1. Target definition — three-class classification

For each row `t`, the model predicts one of:

- `LONG`     = +1   — a long-biased signal would have realized profit before loss within the horizon.
- `SHORT`    = −1   — a short-biased signal would have realized profit before loss within the horizon.
- `NEUTRAL` = 0     — neither barrier was touched in time; the position would have been timed out at the max-holding boundary with net return inside the deadband.

This is a **symmetric classification** rather than a directional regression.
Regression on raw forward returns is still useful and will be kept as an
auxiliary target (§11) but is not the primary objective.

Rationale: a classifier with explicit `NEUTRAL` is honest about uncertainty.
Downstream fusion can use the three-class probabilities directly without
having to threshold a continuous forecast.

---

## 2. Prediction horizons (per timeframe)

Each horizon `H` is measured in bars of that TF and is a design choice bounded
by two constraints:
- **Too short**: noise dominates; labels become near-random and TPs smaller
  than one spread + fees.
- **Too long**: single label spans too many bars; the sample becomes unusable
  for the time-series CV scheme in §7 because overlap is huge.

Proposed horizon grid (bars → wall-clock time):

| TF  | Short (H_S) | Medium (H_M)  | Long (H_L)     |
|-----|-------------|---------------|----------------|
| 5m  | 12 (1 h)    | 36 (3 h)      | 144 (12 h)     |
| 15m | 8 (2 h)     | 24 (6 h)      | 96 (24 h)      |
| 1h  | 6 (6 h)     | 24 (24 h)     | 72 (3 d)       |
| 4h  | 6 (24 h)    | 18 (3 d)      | 42 (1 week)    |

Each (symbol, TF, H) is a separate labeling run in 26F.
Exactly which horizon(s) to train on is a modeling decision; at design time
we commit to generating labels for all three horizons per TF so 26F can
compare.

---

## 3. Triple-barrier labeling methodology

Chosen over fixed-horizon return-sign labels because fixed-horizon ignores
drawdown path and treats "went up 5% then back to flat" the same as
"drifted sideways". We follow López de Prado's triple-barrier
(*Advances in Financial Machine Learning*, ch. 3), adapted for perp
futures with explicit cost accounting.

For each row `t`, and a chosen direction `d ∈ {+1, −1}`, we simulate the
following stop-structure on bars `t+1 … t+H`:

- **Take-profit barrier**: `TP(t, d) = entry_price(t) * (1 + d * k_TP * σ(t))`
- **Stop-loss barrier**:   `SL(t, d) = entry_price(t) * (1 - d * k_SL * σ(t))`
- **Max-holding barrier**: bar `t + H` (always exits at its close).

`σ(t)` is the volatility anchor at `t` — see §3.2. `k_TP`, `k_SL` are
unitless multipliers set in §3.3.

### 3.1 Two labeling procedures run per row

Because we are learning a **3-class** target (`LONG` / `SHORT` / `NEUTRAL`)
rather than labeling an executed direction, we run the triple-barrier
twice per row — once as if the system had opened a LONG, once as if it
had opened a SHORT — and reduce to a single class:

| LONG-side outcome        | SHORT-side outcome      | Label     |
|--------------------------|-------------------------|-----------|
| TP hit before SL         | SL hit before TP        | `LONG`    |
| SL hit before TP         | TP hit before SL        | `SHORT`   |
| Max-hold expiry or both  | Max-hold expiry or both | `NEUTRAL` |
| TP hit, TP hit           | (impossible — would require spot both +k_TP and −k_TP, caught by §5.1) | — |

A single label per row avoids training two separate classifiers on each
side, which would invite inconsistency.

### 3.2 Volatility anchor σ(t)

Two reasonable choices. We propose using **`atr_14_norm(t)`** (already in
the feature set) because:
- ATR respects wick extremes (stops get hit on wicks, not closes).
- It is robust to short-term return clustering.
- It is already computed with causal lookback = 14 bars.

Secondary choice: `vol_20(t)` (close-to-close std) as a fallback for
the first ~14 bars of each series (where ATR is NaN).

Formally:
```
σ(t) = atr_14_norm(t) if finite else vol_20(t)
```

Rows where both are NaN (very first bars of the series) are dropped
from the label set — never silently filled.

### 3.3 Barrier multipliers (defaults, sensitivity in §12)

Default: `k_TP = 2.0`, `k_SL = 1.0` → **2 : 1 reward-to-risk**.

Rationale:
- Below 1 : 1 the system has to be > 50% accurate net of costs — unrealistic
  for short horizons.
- Above 3 : 1 the hit-rate drops toward baseline and the class balance
  collapses toward `NEUTRAL`.
- 2 : 1 is a common industry default and keeps net-of-cost break-even hit
  rate near 33%, within reach of a non-trivial classifier.

Sensitivity test to run in 26F: (k_TP, k_SL) ∈ {(1.5, 0.75), (2.0, 1.0),
(3.0, 1.5)}. All three must produce reasonable class balance.

---

## 4. Entry price, exit price, fees, slippage

### 4.1 Entry

- **Decision time**: the bar `t`'s *close*, i.e. `available_at(t)`.
- **Entry fill**: the *next* bar's **open** (`candles[t+1].open`).
  This models a market order submitted at the decision time and filled at
  the next available price. Prevents a same-bar lookahead where entry and
  TP could both be computed from the same bar's OHLC.

### 4.2 Exit — barrier touch rule

For each simulated bar `b ∈ (t, t+H]`:
- A **long side** TP is touched when `candles[b].high ≥ TP`.
- A **long side** SL is touched when `candles[b].low ≤ SL`.
- Symmetric for short.
- Max-holding exit: at `candles[t+H].close`.

Fill assumption: barrier price exactly (optimistic for TP, pessimistic for
SL when the bar overshoots). This is a documented limitation; realistic
fills require tick data we do not have.

### 4.3 Fees and slippage

- **Taker fee** (Delta India perp): 0.05% per side ⇒ **0.10% round-trip**
  (public schedule; verify against account before productionizing).
- **Slippage**: 1 bp per side ⇒ 0.02% round-trip. Conservative for BTCUSD
  liquidity, more questionable for XRPUSD in thin regimes.
- **Total cost** `c = 0.0012` (12 bps round-trip) deducted from realized
  return before classification.

This directly interacts with §3.3: `k_TP * σ` must comfortably exceed `c`.
At 5m median ATR_norm = 0.00146, `k_TP=2.0` ⇒ barrier = 0.29% — six times
`c`. At 15m: 0.55% — 4.6× c. At 1h: 1.18%, at 4h: 2.39%. **All comfortably
above cost.** If a user later picks `k_TP < 1`, 26F must refuse (guard).

### 4.4 Net return applied to the label

```
raw_return   = (exit_price - entry_price) * d / entry_price
net_return   = raw_return - c
```

The *class* decision in §3.1 uses the **barrier that was touched**, not
`net_return`, but `net_return` is stored alongside the label as an
auxiliary regression target (§11).

---

## 5. Edge cases

### 5.1 Same-bar TP and SL both hit

A single bar whose range spans both barriers is ambiguous — from OHLCV
alone we cannot infer which price was reached first. Decision rule:

- **Conservative-for-training** (chosen): treat the trade as a **SL hit**
  for its side. This means LONG-side TP+SL on one bar → counted as LONG-SL
  (loss), i.e., the direction tested fails. On the symmetric SHORT simulation
  it also counts as SL. Net effect: label becomes `NEUTRAL`.
- Rationale: the conservative choice downgrades the ambiguous case, which
  prevents inflating winning-trade counts with intrabar luck we cannot
  verify.
- Alternative rules (rejected but documented):
  - Random first-touch coin flip (adds noise to labels).
  - Assume close direction indicates which barrier was first (can be
    correct for strong directional bars but is a modeling assumption that
    biases labels toward trend-following).

### 5.2 Bar gap inside the horizon

Delta India has 58 confirmed exchange-wide gaps at 5m (§26B-H). *(SUPERSEDED by
Task 26B-HF / Amendment A4: those 58 gaps were empirically proven to be
downloader pagination gaps caused by unaligned `start` + `cursor + chunk_span`,
not exchange outages; promoted datasets now have 0 gaps.)* When
walking bars `t+1 … t+H`, we skip missing bars (they are simply absent
from the parquet). The horizon counts **bars that exist**, so the
wall-clock holding period of a label can span past a gap.

Alternative: count wall-clock time instead of bar count. Rejected because
TP / SL math is parameterized by σ which is a per-bar quantity.

### 5.3 Partial trailing horizon at the end of the series

The last `H` bars of each parquet cannot form a complete horizon. These
rows are **dropped** from the label set (not labeled `NEUTRAL`). Count
reported per run.

### 5.4 NaN volatility anchor

Rows where both `atr_14_norm` and `vol_20` are NaN (first ~14–20 bars of
each series) are dropped from the label set.

### 5.5 Entry bar is missing

If the next bar `t+1` is in a gap (the entry fill bar does not exist), the
row is dropped. Reported.

---

## 6. Label availability timestamp

The label for row `t` with horizon `H` is **only knowable** after:

```
label_available_at(t, H) = max(
    candles[t+1].close_time,                          # entry filled
    exit_bar.close_time                               # TP/SL/MH observed
)
```

This is the single most important timestamp for leakage prevention:
**no sample whose features are at time `f_t` may be joined to a label
whose `label_available_at < f_t`** — but far more importantly,
**no feature at time `f_t` may depend on any price after `label_available_at`**
for a sample's own training row (trivially true because features are
built causally per 26C/26D).

Stored per row:
- `t1` — `label_available_at` (unix seconds UTC).
- `exit_bar_offset` — `h` such that exit happened at bar `t+h`.
- `exit_reason` ∈ {`tp`, `sl`, `mh`, `both`}.
- `net_return` — auxiliary regression target.
- `label` — categorical ∈ {`LONG`, `SHORT`, `NEUTRAL`}.

---

## 7. Overlapping labels, purging, embargo

Triple-barrier labels naturally overlap — adjacent rows' `t1` extend past
subsequent rows' `t`. Standard CPCV / walk-forward splits that ignore this
leak information through overlap. We adopt López de Prado's procedure:

### 7.1 Walk-forward CV with purging and embargo

Given a split into `(train, test)` by time:

1. **Purge from train** every sample whose `[t, t1]` overlaps any sample in
   the test set. This drops the training samples whose future outcomes
   were influenced by a bar that is in the test window.
2. **Embargo**: after the test window's end, drop training samples whose
   `t` lies within `embargo_bars` of the test end. We propose
   `embargo_bars = H` (one full horizon width). This prevents the train
   set from using features that follow a test-set bar whose outcome has
   not yet closed.

### 7.2 Sample weights for overlap

To account for the remaining overlap between training samples themselves,
each sample `i` is weighted by the inverse of its *uniqueness* — the
fraction of its `[t_i, t1_i]` interval that is NOT covered by other
samples. This is an optional refinement for 26F; without it, labels near
dense periods are implicitly overweighted.

### 7.3 Chronological CV scheme proposed

- **Scheme**: expanding-window walk-forward with **5 folds**.
- **Minimum train window**: 60% of the time range.
- **Test window**: 10% of the range, non-overlapping across folds.
- **Embargo**: `H` bars between train end and test start.
- Reported metrics per fold: see §11.

---

## 8. Leakage prevention — explicit rules enforced in 26F

All of the following must be true for a sample to be valid:

1. Every feature in row `t` depends only on candles with
   `close_time ≤ available_at(t)` (already guaranteed by 26C/26D).
2. The label for row `t` is derived only from candles with
   `close_time > available_at(t)`.
3. No training sample `t_train` with `t1_train ≥ t_test` is allowed in
   any training fold whose test set contains `t_test` (purge).
4. Target labels **never** join back into feature engineering. The label
   column lives in a separate parquet (see §13).
5. The target bar range `[t+1, t+H]` never touches the feature-construction
   lookback of row `t`.

### 8.1 Regression tests to implement in 26F

- **No-lookahead**: for every `label_available_at`, the latest candle in
  the exit search window closes before that timestamp.
- **Entry-bar causality**: entry is always at `candles[t+1].open`, never
  `candles[t].open`.
- **Purge soundness**: synthetic split — assert no training sample's `t1`
  reaches into the test range.
- **Same-bar ambiguity**: a hand-built fixture where bar `t+1` straddles
  both TP and SL produces `NEUTRAL`.
- **Partial horizon drop**: last `H` rows per symbol/TF are not present in
  the label frame.
- **Gap skip**: a missing bar inside `[t+1, t+H]` does not fabricate a fill.
- **Deterministic**: given the same input parquet, label generation is
  byte-identical on repeat runs.

---

## 9. One model per (symbol, TF, horizon)? Or multi-head?

### 9.1 Options considered

- **A — Separate model per (symbol, TF, horizon)** (12 TFs × 3 horizons × 3
  symbols = 36 models).
- **B — Shared model per TF, horizon-as-output head** (one model per TF
  producing 3-horizon probabilities).
- **C — Shared model across TFs** (one model with TF as a feature).

### 9.2 Recommendation — A, for Phase 1

Reasons:
- Simpler to validate; each model has one unambiguous target.
- Horizon-specific features (e.g. `mom_5` vs `mom_20`) are the ones that
  carry different information at different horizons; a shared head
  obscures which signal is driving which horizon.
- Cross-symbol / cross-TF transfer is interesting but is better studied
  after a single-model baseline exists.
- 36 models is cheap at this dataset size.

Phase 2 (deferred): combine (B) and (C) as a transfer-learning study,
only after Phase-1 metrics beat a persistence baseline.

### 9.3 Universe trimming for Phase 1

For 26F we propose starting with:
- **Symbols**: BTCUSD and ETHUSD (most liquid; XRPUSD held back).
- **TFs**: 15m and 1h (5m's signal-to-noise is too low for Phase 1; 4h has
  too few samples — 2188).
- **Horizons**: medium (H_M) only.

Full matrix (3 symbols × 4 TFs × 3 horizons) remains the long-term goal.

---

## 10. Class imbalance

### 10.1 Expected distribution

With `k_TP = 2.0`, `k_SL = 1.0`, costs = 12 bps, and random-walk prices
with the per-TF σ above:

- **NEUTRAL** will dominate at short horizons (barriers rarely touched in
  12 × 5m-bars = 1 hour of near-flat drift).
- **LONG** / **SHORT** become more common as H grows.
- Rough expectation at H = 24 × 1h-bars (24 hours): ≈ 35–45% NEUTRAL,
  25–35% LONG, 25–35% SHORT. Will be measured in 26F.

### 10.2 Handling

Three mechanisms, in order of preference:

1. **Class weights** in the loss (sklearn `class_weight='balanced'`).
2. **Threshold tuning** on the calibrated probability (shift the decision
   boundary rather than oversampling).
3. **Explicit reporting** of per-class precision/recall at a fixed
   threshold, not only the global accuracy.

**Not using** SMOTE or random over-sampling — these fabricate samples and
violate the temporal structure.

---

## 11. Evaluation metrics

### 11.1 Primary (classification)

- **Macro F1** across the three classes.
- **Per-class precision / recall / F1**.
- **Matthews correlation coefficient** (robust to imbalance).
- **Brier score** on the two side probabilities (`LONG`, `SHORT`).
- **Reliability diagram** (calibration quality).

### 11.2 Secondary (regression / trading sanity)

Auxiliary target `net_return` (§6) supports:
- **MAE / RMSE** on the regression head.
- **Information coefficient** (Spearman correlation of prediction vs
  realized return).
- **Signed-direction accuracy** at trading thresholds.

### 11.3 Trading-shape sanity (not a backtest)

For a sanity-check only — not a trading claim:
- Expectancy per trade: `mean(net_return where predicted_class == LONG) –
  mean(…where predicted_class == SHORT)`.
- Sample-weighted Sharpe of predicted long/short decisions on the test
  fold (annualized, simplifying assumptions documented).

These are ML diagnostics, not performance claims.

### 11.4 Baselines Phase-1 model must beat

- **Persistence**: next-label = previous-label.
- **Majority-class**: always `NEUTRAL`.
- **Random stratified**: sampled from the empirical class distribution.

Any model that fails to beat all three on the held-out fold's macro F1
and Brier score **is not shipped**.

---

## 12. Sensitivity and robustness studies to run in 26F

Design parameters we deliberately leave open:

1. **Barrier multipliers** `(k_TP, k_SL)` — grid: (1.5, 0.75), (2.0, 1.0), (3.0, 1.5).
2. **Volatility anchor** — ATR_14 vs vol_20 vs Parkinson volatility.
3. **Horizon length** — three per TF.
4. **Cost model** — low (6 bps), base (12 bps), high (25 bps) round-trip.
5. **Same-bar ambiguity rule** — conservative (chosen) vs close-sign
   heuristic.
6. **Embargo length** — H vs 2H.

Each should be reported as a sensitivity row in the 26F model card.

---

## 13. Reproducible label specification (for 26F implementation)

### 13.1 Deliverable file layout

```
data/labels/
  <SYMBOL>/<TF>/
    H_<N>_tp<kTP>_sl<kSL>.parquet         # one file per (sym, TF, H, config)
  manifest.json
```

Manifest records:
- `label_spec_version` (e.g. `26e.1.0`).
- Input `(symbol, resolution, sha256)` from `data/features/manifest.json`.
- `horizon_bars`, `k_tp`, `k_sl`, `cost_round_trip`, `vol_anchor`, `ambiguity_rule`.
- Row count, class distribution, mean lifespan, mean realized return.
- Number of rows dropped (NaN-σ, partial horizon, entry-gap).

### 13.2 Row schema for the parquet

| Column | Type | Notes |
|---|---|---|
| `event_time` | int64 | bar open, unix sec UTC |
| `available_at` | int64 | bar close — matches the feature frame |
| `entry_time` | int64 | `candles[t+1].open` time |
| `entry_price` | float64 | fill price |
| `exit_time` | int64 | bar close of exit bar (TP, SL or MH) |
| `exit_price` | float64 | fill price (barrier price for TP/SL, close for MH) |
| `exit_reason` | int8 | 0=mh, +1=long-tp or short-sl, −1=long-sl or short-tp, 2=same-bar-ambiguous→neutral |
| `horizon_bars` | int32 | configured H |
| `exit_bar_offset` | int32 | 1..H |
| `net_return_long` | float64 | realized after cost, assuming long |
| `net_return_short` | float64 | realized after cost, assuming short |
| `label` | int8 | +1=LONG, 0=NEUTRAL, −1=SHORT |
| `t1` | int64 | label_available_at — the key for purging |
| `feature_sha256` | string | pins the feature-file hash this label is valid against |

### 13.3 Determinism contract

Given the same feature parquet, the label parquet is byte-identical
across runs. Enforced by:
- Single-pass algorithm (no RNG).
- Stable column order.
- Canonical float formatting via pyarrow.

### 13.4 Join rule for training

```
training_frame = features.join(labels, on=['event_time','available_at'], how='inner')
```

Inner join drops the last-H rows and any dropped-by-labeler rows. The
training frame must never carry both label columns and feature columns
from different `feature_sha256` versions.

---

## 14. Explicit non-goals of 26E

1. No training.
2. No label parquet generation.
3. No model-registry schema (deferred to 26F).
4. No live-trading simulation.
5. No implementation of volume-profile or order-flow features.
6. No modification of `app/ml/`, `app/intelligence/`, or any dataset files.

---

## 15. Unresolved assumptions (explicit)

Design choices we deliberately leave unresolved; 26F must either accept
the proposed defaults or justify alternatives:

1. **Fill-price model**: we assume barrier price is reached exactly. A tick-
   accurate study is impossible with OHLCV alone; a worst-case model
   (barrier minus `k_slip * σ`) is proposed as a sensitivity test.
2. **Fee schedule**: Delta India's maker/taker rates should be re-checked
   against the user's actual account before going live. Design uses
   conservative public numbers.
3. **Volatility anchor**: ATR_14_norm is proposed; Parkinson volatility
   may be stricter but is not currently in the feature set — adding it
   is a 26F feature-engineering decision, not relabeling.
4. **Universe scope for Phase 1**: BTCUSD + ETHUSD at 15m / 1h. XRPUSD and
   4h are included in label generation but not in the first training run.
5. **Same-bar ambiguity**: conservative rule chosen; may want to revisit
   when tick data arrives.
6. **Class weights vs threshold tuning**: Phase 1 will use both; the
   right mix is a modeling decision for 26F.

---

## 16. Change-control confirmation

- No file under `app/ml/` modified.
- No file under `app/intelligence/`, `app/exchange/`, `app/api/` modified.
- No file under `data/candles/` or `data/features/` modified.
- No dependency added.
- No `.env` touched, no DB touched, no live endpoint called.
- No commits, no pushes.
- Only new artefact: this design document under `docs/ml/`.

---

## Verdict — **CONDITIONAL PASS (superseded by audit amendments below)**

> [!IMPORTANT]
> The original §1–§16 text above contains mathematical, schema, gap-attribution,
> and CV-geometry defects identified by the independent 26D/26E verification
> audit (`docs/ml/26D_26E_INDEPENDENT_VERIFICATION_REPORT.md`). **Task 26F MUST
> implement the amended specification below, not the unamended prose above.**

---

## 26D/26E audit amendments

The following amendments supersede any conflicting statement in §§0–16. The
executable differential oracle implementing this amended policy lives at
`tests/ml_label_reference.py` and is tested by `tests/test_ml_label_spec.py`.

### A1. Corrected cost ratios and net-of-cost break-even hit rates (§3.3, §4.3)

The original §4.3 claim that BTCUSD 5m `TP = 0.29%` is "six times `c`" is
**incorrect** (`0.292% / 0.12% = 2.44×`, not `6×`). The original §3.3 claim that
net-of-cost break-even hit rate is "near 33%" conflates gross break-even
(`1 / (1 + 2) = 33.3%`) with net break-even.

With `c = 0.0012` (12 bps round-trip), `k_TP = 2.0`, `k_SL = 1.0`, TP and SL
distances **must be evaluated separately**:

`EV = p * (TP - c) - (1 - p) * (SL + c) = 0  ⇒  p_BE = (SL + c) / (TP + SL)`

Empirical medians measured directly from `data/features/<SYMBOL>/<TF>.parquet`:

| Symbol | TF | Median `atr_14_norm` | TP (`2σ`) | TP / `c` | `c` / TP | SL (`1σ`) | SL / `c` | `c` / SL | Net Break-Even `p_BE` |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| BTCUSD | 5m  | 0.00146 | 0.292% | 2.44× | 41.1% | 0.146% | 1.22× | 82.1% | **60.7%** |
| BTCUSD | 15m | 0.00277 | 0.554% | 4.61× | 21.7% | 0.277% | 2.31× | 43.3% | **47.8%** |
| BTCUSD | 1h  | 0.00588 | 1.177% | 9.81× | 10.2% | 0.588% | 4.90× | 20.4% | **40.1%** |
| BTCUSD | 4h  | 0.01194 | 2.387% | 19.89× | 5.0% | 1.194% | 9.95× | 10.1% | **36.7%** |
| ETHUSD | 5m  | 0.00196 | 0.392% | 3.27× | 30.6% | 0.196% | 1.63× | 61.2% | **53.7%** |
| ETHUSD | 15m | 0.00369 | 0.738% | 6.15× | 16.3% | 0.369% | 3.08× | 32.5% | **44.2%** |
| ETHUSD | 1h  | 0.00785 | 1.569% | 13.08× | 7.6% | 0.785% | 6.54× | 15.3% | **38.4%** |
| ETHUSD | 4h  | 0.01630 | 3.261% | 27.17× | 3.7% | 1.630% | 13.59× | 7.4% | **35.8%** |
| XRPUSD | 5m  | 0.00204 | 0.407% | 3.39× | 29.5% | 0.204% | 1.70× | 58.9% | **53.0%** |
| XRPUSD | 15m | 0.00384 | 0.768% | 6.40× | 15.6% | 0.384% | 3.20× | 31.2% | **43.7%** |
| XRPUSD | 1h  | 0.00815 | 1.631% | 13.59× | 7.4% | 0.815% | 6.79× | 14.7% | **38.2%** |
| XRPUSD | 4h  | 0.01721 | 3.442% | 28.68× | 3.5% | 1.721% | 14.34× | 7.0% | **35.7%** |

Cost guard (§4.3) is per-row `k_TP * σ(t) > min_tp_cost_multiple * c` (default
`min_tp_cost_multiple = 1.0`), NOT `k_TP < 1`.

### A2. Total class-resolution policy (supersedes §3.1)

Each side (`LONG`, `SHORT`) resolves independently to one of four outcomes:
`TP`, `SL`, `SL_AMBIGUOUS`, or `MH` (max-hold timeout at close of `t + H`).
The mapping to the 3-class target is a **total function** over all 16 pairs:

- `LONG` (`+1`) iff `long == TP` and `short != TP`
- `SHORT` (`-1`) iff `short == TP` and `long != TP`
- `NEUTRAL` (`0`) otherwise:
  - `(SL, SL)` whipsaw, `(SL, SL_AMBIGUOUS)`, `(SL_AMBIGUOUS, SL)`, `(SL_AMBIGUOUS, SL_AMBIGUOUS)`
  - `(SL, MH)`, `(MH, SL)`, `(SL_AMBIGUOUS, MH)`, `(MH, SL_AMBIGUOUS)`
  - `(MH, MH)` timeout
  - `(TP, TP)` conflict (impossible without gap/non-conservative ambiguity when `k_TP >= k_SL`, possible when `k_TP < k_SL`; always resolves to `NEUTRAL` with `conflict_both_tp = True`).

No deadband is applied to `NEUTRAL` (supersedes §1's "inside the deadband"
wording).

### A3. Gap-through-barrier and same-bar ambiguity rules (supersedes §4.2, §5.1)

Within bar `b ∈ [t+1, t+H]`, only the bar's `open` carries known ordering:
1. If `open` is at/beyond `TP`: `TP` hit first, credited at the **barrier price**
   (never the better gapped open — conservative/pessimistic for TP on a gap).
2. Else if `open` is at/beyond `SL`: `SL` hit first, filled at the **bar open**
   (worse than barrier — realistic worst-case stop fill; barrier fill on a gap
   would be *optimistic* for SL, correcting §4.2's inverted wording).
3. Else if both `TP` and `SL` are touched intrabar: ordering is unknowable from
   OHLCV → `SL_AMBIGUOUS` (counted as stop-out at barrier `SL`).
4. Else if `SL` touched → `SL` at barrier `SL`; else if `TP` touched → `TP` at
   barrier `TP`.

Barriers are anchored to `entry_price = candles[t+1].open`, so the entry bar
itself cannot gap through them at its own open.

### A4. `INVALID` vs `NEUTRAL` and gap attribution (supersedes §5.2–§5.5)

An **invalid** row is excluded from training (`valid = False`, `cls = None`) and
must **never** be emitted as `NEUTRAL`. Invalidity codes:
- `INVALID_SIGMA`: `σ(t)` is NaN, non-finite, or `≤ 0`.
- `INVALID_ENTRY_BAR_MISSING`: `time[t+1] != time[t] + step`.
- `INVALID_PARTIAL_HORIZON`: `t + H >= len(candles)`.
- `INVALID_GAP_IN_HORIZON`: any step in `time[t : t+H+1]` differs from `step`
  (replaces §5.2's gap-skipping rule so horizons never span missing bars).
- `INVALID_TP_BELOW_COST`: `k_TP * σ(t) <= min_tp_cost_multiple * c`.

**Gap root-cause correction (§5.2 — updated per Task 26B-HF empirical verification):**
The 58 gaps originally observed in `5m` (19 in `15m`, 4 in `1h`, 1 in `4h`) were
**NOT** confirmed exchange-wide maintenance outages, and (correcting the earlier
exclusive-`end` suspicion from the 26D/26E audit) were **NOT** caused by an
exclusive `end` parameter. Direct read-only probes against Delta Exchange India's
public `GET /v2/history/candles` endpoint empirically verified:

- **Range semantics (observed):** `start` and `end` are **inclusive** (`start <= time <= end`) on candle open timestamps.
- **Response ordering (observed):** returned candles are ordered **descending** (newest first) and responses return at least `2,006` bars per call (exceeding `MAX_ROWS_PER_PAGE = 1800`).
- **Actual root cause (verified):** `scripts/backfill_candles.py` computed an unaligned `start = int(time.time()) - days * 86400` (`1766141169`, where `1766141169 % 300 = 69`). On page 1 (`[1766141169, 1766680869]`), Delta legitimately returned `1,799` bars (`1766141400 .. 1766680800`); the defective cursor update `cursor = max(cursor + chunk_span, got_max + step)` then jumped to `1766681169`, skipping bar `1766681100` on every 1,800-bar boundary across all 3 symbols and 4 timeframes.
- **Required pagination rule (enforced in Task 26B-HF):** advance strictly from `got_max + step` (never `cursor + chunk_span`) with explicit forward-progress checks, loop iteration bounds, and in-window deduplication so unaligned starts, partial/truncated pages, and overlapping pages never skip intervals.
- **Current status after Task 26B-HF-P promotion:** All 12 promoted candle Parquets (`data/candles/`) now have **0 missing bars** across the full 365-day window (`105,120` 5m, `35,040` 15m, `8,760` 1h, `2,190` 4h); `INVALID_GAP_IN_HORIZON` drops from `7.95%` (at `BTCUSD 5m H=144`) to **`0.000%`** across all symbols, timeframes, and horizons. The `INVALID_GAP_IN_HORIZON` rule remains mandatory to guard against any genuine gap in future data pulls.

### A5. Label availability timestamp `t1` and schema clarification (supersedes §6, §13.2)

For two independent simulations that may exit on different bars:

`t1 = max(close_time(t+1), close_time(long_exit_bar), close_time(short_exit_bar))`

In 26F label parquets, replace the ambiguous single scalar `exit_*` columns in
§13.2 with explicit per-side columns (`long_exit_kind`, `long_exit_offset`,
`long_exit_price`, `short_exit_kind`, `short_exit_offset`, `short_exit_price`,
`conflict_both_tp`, `valid`, `invalid_reason`) so the `exit_reason` string vs
`int8` contradiction is eliminated.

### A6. Chronological CV geometry, purging, and embargo (supersedes §7.1, §7.3, §8 rule 3)

- **Fold geometry fix:** `60% + 5 × 10% = 110% > 100%` is **infeasible**. Use
  e.g. `n_folds = 4` with `min_train_frac = 0.60, test_frac = 0.10` (or
  `n_folds = 5, test_frac = 0.08` after `0.60`, or `min_train_frac = 0.50`).
- **Purging (conservative boundary):** exclude any training sample `i` with
  `t1[i] >= test_start` (including equality `t1[i] == test_start`).
- **Embargo clarification:** in expanding-window walk-forward CV there are NO
  training samples after the test window, so post-test embargo is empty. The
  pre-test gap `decision_time[i] < test_start - embargo_seconds` is redundant
  with `t1[i] < test_start` whenever `embargo_seconds <= (H + 1) * step`.

### A7. Assumptions requiring empirical validation before 26F shipping

- Actual Delta India account maker/taker fees and XRPUSD/ETHUSD slippage (1 bp
  per side is likely optimistic in thin regimes).
- Worst-case fill sensitivity on barrier touches without tick data.
- *(Resolved in Task 26B-HF / 26B-HF-P:)* Historical candles were re-backfilled
  with the repaired `got_max + step` pagination logic and promoted to
  `data/candles/` with 0 missing bars across all 12 datasets.

The next task (26F) may proceed only after human review and approval of
`docs/ml/26D_26E_INDEPENDENT_VERIFICATION_REPORT.md`, and must target the
amended specification above (differential-tested against
`tests/ml_label_reference.py`).
