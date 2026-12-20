# Task 26B-HF — Historical Candle Pagination Repair & Full Dataset Revalidation

**Date:** 2026-12-19  
**Repository:** `/Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine`  
**Branch / HEAD:** `main` @ `aaed2df` (no commits or pushes made)  
**Environment:** macOS, isolated Python `3.12.13` venv (`pandas==2.3.3`, `pyarrow==21.0.0`, `numpy==2.5.5`, `pytest==9.2.0`) — Windows `.venv` untouched.  
**Promotion Status:** **STAGED ONLY — original `data/candles/` and `data/features/` untouched.** Waiting for human approval before promoting `data/staging_26b_hf/` into `data/`. **Task 26F was NOT started.**

---

## 1. Root Cause (Empirically Verified)

Direct read-only probes against Delta Exchange India's public endpoint `GET /v2/history/candles` (`BTCUSD`) established the exact API contract:

| Probe | Request `[start, end]` | Returned Count | First | Last | Target Included | Order |
|---|---|---:|---:|---:|---|---|
| Single missing 5m bar | `[1766681100, 1766681100]` | 1 | `1766681100` | `1766681100` | **True** | — |
| Two 5m bars | `[1766681100, 1766681400]` | 2 | `1766681100` | `1766681400` | **True** | desc |
| Three 5m bars | `[1766680800, 1766681400]` | 3 | `1766680800` | `1766681400` | **True** | desc |
| Aligned 1,800 bars | `[1766141400, 1766681100]` | 1,800 | `1766141400` | `1766681100` | **True** | desc |
| Aligned 1,801 bars | `[1766141400, 1766681400]` | 1,801 | `1766141400` | `1766681400` | **True** | desc |
| Aligned 2,006 bars | `[1766141400, 1766141400+2005*300]` | 2,006 | `1766141400` | `1766742900` | **True** | desc |
| **Original unaligned page 1** | `[1766141169, 1766680869]` | **1,799** | `1766141400` | `1766680800` | **False** | desc |
| Mid-bar start | `[1766680900, 1766681200]` | 1 | `1766681100` | `1766681100` | **True** | — |
| Missing 4h bar | `[1792051200, 1792065600]` | 2 | `1792051200` | `1792065600` | **True** | desc |

**Actual Root Cause (correcting the earlier exclusive-`end` hypothesis in the 26D/26E report):**
1. Delta Exchange India's `GET /v2/history/candles` is **inclusive** `[start, end]`, matches bar **open** timestamps satisfying `start <= time <= end`, returns rows in **descending** order, and returns `>= 2,006` rows per request.
2. `scripts/backfill_candles.py` computed an **unaligned** window start (`end = int(time.time())`, `start = end - days * 86400`), producing `start = 1766141169` (`2025-12-19T10:46:09+00:00`), which is not divisible by `300`, `900`, `3600`, or `14400` (`1766141169 % 300 = 69`).
3. On page 1 of `BTCUSD 5m`:
   - `chunk_span = 300 * 1800 = 540000`
   - `chunk_end = 1766141169 + 540000 - 300 = 1766680869`
   - Delta legitimately returned `1,799` bars: `1766141400 .. 1766680800` (`1766681100 > chunk_end`).
   - The defective code executed:
     `cursor = max(cursor + chunk_span, got_max + step)` → `max(1766681169, 1766681100)` → **`1766681169`** (jumping `69s` past `1766681100`!).
   - That skipped every 1,800th candle across all 3 symbols and all 4 timeframes (`58` at `5m`, `19` at `15m`, `4` at `1h`, `1` at `4h` — **246 interior gaps** plus **12 trailing bars**).
4. In addition, assuming a full page via `cursor + chunk_span` also skips bars on partial/truncated responses or exclusive-`end` servers. The original `fetch_range()` also lacked input validation, in-window deduplication, chronological sorting, explicit forward-progress checks, and loop iteration bounds.

Every single "suspected_exchange_wide" gap in the original dataset existed on Delta Exchange India. **Zero genuine exchange-data gaps exist across the entire 365-day × 3-symbol × 4-timeframe window.**

---

## 2. Files Modified

