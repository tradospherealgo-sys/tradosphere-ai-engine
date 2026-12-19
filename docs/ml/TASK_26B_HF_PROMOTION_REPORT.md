# Task 26B-HF-P — Approved Dataset Promotion Report

**Date:** 2026-12-19  
**Repository:** `/Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine`  
**Branch / HEAD:** `main` @ `aaed2df` (no commits or pushes made)  
**Environment:** macOS, isolated Python `3.12.13` venv — Windows `.venv` untouched.  
**Status:** **PROMOTED & VERIFIED (`PASS`). Task 26F was NOT started.**

---

## 1. Pre-Promotion Staging Verification

- Verified all **12** staged candle Parquets (`data/staging_26b_hf/candles/`) and **12** staged feature Parquets (`data/staging_26b_hf/features/`):
  - Schemas: candles = 6 cols (`time, open, high, low, close, volume`); features = 39 cols (3 meta + 15 quant + 21 structural).
  - Row counts: `5m = 105,120`, `15m = 35,040`, `1h = 8,760`, `4h = 2,190` across `BTCUSD`, `ETHUSD`, `XRPUSD`.
  - Ordering, uniqueness, contiguity (`gaps = []`), finiteness (`inf = 0`), and manifest SHA-256 bindings all passed.

## 2. Timestamped Backups & Integrity

- **Backup location:** `data/backups_pre_26b_hf_promotion_20261219T131848Z/`
  - `candles/` — **15 files** (12 original Parquets + `manifest.json`, `coverage_report.json`, `_reconciled.json`), **100% SHA-256 match** with pre-promotion `data/candles/`.
  - `features/` — **13 files** (12 original Parquets + `manifest.json`), **100% SHA-256 match** with pre-promotion `data/features/`.
- Original backups were verified and **never deleted or modified**.
- Staged source datasets (`data/staging_26b_hf/`) were left **100% untouched**.

## 3. Promotion Summary

- Atomically copied all 12 candle Parquets and 12 feature Parquets via `.tmp` + `replace()` into `data/candles/` and `data/features/`.
- Updated absolute path entries inside the promoted `data/candles/manifest.json` (`path`) and `data/features/manifest.json` (`input_path`, `output_path`) from `data/staging_26b_hf/...` to `data/...`.
  - Promoted `data/candles/manifest.json` SHA-256: `2d8bc7d74cf5681d5d005a9102f60c1ca1c46493c8c1398c5263c1537a3a9ba0`
  - Promoted `data/features/manifest.json` SHA-256: `9227aaf8ca06315bf56eb892215eb08f3ccfe912b19932b92c62cba801e3e79c`
- Removed stale pre-promotion `_reconciled.json` and `coverage_report.json` from `data/candles/`; `scripts/validate_candles.py` freshly regenerated `data/candles/coverage_report.json`.

## 4. Hash Comparison: Promoted vs. Staged (100% Match)

All 24 promoted Parquet files matched their staged source files byte-for-byte (SHA-256 identical):

