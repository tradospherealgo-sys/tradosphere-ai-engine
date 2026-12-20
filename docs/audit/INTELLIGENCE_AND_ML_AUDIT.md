# Intelligence and Predictive-ML Audit — MASTER-AUDIT-001

Evidence legend: **VERIFIED** (independently demonstrated) · IMPLEMENTED · PARTIAL · FAILED · MISSING · NOT TESTED.

## 1. Trading intelligence (`app/intelligence/`, 8 modules)

| Component | Status | Evidence |
|---|---|---|
| Market structure (`market_structure.py`) | **VERIFIED** (live) | `/intelligence/report` returned HH/HL/LL/LH-labelled swings with `confirmed_at` stamps, BOS/CHoCH events with ids, per timeframe (4h BTCUSD: 6 swings, last BOS 2026-12-19T04:00). Swings carry confirmation time → no look-ahead by construction. |
| Smart Money Concepts (`smc.py`) | IMPLEMENTED | `smc` key populated; unit tests in `test_intelligence.py`; OB/FVG/sweep logic reused by ML structural features. Not cross-checked against an external reference. |
| Volume intelligence (`volume.py`) | IMPLEMENTED | `volume` key populated; unit-tested. |
| Order flow (`order_flow.py`, `live_order_flow.py`) | **PARTIAL / defective** | Live buy/sell/delta/CVD/book-imbalance reached the API for BTCUSD (**verified end-to-end**), but the same 5-min window is stamped on 4h/1h/15m/5m (RT-C2), only BTC/ETH are subscribed (RT-C3), absorption is disabled by default (`absorption_params_default_zero_means_feature_disabled`), historical trade tape absent. Never infers order flow from OHLCV (good, explicit note). |
| Multi-timeframe fusion (`fusion.py`) | IMPLEMENTED | Produced `regime`, `directional_bias`, bullish/bearish/conflicting evidence, `scores`, `no_trade_reasons` (`multi_timeframe_conflict`). Scores are explicitly disclaimed as "NOT a calibrated probability" (honest). Per-TF order-flow evidence is double-counted when directional (code `fusion.py:140`). |
| Signal generation | **PARTIAL** | `setup_candidates` was `[]` for BTCUSD/XRPUSD (conflict state). The intelligence layer emits *context*, not entries; the real trade-idea engine is the older `app/strategy/` (liquidity sweep + Fibonacci pivots + EMA-9 alignment) which **does not import `app.intelligence`** (grep). Two parallel analytical stacks with no integration. |
| Data-quality gate | **VERIFIED** | Unknown symbol (DOGEUSD) → `data_quality_ok=false`, `insufficient_candles[...]=0`, `no_trade_reasons` set; no fabricated output. |
| Consumption | **MISSING** | No frontend caller of `/intelligence/report` (OpenAPI vs `client.ts` diff); no strategy/paper consumer. |
| Input depth | PARTIAL | Uses live in-memory buffers of 45–92 bars per TF (4h ≈ 7.5 days), not the 1-year history (RT-C7). |

## 2. Predictive ML pipeline (`app/ml/`, 7 modules + scripts)

| Stage | Status | Evidence |
|---|---|---|
| Historical CSV ingestion | **PARTIAL (by design different)** | There is no CSV ingestion. Candles come from Delta REST via `scripts/backfill_candles.py` into Parquet (`data/candles`, 12 files = 3 symbols × 5m/15m/1h/4h, 2025-12-19→2026-12-19). |
| Data quality / missing candles | **VERIFIED** | Re-read BTCUSD 15m (35,040 rows) and ETHUSD 1h (8,760): 0 duplicates, 0 gaps, 0 invalid OHLC. Coverage report: 0 missing on BTCUSD 5m (105,120/105,120). Caveats: 39 zero-volume 15m bars (BTC), 2 (ETH 1h); only **one year** of data (single regime, per the docs a down-trending one); last bar 2026-12-19 10:45 UTC (≈1 day behind "now"; refresh is a manual script). |
| Feature engineering | **VERIFIED** (causality) | 15 quant + 21 structural features. **Truncation test** (build on full series vs. first N−3000 bars, compare shared rows): **0 mismatches** for quant and structural features on BTCUSD 15m (32,040 rows) and ETHUSD 1h (5,760 rows). Plus oracle tests in `test_ml_features_audit.py`. `available_at = time + resolution` convention. |
| MTF alignment | IMPLEMENTED | `alignment.py` as-of merge; documented strict `available_at >= available_at__<tf>`; tested. |
| Label generation | **VERIFIED** (spot) | Triple barrier, next-bar-open entry, k_TP=2/k_SL=1, 12 bps round-trip cost, `INVALID_*` statuses retained. BTCUSD 15m: 34,766 valid of 35,040; classes NEUTRAL 38.5 %, SHORT 31.6 %, LONG 29.9 %; `available_at ≥ timestamp` for all rows. Mean net return of *unconditional* LONG −13.4 bps / SHORT −10.9 bps per trade ⇒ a model must beat negative-drift baselines after costs. |
| Purged walk-forward splits | IMPLEMENTED | 8 split JSONs (embargo 1H/2H), 4 folds expanding; I did not re-derive purge correctness beyond reading the report and passing tests. |
| Dataset leakage between labels and features | NOT TESTED independently | Docs claim labels never joined into feature generation; I verified no `app/` runtime import of `app.ml`. |
| Training infrastructure | **MISSING** | No ML library in `requirements*.txt` / lock (`scikit-learn`, `xgboost`, `lightgbm`, `torch`, `joblib` all absent; `import sklearn` fails in the venv). |
| Model persistence / loading | **MISSING** | No model artefact directory, no serialiser. |
| Prediction endpoint | **MISSING** | No route; `app/ml` is not imported by any runtime module. |
| Evaluation / backtest of a model | **MISSING** | `app/backtesting/validation.py` implements in-/out-of-sample splits for the *rule strategy*, not for ML. No baseline comparison exists yet. |
| Out-of-sample validation of anything predictive | **MISSING** | No evidence that any signal (rule-based or ML) has positive expectancy after costs. |

### Conclusion
Dataset, features and labels are carefully built and causality was independently confirmed — a strong foundation. **No predictive model exists.** Any statement that Tradosphere makes "predictions" is currently unsupported; the product is a rule-based intelligence/paper-trading platform with an ML *data* pipeline.

### Risks to flag before Task 27
1. One year of data, one regime; labels already show negative unconditional drift.
2. Live-vs-offline feature parity is untested: live structure uses 45–92-bar buffers and offline features use full history, and live order flow has no historical counterpart (`historical_order_flow: "unavailable"` in the manifest) — order-flow features cannot be trained on.
3. 26F "GO" is conditioned (by its own text) on beating persistence/majority/random baselines — not yet attempted.
4. Generated data is unversioned (git-ignored/untracked), so training reproducibility rests on manifests only.

Not performed: model training (prohibited), exhaustive re-derivation of the 8 walk-forward splits, cross-checking SMC definitions against an external implementation.