- [backfill_candles.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/scripts/backfill_candles.py)
  - Repaired `fetch_range()` to validate bounds/resolution/config, track `by_time` dict for in-window deduplication + ascending sort, advance strictly from `got_max + step` (never `cursor + chunk_span`), enforce explicit forward-progress checks (`DeltaPaginationError`), enforce `max_pages = ((end - start) // step) + 2` loop bound, and reject all-out-of-window responses.
  - Added optional `--start` and `--end` CLI args (and `start_ts`/`end_ts` keyword args on `main_async()`) for exact deterministic window replay while preserving the existing default behavior.
- [test_backfill_candles.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/tests/test_backfill_candles.py)
  - Added comprehensive deterministic pagination regression suite (28 new test cases).
- [TASK_26B_HF_PAGINATION_REPAIR_REPORT.md](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/docs/ml/TASK_26B_HF_PAGINATION_REPAIR_REPORT.md)
  - This report.

Staging artifacts (read-only originals untouched):
- `data/staging_26b_hf/candles/` (12 Parquets, `manifest.json`, `coverage_report.json`)
- `data/staging_26b_hf/features/` (12 Parquets, `manifest.json`)

---

## 3. Tests Added

All tests in [test_backfill_candles.py](file:///Users/anshhdodia/Desktop/Workspace/tradosphere-ai-engine/tests/test_backfill_candles.py):

- `test_legacy_reproduces_1800_bar_unaligned_gap_and_fix_eliminates_it` — embeds verbatim pre-fix pagination logic against `start=1766141169`, `MAX_ROWS_PER_PAGE=1800`, proves legacy drops `1766681100` and `1766681100 + 1800*300` while repaired `fetch_range` returns all 3,700 bars intact.
- `test_fetch_range_boundary_counts_1799_1800_1801_multipage` — parametrized over `n_bars ∈ {1799, 1800, 1801, 3600, 3601}` × `start_offset ∈ {0, 69}` (10 cases).
- `test_fetch_range_handles_exclusive_end_and_partial_truncated_pages` — proves legacy fails on exclusive-end server and repaired handles both exclusive-end and `server_cap=4 < MAX_ROWS_PER_PAGE=10`.
- `test_fetch_range_dedupes_overlapping_and_duplicate_candles` — duplicate & descending responses deduplicated cleanly.
- `test_fetch_range_preserves_genuine_boundary_gap_without_skipping_neighbors` — missing bar on chunk boundary stays honestly missing while neighbors are intact.
- `test_fetch_range_handles_empty_leading_middle_and_trailing_windows` — empty chunks and completely empty range.
- `test_fetch_range_raises_on_no_progress_out_of_window_response` — loop protection raises `DeltaPaginationError`.
- `test_fetch_range_retries_rate_limit` — verifies `DeltaRateLimitError` retry path.
- `test_fetch_range_all_supported_timeframes_unaligned` — all 10 supported resolutions (`1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h, 6h, 1d`) with unaligned `+17s` start.
- `test_fetch_range_validates_bounds_and_resolution` — rejects invalid resolution and `start > end`.

---

## 4. Original vs. Rebuilt Candle Counts & Missing Intervals

Rebuilt using exact original window: `--start 1766141169 --end 1797677169` (`2025-12-19T10:46:09+00:00` to `2026-12-19T10:46:09+00:00`).

| Symbol | TF | Original Rows | Staged Rows | Expected Rows | Restored | Lost | Original Gaps | Staged Gaps | Old Gaps Fixed | Max Overlap OHLCV Diff |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|
| BTCUSD | 5m  | 105,061 | 105,120 | 105,120 | 59 | 0 | 58 | **0** | 58/58 | `0.00e+00` |
| BTCUSD | 15m |  35,020 |  35,040 |  35,040 | 20 | 0 | 19 | **0** | 19/19 | `0.00e+00` |
| BTCUSD | 1h  |   8,755 |   8,760 |   8,760 |  5 | 0 |  4 | **0** | 4/4   | `0.00e+00` |
| BTCUSD | 4h  |   2,188 |   2,190 |   2,190 |  2 | 0 |  1 | **0** | 1/1   | `0.00e+00` |
| ETHUSD | 5m  | 105,061 | 105,120 | 105,120 | 59 | 0 | 58 | **0** | 58/58 | `0.00e+00` |
| ETHUSD | 15m |  35,020 |  35,040 |  35,040 | 20 | 0 | 19 | **0** | 19/19 | `0.00e+00` |
| ETHUSD | 1h  |   8,755 |   8,760 |   8,760 |  5 | 0 |  4 | **0** | 4/4   | `0.00e+00` |
| ETHUSD | 4h  |   2,188 |   2,190 |   2,190 |  2 | 0 |  1 | **0** | 1/1   | `0.00e+00` |
| XRPUSD | 5m  | 105,061 | 105,120 | 105,120 | 59 | 0 | 58 | **0** | 58/58 | `0.00e+00` |
| XRPUSD | 15m |  35,020 |  35,040 |  35,040 | 20 | 0 | 19 | **0** | 19/19 | `0.00e+00` |
| XRPUSD | 1h  |   8,755 |   8,760 |   8,760 |  5 | 0 |  4 | **0** | 4/4   | `0.00e+00` |
| XRPUSD | 4h  |   2,188 |   2,190 |   2,190 |  2 | 0 |  1 | **0** | 1/1   | `0.00e+00` |

*Note on `restored = old_gaps + 1`:* each series recovered every interior 1,800-bar gap **plus** 1 final trailing bar that had closed between the original fetch (`10:47 UTC`) and the staged fetch (`13:05 UTC`) inside the same window end `1797677169` — yielding exact 365-day counts (`105,120`, `35,040`, `8,760`, `2,190`). Total restored candles: **`258`** (`86` per symbol).

---

## 5. Boundary Continuity & Cross-Symbol Gap Alignment

- Every 1,800-bar boundary offset (`1799, 3599, 5399, ...`) is present across all 12 staged datasets (`boundary_ok=True`).
- Cross-symbol gap alignment on staged datasets:
  - `5m`: `union_missing=0`, `common_all_symbols=0`
  - `15m`: `union_missing=0`, `common_all_symbols=0`
  - `1h`: `union_missing=0`, `common_all_symbols=0`
  - `4h`: `union_missing=0`, `common_all_symbols=0`
- Zero genuine exchange gaps remain; all previously reported gaps are conclusively confirmed as downloader-created pagination defects.

---

## 6. Independent Staged Candle Validation (`scripts/validate_candles.py` + audit script)

`scripts/validate_candles.py --data-root data/staging_26b_hf/candles` exited `0`: **"All 12 datasets reconcile exactly with the manifest."**

All 12 staged files passed: `sorted=True`, `aligned=True` (`time % step == 0`), `dups=0`, `bad_ohlc=0`, `bad_pos=0`, `nan=0`, `inf=0`, `missing=0`, `max_overlap_diff=0.00e+00`.

| Symbol | TF | Staged Candle SHA-256 |
|---|---|---|
| BTCUSD | 5m  | `e4294381ceef0216b20ae049bcf11353b0d7a91780141ef54039ac84fa1b7984` |
| BTCUSD | 15m | `3a79f5b4c77886b9bde96241b7a19a57fa4895ab06e6f8ae33b8073be0a4c60b` |
| BTCUSD | 1h  | `d72c39888c722eea66516ce20d76ec41e515c4ec06ef4aa03f0eafa716c9f6e9` |
| BTCUSD | 4h  | `6222f3248b3b618a8e7ddfeb2ea62175927584db833f208f2495b4f00440805a` |
| ETHUSD | 5m  | `af88cdf74a2ac487af151058c58b9cb1541cea08c2e83f0d9cb3157f24cb14e3` |
| ETHUSD | 15m | `9ed2f1e5ccef50baf6828656eb96745d9fe8c17b5b8219f3e4e1dd555eb7fbc8` |
| ETHUSD | 1h  | `37dc2309e8457be3c34bcd6d05dd416d9cbf28dfe07bebc887a4e5e17353b1bd` |
| ETHUSD | 4h  | `ee6f3bcab694640416fa9984f7420d779abcdc1685e6e4aef2bf29ed01429558` |
| XRPUSD | 5m  | `060acd7da29e6d0f095563017633ca5bafce11979f520e07e49e36235c596e49` |
| XRPUSD | 15m | `bd338343cfa5f58aa032a99e9ea1df6b2c03fafab2cf441b70a62b8bc73a0d6c` |
| XRPUSD | 1h  | `f283dd1fc19508a8f273e0c7f8817f502c7b0f3d843783dbfe24db18fe526b4c` |
| XRPUSD | 4h  | `2972030dd20eda5206f39d4dd6416bc6c0d09fea683d85c43a1096dec0789875` |

---

## 7. Regenerated Staged Feature Datasets (All 12)

Regenerated into `data/staging_26b_hf/features/` (`dataset_version=26d.1.0`). All 12 passed: `cols_ok=True` (39 cols: 3 metadata + 15 quant + 21 structural), `sorted=True`, `no_dup=True`, `avail_ok=True`, `inf=0`.

| Symbol | TF | Rows (Orig → Staged) | `ret_1` NaN | `mom_20` NaN | `atr_14` NaN | `rvol_20` NaN | Med `vol_20` | Med `atr_14_norm` | Staged Feature SHA-256 |
|---|---|---|---:|---:|---:|---:|---|---|---|
| BTCUSD | 5m  | 105,061 → 105,120 | 59 → 1 | 1,180 → 20 | 825 → 13 | 1,190 → 30 | `0.00098→0.00098` | `0.00146→0.00146` | `ef8104915aed3fde2ff597fbaca432496289b9ae23c78c776c15250b99be0fbd` |
| BTCUSD | 15m |  35,020 →  35,040 | 20 → 1 |   400 → 20 | 279 → 13 |   400 → 20 | `0.00175→0.00175` | `0.00277→0.00277` | `325012545dfbf6727a4e05064d8b565573427bb47260d2b486c63515a2a86478` |
| BTCUSD | 1h  |   8,755 →   8,760 |  5 → 1 |   100 → 20 |  69 → 13 |   100 → 20 | `0.00372→0.00373` | `0.00588→0.00588` | `59d6e3e03a8c6b9732efbc57f4240708f86c8b3a8299870bfcc7ddcbe5397482` |
| BTCUSD | 4h  |   2,188 →   2,190 |  2 → 1 |    40 → 20 |  27 → 13 |    40 → 20 | `0.00792→0.00794` | `0.01194→0.01193` | `5d2faa5e1df6b26b032521f4c88d5284a73a343dceb1db9794a6d46c82d98305` |
| ETHUSD | 5m  | 105,061 → 105,120 | 59 → 1 | 1,180 → 20 | 825 → 13 | 1,192 → 32 | `0.00126→0.00126` | `0.00196→0.00196` | `a8425bbb5ae282fab80d3140557d70183ce39dcef1f2d85edc0f9f3a5ed1bb37` |
| ETHUSD | 15m |  35,020 →  35,040 | 20 → 1 |   400 → 20 | 279 → 13 |   400 → 20 | `0.00226→0.00226` | `0.00369→0.00369` | `6387a9fa1ef69920e4975bbe0a085a3b77f71770ebe345d9853b83d1cbfca42c` |
| ETHUSD | 1h  |   8,755 →   8,760 |  5 → 1 |   100 → 20 |  69 → 13 |   100 → 20 | `0.00486→0.00488` | `0.00785→0.00785` | `33a846428cc1d76d50c3da58bd2e65b4ab028d34f68ceec1882a2349fb3bd08e` |
| ETHUSD | 4h  |   2,188 →   2,190 |  2 → 1 |    40 → 20 |  27 → 13 |    40 → 20 | `0.01043→0.01047` | `0.01630→0.01633` | `e22098a84f152e893f06e656b8a5131593d23fcbf5614633ccf9981961d1cbd1` |
| XRPUSD | 5m  | 105,061 → 105,120 | 59 → 1 | 1,180 → 20 | 825 → 13 | 1,192 → 32 | `0.00139→0.00139` | `0.00204→0.00204` | `5dbd187311686d98d347e631a6fe731adaa12a91b08667c986ad10d0e1dcdba7` |
| XRPUSD | 15m |  35,020 →  35,040 | 20 → 1 |   400 → 20 | 279 → 13 |   400 → 20 | `0.00242→0.00242` | `0.00384→0.00385` | `b2e2ba27ac091bb7571643e95c24e2cdf51cdce01e94477a780c91d3a90e85c4` |
| XRPUSD | 1h  |   8,755 →   8,760 |  5 → 1 |   100 → 20 |  69 → 13 |   100 → 20 | `0.00509→0.00509` | `0.00815→0.00816` | `ebaa97b23a1fed06bfef79a2a32e41095e1c3de85b6c61b515279784c61c4fb0` |
| XRPUSD | 4h  |   2,188 →   2,190 |  2 → 1 |    40 → 20 |  27 → 13 |    40 → 20 | `0.01057→0.01064` | `0.01721→0.01722` | `6523811e4026067ab789d6aba81eca6cac15b0e03ec2da25778dcc867062a771` |

Staged feature manifest SHA-256: `8f9a024e66d46aa625c476e836e6804223d07811ebbd916275b50ed0dead6e0e`.

**Key downstream improvements:**
- **All gap-induced NaNs eliminated:** every remaining NaN in `ret_1` (1), `mom_20` (20), and `atr_14` (13) is pure warmup; `rvol_20` extras on `5m` (`10` BTC, `12` ETH, `12` XRP) are genuine zero-trailing-volume bars.
- **`atr_14` post-gap Wilder EWM carryover completely eliminated** (`gap_bars=0` across all 12 staged datasets — previously up to `3.94%` on `XRPUSD 5m`).
- **Task 26E `INVALID_GAP_IN_HORIZON` dropped to `0 (0.000%)` across all `BTCUSD` horizons:** previously `8,352 (7.95%)` at `5m H=144`, `1,824 (5.21%)` at `15m H=96`, `288 (3.29%)` at `1h H=72`, and `42 (1.92%)` at `4h H=42`.
- **Feature distributions unchanged to 4–5 decimals** (minor `0.00001`–`0.00007` shifts on `1h`/`4h` medians from restoring the missing candles).

---

## 8. Causality Verification on Staged Data

Prefix-equivalence and adversarial tail-perturbation tests across all 21 structural features on the repaired staged candles:
- `BTCUSD 4h` (`n=2,190`, cuts `400, 900, 1500, 2000`): `prefix_ok=True`, `pert_ok=True`
- `ETHUSD 1h` (`n=8,760`, cuts `1000, 3000, 6000`): `prefix_ok=True`, `pert_ok=True`
- `XRPUSD 15m` (`n=6,000`, cuts `1500, 5000`): `prefix_ok=True`, `pert_ok=True`

---

## 9. Regression Test Results

- **Focused backfill + validator suite:** `46 passed in 1.18s`
- **Full project regression suite:** **`625 passed, 7 skipped, 1 warning in 74.18s`**
- All 7 skips are expected opt-in external/DB tests (`DELTA_LIVE_TEST=1`, `TEST_DATABASE_URL`, `BACKUP_TEST_DATABASE_URL`). Zero unexpected skips or failures.

---

## 10. Original Dataset Hash Preservation

Verified byte-for-byte unchanged before and after all Task 26B-HF operations:

- **Original `data/candles/`:**
  - `BTCUSD`: `5m=3610ea29d115152a54d126bd83afa65e06d557baeedcd97bf46d4ad34d7d1344`, `15m=3a91d2ef12258507189557c6dfa32739159117ae3120066db6e84425408360d8`, `1h=8d56e20efd40f4a0a32778513f87771ccbee815d84ed0d8e60d748071972e6a0`, `4h=65d8ea73c0b094745fd169bb49b1da3636bd8723550fecf4307ebedc0d332883`
  - `ETHUSD`: `5m=e5e6adeb5c0dfa5ccee0cd273b66a4488ab88ab33855ee7c51b7421193ac8723`, `15m=63d5f6b2ef05ab4b923f1c72de1f28ae225f631a801fbb0c1bfee4ad1e8798f7`, `1h=529a1ba24b3f5934549667331050abaf4aa2c472cfa490b5936cabda42d2f176`, `4h=1e9564c1a434b223a7cddd1c82087cfcc7f422b031afee86d82bfb4a937cad93`
  - `XRPUSD`: `5m=97f4592b8e06d65b4a707344b0fddb8a858e927cac1606d76a0a5ecbb2361301`, `15m=314790e6b80555cd7a090ea8782014ca776f70eb0c5b53f7a80023b70d2b75b7`, `1h=18ccc9f4f2a2dad36ce6ed9a0b0aec18f3b4f9eb48665bee21f396fdd37123c4`, `4h=cca14403274c1711ba811b3a7510dca4214b57105e402c48e5647df598106d1e`
  - Metadata: `_reconciled.json=2b43984f3310810f1afcfe31b9b98eb8781738bf574ff3bf74e2ece6a7ff5ae8`, `coverage_report.json=638d26ce35fb15b9c7fbc86419b0dd95389b50dbe0b3cc80fa111d69c454a132`, `manifest.json=6a2424d89f48f00b390ef76dd96bd470e2e0aa1d936753fa8f1cea7083d7db97`
- **Original `data/features/`:**
  - `BTCUSD`: `5m=aa3dcb1d920d93efced489ef4033bcf8993ef86ede402a9026b35b7f9d77c990`, `15m=b7aa111ae9db63838d1b1914af910ddfabdb713fcfa5e6019103f4a259aedfb8`, `1h=6f7425adf13fa79e7ac71c12c7a42448466304f368701b3632851b2b3bffccec`, `4h=ca06a91faabf63e06774d45641f303fbd2ccf15595d94357535e5f41086ad45e`
  - `ETHUSD`: `5m=3f6be9a4bd8b2a754ac8b75a8f6f56ee1672683a7fb1fcf7ef6b6b9c9284caa4`, `15m=00243b413b79f874c876ef4c8a4ebcf036c2c4f63cc3af9f7555962e21fcf9df`, `1h=fa6f708fd3f8ed4e1d0a4910c71e6d76965293bde82d73674c1a573e4b536b11`, `4h=6ab1345d9e879dcbfd00f87232d52e4091f8cd3c491d84aa5cbe1bf2800426d8`
  - `XRPUSD`: `5m=7528fc9ea1388900c06c41685e3cf7fbeabcbc4a8a0849b74733ad2e25d09c7a`, `15m=041e025002392ecb7a7a2d09692da50feee3ac23d5b28199f84a26b8e9793865`, `1h=9224e971dd5bfef414b2650f1a7b2fcfcc634f28efaea4c29e29b52c6689240e`, `4h=c64b6b90b7fac8f79c79e37c95f06191e6fa04859ed362c550b285b57202e812`
  - Metadata: `manifest.json=3a6cba4a8718cf3b94aabc5d86f681b8a693dd776986e5d160725319bb1ff431`

---

## 11. Remaining Limitations

1. **Promotion not yet performed:** Staged datasets reside in `data/staging_26b_hf/` awaiting human approval to promote into `data/candles/` and `data/features/` (with a backup of the originals).
2. **`run_one()` resume scope:** `resume_from = max(existing_times) + step` only appends new bars past the tail; it does not repair interior holes in pre-existing files (requires a clean backfill into a new directory to heal historical holes).
3. **`data/features/manifest.json`:** Still omits metadata definitions for the 21 structural features (unchanged from Task 26D).
4. **Docs cross-reference:** `docs/ml/26E_LABEL_DESIGN.md` amendment A4 notes the pagination root cause as exclusive-`end` suspicion; update wording to match the empirically proven unaligned-`cursor` + `cursor + chunk_span` root cause upon promotion if desired.
5. **High 4h structural zone NaN rates & Task 26E fee/slippage empirical validation** remain unchanged from the 26D/26E audit.

---

## 12. Approval Gate

- **Verdict:** **`PASS` (staged repair verified; awaiting promotion approval)**
- Original datasets remain completely untouched and preserved.
- **Task 26F has NOT been started.**
- Please confirm whether to promote `data/staging_26b_hf/candles/` → `data/candles/` and `data/staging_26b_hf/features/` → `data/features/` (backing up the originals first).