| Symbol | TF | Rows | Promoted Candle SHA-256 (= Staged) | Promoted Feature SHA-256 (= Staged) |
|---|---|---:|---|---|
| BTCUSD | 5m  | 105,120 | `e4294381ceef0216b20ae049bcf11353b0d7a91780141ef54039ac84fa1b7984` | `ef8104915aed3fde2ff597fbaca432496289b9ae23c78c776c15250b99be0fbd` |
| BTCUSD | 15m |  35,040 | `3a79f5b4c77886b9bde96241b7a19a57fa4895ab06e6f8ae33b8073be0a4c60b` | `325012545dfbf6727a4e05064d8b565573427bb47260d2b486c63515a2a86478` |
| BTCUSD | 1h  |   8,760 | `d72c39888c722eea66516ce20d76ec41e515c4ec06ef4aa03f0eafa716c9f6e9` | `59d6e3e03a8c6b9732efbc57f4240708f86c8b3a8299870bfcc7ddcbe5397482` |
| BTCUSD | 4h  |   2,190 | `6222f3248b3b618a8e7ddfeb2ea62175927584db833f208f2495b4f00440805a` | `5d2faa5e1df6b26b032521f4c88d5284a73a343dceb1db9794a6d46c82d98305` |
| ETHUSD | 5m  | 105,120 | `af88cdf74a2ac487af151058c58b9cb1541cea08c2e83f0d9cb3157f24cb14e3` | `a8425bbb5ae282fab80d3140557d70183ce39dcef1f2d85edc0f9f3a5ed1bb37` |
| ETHUSD | 15m |  35,040 | `9ed2f1e5ccef50baf6828656eb96745d9fe8c17b5b8219f3e4e1dd555eb7fbc8` | `6387a9fa1ef69920e4975bbe0a085a3b77f71770ebe345d9853b83d1cbfca42c` |
| ETHUSD | 1h  |   8,760 | `37dc2309e8457be3c34bcd6d05dd416d9cbf28dfe07bebc887a4e5e17353b1bd` | `33a846428cc1d76d50c3da58bd2e65b4ab028d34f68ceec1882a2349fb3bd08e` |
| ETHUSD | 4h  |   2,190 | `ee6f3bcab694640416fa9984f7420d779abcdc1685e6e4aef2bf29ed01429558` | `e22098a84f152e893f06e656b8a5131593d23fcbf5614633ccf9981961d1cbd1` |
| XRPUSD | 5m  | 105,120 | `060acd7da29e6d0f095563017633ca5bafce11979f520e07e49e36235c596e49` | `5dbd187311686d98d347e631a6fe731adaa12a91b08667c986ad10d0e1dcdba7` |
| XRPUSD | 15m |  35,040 | `bd338343cfa5f58aa032a99e9ea1df6b2c03fafab2cf441b70a62b8bc73a0d6c` | `b2e2ba27ac091bb7571643e95c24e2cdf51cdce01e94477a780c91d3a90e85c4` |
| XRPUSD | 1h  |   8,760 | `f283dd1fc19508a8f273e0c7f8817f502c7b0f3d843783dbfe24db18fe526b4c` | `ebaa97b23a1fed06bfef79a2a32e41095e1c3de85b6c61b515279784c61c4fb0` |
| XRPUSD | 4h  |   2,190 | `2972030dd20eda5206f39d4dd6416bc6c0d09fea683d85c43a1096dec0789875` | `6523811e4026067ab789d6aba81eca6cac15b0e03ec2da25778dcc867062a771` |

## 5. Validator & Application Load Results

- `scripts/validate_candles.py --data-root data/candles`: exit `0` — **"All 12 datasets reconcile exactly with the manifest."** Generated `data/candles/coverage_report.json`.
- Application / ML loading check: loaded all 12 promoted candle Parquets + 12 promoted feature Parquets via manifest paths, verified `gaps == []`, 39 columns, and ran `app.ml.alignment.align_mtf` on promoted `BTCUSD` `5m` + `{15m, 1h, 4h}`: `APP_LOAD_OK: rows=105120 non_null_mtf=105059 cols=150`, strict causal `available_at >= available_at__<tf>` verified across all aligned rows.

## 6. Test Results

- **Focused ML, structural, backfill, validator, label-spec & integration suite:** **`353 passed, 1 skipped, 1 warning in 21.52s`**
- **Full regression suite:** **`625 passed, 7 skipped, 1 warning in 80.12s`**
- All 7 skips are expected opt-in external/DB tests (`DELTA_LIVE_TEST=1`, `TEST_DATABASE_URL`, `BACKUP_TEST_DATABASE_URL`). Zero failures.

## 7. Git Status & Safety

- Branch: `main` (tracking `origin/main`), HEAD `aaed2df`.
- Modified tracked files preserved: `.gitignore`, `app/main.py`, `app/strategy/swings.py`, `requirements-dev.txt`.
- Untracked paths preserved (includes `app/api/intelligence.py`, `app/exchange/delta_market_feed.py`, `app/intelligence/`, `app/ml/`, `data/`, `docs/`, `scripts/backfill_candles.py`, `scripts/build_features.py`, `scripts/validate_candles.py`, and related tests).
- `.env`, credentials, database, and Windows `.venv` were untouched. No commits or pushes made.

## 8. Remaining Limitations / Blockers

- **None blocking Task 26B/26C/26D promotion.**
- Minor non-blocking notes carried forward:
  1. `data/features/manifest.json` omits metadata definitions for the 21 structural features.
  2. `docs/ml/26E_LABEL_DESIGN.md` amendment A4 still references the earlier exclusive-`end` suspicion; empirically verified root cause is unaligned `start` + `cursor + chunk_span` (documented in `TASK_26B_HF_PAGINATION_REPAIR_REPORT.md`).
  3. Live Delta WebSocket / PostgreSQL / backup / endurance tests were not executed in this offline macOS environment.
  4. High `4h` structural zone missingness (up to `42.96%` on `XRPUSD 4h` `nearest_bull_ob_dist_pct`) and Task 26E fee/slippage empirical validation remain items for Task 26F planning.
  5. Cleanup of `data/staging_26b_hf/` and older backups is left to human decision (never auto-deleted).

**Promotion complete. Waiting for human review before Task 26F.**
