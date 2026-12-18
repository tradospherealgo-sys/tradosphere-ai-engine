# TASK 20A — Tradosphere AI Engine Local Hosting & Master Product Audit

**Audit Date (UTC):** 2026-12-17 (Local: 2026-12-18 IST)  
**Repository:** `D:\Tradosphere\tradosphere-ai-engine`  
**Mode:** Local Hosting + Strict Read-Only Product Audit (Zero Source/Config/DB Fixes Applied)  
**Final Verdict:** **NOT READY — MAJOR BLOCKERS**  
**Overall Weighted Score:** **78.0 / 100**

---

## 1. Executive Summary

Tradosphere AI Engine was successfully launched locally using its existing configuration (`.env`), PostgreSQL 16 database, public Delta Exchange India REST/WebSocket feeds, Google Gemini native API, and React/Vite frontend. The codebase demonstrates strong engineering discipline in financial precision (`Decimal` accounting, Black-Scholes math), anti-look-ahead backtesting, SSRF/secret-redaction security, and automated test coverage (`211/211` backend `pytest` tests and `18/18` frontend `vitest` tests passing, plus clean TypeScript, ESLint, and Vite production build).

However, live hosting and code inspection uncovered **two P1 (Major) blockers** that prevent the live system from functioning as intended out-of-the-box:
1. **`BLK-001` (P1):** On startup or after downtime, `MarketDataService` calls `backfill_after_reconnect()` with default `lookback_intervals=5`, fetching only 5 candles per timeframe while `StrategyConfig.ema_min_warmup_bars` requires 27 completed candles (`4h` warmup would require 108 hours / 4.5 days of continuous runtime), and cross-restart `1h` gaps between hydrated DB candles and the 5-bar backfill window are never flagged in `missing_timestamps` for recovery. Every live evaluation across `BTCUSD`, `ETHUSD`, and `XRPUSD` failed with `NO_TRADE`.
2. **`BLK-002` (P1):** Both `app/api/trading.py` (`submit_manual_paper_order`) and `app/api/market_data.py` (`get_chart_analysis`) call `logger.warning(...)` inside exception-handling fallback blocks without importing `logging` or defining `logger`, turning graceful degradation into an unhandled HTTP 500 `NameError`.

In addition, **three P2 (Moderate)** and **two P3 (Minor)** blockers were identified covering post-sweep stop-loss invalidation checks, unauthenticated local mutating endpoints, ignored order-list symbol filters / ephemeral AI provider selection, uncached 15-page `/v2/products` fetches in options analytics, and minor UI polish.

---

## 2. Actual Local Hosting Status & URLs

All services were started without modifying `.env`, `.env.example`, or application code and remain running for inspection:

| Component | Status | Actual URL / Endpoint | Observed Verification |
|---|---|---|---|
| **FastAPI Backend (`uvicorn`)** | Running (PID `10688`) | `http://127.0.0.1:8000` | `GET /health` → `{"status": "healthy"}` |
| **React / Vite Frontend** | Running (`vite v7.3.8`) | `http://127.0.0.1:5173` | HTTP `200`; `/api/*` proxy → `http://127.0.0.1:8000` (`GET /api/health` → `healthy`); 0 JS console errors across all 9 routes |
| **PostgreSQL 16** | Connected | `127.0.0.1:5432` | `GET /health/database` → `connected: true`, `dialect: "postgresql"`, Alembic `0003_paper_risk_alerts (head)` |
| **Delta Exchange India REST** | Connected | `https://api.india.delta.exchange` | `1,411` products discovered (`3` eligible perpetuals subscribed: `BTCUSD`, `ETHUSD`, `XRPUSD`); live `/v2/rate_limits/quota` (`current_quota: 27`) |
| **Delta Public WebSocket** | Connected | `wss://public-socket.india.delta.exchange` | Subscribed & acknowledged (`candlestick_5m`, `candlestick_15m`, `candlestick_1h`, `candlestick_4h`); `reconnect_count: 0` |
| **Google Gemini AI** | Authenticated & Healthy | `https://generativelanguage.googleapis.com/v1beta` | `POST /ai/providers/gemini/health` → `last_health_ok: true`, `model: "gemini-3.5-flash-lite"`, `734ms`, `20` tokens |
| **Managed Background Workers** | All 5 Running | In-process (`MarketDataService` + `StrategyMonitorService` + `SystemTelemetryService`) | `ws_consumer`, `ws_persistence`, `backfill`, `daily_refresh`, `strategy_monitor` all `running: true`, `0` restarts, `0` failed DB writes (`257` successful writes) |

**Environment Note:** Inside Windows AppContainer sandbox mode (`BypassSandbox: false`), outbound loopback/TCP sockets (including PostgreSQL `127.0.0.1:5432` and Python `asyncio.ProactorEventLoop` `socketpair()`) are blocked with `WSAEACCES (10013)` or hang. Running services and `pytest` outside the sandbox (`BypassSandbox: true`) succeeds cleanly.

---

## 3. Product Architecture Assessment

- **Backend (`app/`):** Modular FastAPI service using Pydantic v2 schemas, SQLAlchemy 2.1 ORM + PostgreSQL 16 (Alembic revisions `0001`–`0003`), `httpx` async REST clients, `websockets` v17.4 client, and `asyncio` supervised worker tasks (`MarketDataService`, `StrategyMonitorService`, `SystemTelemetryService`).
- **Frontend (`frontend/src/`):** React 19 + TypeScript + Vite 7 + TanStack Query v5 + React Router v7 + Tailwind CSS v4 + `lightweight-charts` v5.4.0. Clean API client (`frontend/src/api/client.ts`) with abort/timeout handling and strict separation of confirmed vs. provisional market data.
- **Git & Repo Hygiene:** Repository has 1 base commit (`72b736a chore: establish Tradosphere AI foundation`) with extensive uncommitted/untracked working-tree additions across `app/`, `alembic/`, `frontend/`, `scripts/`, and `tests/`.
- **Architectural Strengths:**
  - Zero private exchange credentials or order-routing code; strict paper-only boundary.
  - Strict separation of concerns: deterministic strategy math cannot be overridden by AI commentary; options viability is isolated from underlying perpetual setups.
  - Bounded in-memory queues (`_pending_ws_candles` capacity 512, `_eval_keys_seen` LRU 10,000, `deque` bounds) and batched DB persistence with coalescing (`2,691` updates coalesced into `233` batches, `max_flush_latency_ms: 79.0`).
- **Architectural Risks:**
  - Missing `logger` definition in `app/api/market_data.py` and `app/api/trading.py` (`BLK-002`).
  - Startup backfill lookback (`5` intervals) misaligned with strategy warmup (`27` bars) (`BLK-001`).
  - In-memory-only runtime AI provider override (`AiProviderRegistry`) resets on restart (`BLK-005`).

---

## 4. Module-by-Module Functionality Assessment

| Route / Module | Primary Files | Live Observation & Code Audit | Status |
|---|---|---|---|
| **AI Intelligence (`/`)** | `AiIntelligencePage.tsx`, `app/ai/service.py`, `app/rag/service.py` | UI renders cleanly; `/ai/status`, `/ai/providers`, `/ai/reports`, `/rag/documents` respond `200`; Gemini health verified live. `POST /ai/analyze` not run mutatively against live DB. | Partially Verified (Read-Only + Health Ping) |
| **Overview & Market Overview (`/overview`)** | `OverviewPage.tsx`, `app/api/market_data.py` | Live API/REST/WS/Daily/DB cards all green; live `BTCUSD` price, confirmed vs. provisional separation, and `2026-12-16` UTC daily Fibonacci pivots rendered accurately. | Verified Live |
| **Trading Terminal (`/terminal`)** | `TradingTerminalPage.tsx`, `LightweightCandleChart.tsx` | Candlestick + volume + price lines render with 0 console errors; EMA9 & swings withheld cleanly due to `<27` bars (`BLK-001`). Orders ledger symbol filter ignored by backend (`BLK-005`). | Verified Live (Degraded by `BLK-001`) |
| **Options Analytics (`/options`)** | `OptionsAnalyticsPage.tsx`, `app/derivatives/options_analytics.py` | Live Delta India discovery (`BTC` 743 contracts across 7 expiries; nearest expiry: 91 eligible, 82 rejected), real bid/ask, `mark_iv`, OI, and BS Greeks verified. | Verified Live |
| **Backtesting (`/backtesting`)** | `BacktestingPage.tsx`, `app/backtesting/engine.py` | Causal slicing, OOS split, and decimal metrics verified via unit/integration tests; live `POST /backtests/run` skipped to preserve live PostgreSQL. | Verified via Tests / Code Review |
| **Trade Journal (`/journal`)** | `TradeJournalPage.tsx`, `app/api/persistence.py` | Clean empty state (`0` entries in DB), server-side filter & pagination wiring verified. | Verified Live (Empty DB) |
| **Performance (`/performance`)** | `PerformancePage.tsx`, `app/paper_trading/service.py` | `GET /performance/summary` returns `200` with explicit disclaimer and zeroed metrics (`0` executed trades). | Verified Live (Empty DB) |
| **Alerts & Risk Log (`/alerts`)** | `AlertsPage.tsx`, `app/alerts/service.py`, `app/api/trading.py` | Live active `DATA_QUALITY` alerts (`BLK-001`) and empty `/risk/events` rendered cleanly. | Verified Live |
| **Settings & Health (`/settings`)** | `SettingsPage.tsx`, `app/core/telemetry.py` | Live RSS (`129.5 MB`), CPU (`0.39%`), soak uptime (`0.03h / 72h`), 7 AI providers, and 18+7 risk/paper controls rendered. | Verified Live |

---

## 5. Deterministic Strategy Engine Assessment

Inspected `app/strategy/` (`setup_generator.py`, `confluence.py`, `swings.py`, `ema_alignment.py`, `fibonacci.py`, `indicators.py`, `data_quality.py`, `schemas.py`):
- **Strengths:**
  - **Zero Look-Ahead:** `detect_confirmed_swings` sets `confirmed_at = candles[idx + right_bars].close_time` and omits trailing unconfirmed bars. `detect_liquidity_sweeps` enforces `swing.confirmed_at <= candle.timestamp` and verifies prior bar intactness (`range(swing.bar_index + 1, k)`).
  - **EMA9 Alignment:** Standard SMA-seeded EMA across all four required timeframes (`4h`, `1h`, `15m`, `5m`), requiring `ema_min_warmup_bars = 27`, strict ascending timestamps, and both price-vs-EMA and positive/negative slope (`latest_ema > prev_ema`).
  - **Previous UTC Daily Pivots:** Strictly selects `00:00Z`–`00:00Z` completed prior UTC day (`2026-12-16` verified live for `BTCUSD`: `H=45220.0`, `L=42491.0`, `C=44019.5`, `PP=43910.17`, `R1=44952.64`, `S1=42867.69`).
  - **Data Quality & Fail-Closed:** Rejects non-UTC timestamps, gaps, stale feeds (`max_staleness_multiplier=2.0`), malformed OHLCV, and option instruments (`is_underlying_only=False` rejected).
- **Weaknesses & Gaps:**
  - **`BLK-001` Starves Live Strategy:** Live monitor evaluated 18 times (`BTCUSD`, `ETHUSD`, `XRPUSD` across `5m`/`15m`/`1h`/`4h`) and rejected 100% (`18/18`) because `4h` only has 6 confirmed bars (`< 27`) and `1h` has 10 confirmed bars with an unrecovered internal gap (`12:00Z` → `14:00Z`).
  - **`BLK-003` Post-Sweep Invalidation Missing:** `evaluate_trade_setup` inspects `sweeps[-1]` within `sweep_lookback_bars=20` without verifying that candles *after* `sweep_candle_timestamp` up to `evaluation_time` have not already broken `stop_loss`.
  - **Design Scope Note:** `detect_liquidity_sweeps` only detects single-candle sweeps (penetration and reclaim on the same candle `k`) rather than multi-candle reclaims; `confluence.py` only matches `swing_retracement` when `swing_retracement.direction == direction`, which skips swing-fib confluence if the swept swing itself flipped the most recent impulse anchor direction.

---

## 6. AI Intelligence Assessment

Inspected `app/ai/` (`provider.py`, `service.py`, `schemas.py`, `url_security.py`) and `app/rag/` (`service.py`, `schemas.py`):
- **Configuration & Live Health:** Configured provider is `gemini`, model `gemini-3.5-flash-lite`, `api_key_configured: true`, `ai_allow_fallback: false`. Live probe `POST /ai/providers/gemini/health` succeeded (`last_health_ok: true`, `734ms`, `20` tokens).
- **Safety & Determinism:** System prompt explicitly forbids overriding deterministic verdicts or inventing metrics; `deterministic_verdict` and `calculations` are populated directly from `evaluate_trade_setup` outside the LLM response; `AiStructuredInterpretation` enforces strict JSON schema validation.
- **Prompt Injection & RAG Containment:** `contains_prompt_injection()` flags override phrasing in questions/excerpts, wrapping them inside `untrusted_user_question` and `untrusted_retrieved_personal_knowledge` JSON keys; `KnowledgeDocumentInput` blocks `http://`, `https://`, and `ftp://` source keys.
- **Security & Error Handling:** `app/ai/url_security.py` implements DNS-pinned `ValidatedNetworkBackend`, blocks cloud metadata hosts, blocks private/loopback IPs for cloud providers, requires HTTPS, and disables redirects (`follow_redirects=False`, `trust_env=False`). `sanitize_ai_error()` and `redact_secrets()` strip API keys.
- **Limitation:** `POST /ai/analyze` was not invoked against the live server because it persists to `ai_research_reports` in PostgreSQL (strict read-only audit rule). Runtime provider/model switching (`PUT /ai/providers/select`) is in-memory only (`BLK-005`).

---

## 7. Delta Exchange India Integration Register

| Interface / Channel | Implementation Status | Verification Classification | Live Evidence / Notes | Priority & Relevance |
|---|---|---|---|---|
| `GET /v2/products` (paginated) | Implemented (`DeltaRestClient.get_all_products`) | **Verified with real public exchange data** | Returned `1,411` live products (`3` perpetuals selected; options catalogued) | **P0 Critical** (contract specs, tick/step, expiry) |
| `GET /v2/history/candles` (5m, 15m, 1h, 4h, 1d) | Implemented (`DeltaRestClient.get_historical_candles`) | **Verified with real public exchange data** | Confirmed candles for `BTCUSD`, `ETHUSD`, `XRPUSD` + `1d` UTC session `2026-12-16` | **P0 Critical** (strategy, pivots, backfill, backtests) |
| `GET /v2/tickers` & `/v2/tickers/{symbol}` | Implemented (`DeltaRestClient.get_tickers`, `get_ticker`) | **Verified with real public exchange data** | Live option quotes, bid/ask, OI, `mark_iv`, exchange Greeks (`BTC` 743 contracts) | **P0 Critical** (options analytics & risk) |
| `GET /v2/rate_limits/quota` | Implemented (`DeltaRestClient.get_rate_limit_quota`) | **Mock-tested** + probed directly (`current_quota: 27`) | Client method verified in unit tests; raw Delta URL probed live | **P2 Medium** (rate-limit observability; unused by `MarketDataService`) |
| Public WS `candlestick_{5m,15m,1h,4h}` | Implemented (`DeltaPublicWsClient`) | **Verified with real public exchange data** | Connected to `wss://public-socket.india.delta.exchange`, acked all 12 streams, `2,691+` live provisional updates coalesced, `0` reconnects | **P0 Critical** (live provisional candles & rollover triggers) |
| Public WS heartbeat (`ping`/`pong`) | Implemented (`DeltaPublicWsClient`) | **Connected / Mock-tested** | Heartbeat interval `20s`, pong timeout `10s`; no live timeout triggered during audit | **P1 High** (connection liveness) |
| WS Reconnection & Gap Backfill | Implemented (`DeltaPublicWsClient` + `CandleStreamManager`) | **Mock-tested** (broken warmup sizing live — `BLK-001`) | Reconnect count `0` during live session; startup backfill only pulled 5 bars | **P0 Critical** |
| Order Book (L2), Trades, Ticker WS, Mark/Index/Funding REST | Not implemented | **Not implemented** | Not required for current candle-based perpetual strategy; option bid/ask comes from `/v2/tickers` REST | **P3 Low** (optional future enhancement for live L2 spread/funding) |
| Private Auth / Orders / Wallet / Positions | Intentionally omitted | **Verified absent** | AST/regex search across `app/` confirmed zero HMAC signing or private order endpoints | **Safety Invariant** |

---

## 8. Options Analytics Assessment

Inspected `app/derivatives/black_scholes.py` and `app/derivatives/options_analytics.py`:
- **Live Verification (`BTC`):** Discovered `743` contracts across `7` expiries (`2026-12-18` through `2027-02-26`). Nearest expiry (`2026-12-18T12:00:00Z`) evaluated `91` eligible and `82` rejected contracts (`spot_price: 46268.6`).
- **IV Provenance & Greeks Precision:** Strictly uses exchange `mark_iv` (`iv_source_used_for_greeks: "exchange_mark_iv"`) for European Black-Scholes Greeks (`delta`, `gamma`, `theta_per_day`, `vega_per_1pct`, `rho_per_1pct`) on ACT/365 (`SECONDS_PER_YEAR`). Independently solves `model_derived_iv` from mid price using safeguarded Newton-Raphson + bisection without substituting it into Greeks when `mark_iv` is missing.
- **Conservative Gating:** Rejects wide spreads (`> 8.0%` default; e.g., `P-BTC-30000-181226` rejected at `46.15%` spread), stale quotes (`> 120s`), low OI, reduce-only contracts, inverted quotes, and missing `contract_value`/`tick_size`.
- **Weakness (`BLK-006`):** Every request to `/options/underlyings`, `/options/chain`, or `/options/analyze-contract` re-fetches all `1,411` products over ~15 paginated REST requests without short-TTL caching.

---

## 9. Paper Trading & Risk Management Assessment

Inspected `app/paper_trading/service.py` and `app/risk/engine.py`:
- **Risk Controls:** Fail-closed `evaluate_trade_risk()` validates positive equity/cash, daily loss limit + UTC midnight lockout, post-loss & inter-trade cooldowns, max open positions (`3`), per-instrument/underlying/total exposure caps, stop distance bounds (`0.1%`–`15%`), min R:R (`1.5`), exchange `ContractSpec` (`tick_size`, `contract_value`, `quantity_step`, `min_quantity`), and fresh two-sided option quotes.
- **Paper Accounting & Lifecycle:** Strict `Decimal` math, `SELECT ... FOR UPDATE` row locking in PostgreSQL, DB-unique `idempotency_key` replay protection, simulated slippage snapped to `tick_size`, per-side fee deduction, partial target exits quantized to `quantity_step`, optional breakeven stop move after TP1, and conservative stop-loss precedence on ambiguous bars.
- **Observed Issues:**
  - `app/api/trading.py:286` raises `NameError` (`logger` undefined) if Delta REST enrichment fails (`BLK-002`).
  - `GET /paper/orders` ignores `symbol` and `status` query params sent by `TradingTerminalPage` (`BLK-005`).
  - Live order submission/closing was not executed against PostgreSQL per read-only safety rules; verified via unit/integration tests (`test_risk_paper_alerts_monitor.py`, `test_task18d_precision.py`).

---

## 10. Backtesting & Quantitative Integrity Assessment

Inspected `app/backtesting/engine.py`, `historical_data.py`, `analytics.py`, and `validation.py`:
- **Look-Ahead & Data Integrity:** `_CausalSliceIndex` uses `bisect_right` on `close_time <= eval_time`, ensuring future bars/daily sessions never leak. `validate_historical_dataset()` detects unaligned timestamps, duplicates, and gaps without fabricating missing bars.
- **Execution Assumptions:** Limit entry checks start on the trigger bar *strictly after* `setup_timestamp`; gaps through SL prior to fill expire as `INVALIDATED_BEFORE_FILL`; ambiguous bars hitting both SL and TP conservatively settle at SL (`STOP_LOSS_AMBIGUOUS_BAR`); fees and adverse slippage apply in `Decimal` with `quantize_to_step` and `snap_price_to_tick`.
- **OOS Validation & Overfitting Checks:** `run_train_test_backtest()` slices the in-sample dataset at `split_timestamp`, locks `BacktestConfig` (`config_hash`), flags low sample size (`< min_reliable_sample_size`), win-rate drop, average-R drop, and PF degradation.
- **Weaknesses:** Inherits `BLK-003` (no post-sweep SL invalidation check inside `evaluate_trade_setup`); live `POST /backtests/run` was not executed against live PostgreSQL due to read-only constraints.

---

## 11. Frontend UX & Design Assessment

- **Runtime & Build:** All 9 routes (`/`, `/overview`, `/terminal`, `/options`, `/backtesting`, `/journal`, `/performance`, `/alerts`, `/settings`) rendered cleanly in headless Chrome with **0 JavaScript console errors** and **0 uncaught exceptions** (only `favicon.ico` returned 404). `tsc --noEmit`, `eslint .`, `vitest run` (`18/18`), and `vite build` all passed.
- **Visual & Functional Quality:** Compact dark/light terminal design with amber accents, consistent `Badge`/`Card`/`Table`/`StatePanel` primitives, clear `PersistenceUnavailableState` and `EmptyState` messaging, and `lightweight-charts` v5 rendering with theme/timezone updates in-place without chart flicker.
- **UX Gaps:** Missing `favicon.ico`; `TradingTerminalPage` orders ledger fails to filter by selected symbol (`BLK-005`); `SettingsPage` disables all 7 AI provider "Test Health" buttons concurrently when checking one provider; root `/` lands on AI Intelligence while Overview is at `/overview`.

---

## 12. Security & Reliability Assessment

- **Verified Protections:**
  - Zero real-money exchange endpoints, API keys, or HMAC signing in `app/`.
  - `SecretRedactionFilter` + `redact_secrets()` mask Bearer tokens, OpenAI/Gemini/Groq key prefixes, passwords, and PostgreSQL DSNs in logs and API errors.
  - DatabaseManager connects as a non-superuser PostgreSQL role (`verified` in `scripts/verify_postgres_live.py` design and `alembic` ownership) and sanitizes DB exception strings (`type(exc).__name__`).
  - CORS restricted to localhost Vite ports (`5173`, `4173`) with `allow_credentials=False`; HTTP security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`) applied to all responses.
  - SSRF/DNS-rebinding protection in `app/ai/url_security.py`.
  - Backup (`scripts/backup_db.ps1`) and safe restore (`scripts/restore_db.ps1` refusing live overwrite without `-ForceLiveRestore` and taking pre-restore backup) present, with existing dump `backups/tradosphere_20261217_133756Z.dump`.
- **Security Weaknesses:**
  - **`BLK-004`:** No authentication or inbound rate limiting on mutating/cost-incurring endpoints (`/paper/account/reset`, `/risk/config`, `/ai/analyze`, `/backtests/run`, `/rag/documents`). Safe only while strictly bound to `127.0.0.1` for single-user use.

---

## 13. Test Execution Results

All tests ran cleanly without altering tests, configuration, or live PostgreSQL data:

| Suite / Check | Scope & Mode | Result | Notes |
|---|---|---|---|
| **Backend `pytest -q`** | `211` unit & integration tests (SQLite `tmp_path` + `httpx.MockTransport` + `Settings(_env_file=None)`) | **211 passed, 0 failed, 0 skipped** (59.63s) | Hung in Windows sandbox (`BypassSandbox: false`) on `asyncio` loopback `socketpair()`; ran cleanly with `BypassSandbox: true` |
| **Frontend `vitest run`** | `7` test files (`App`, `Dashboard`, `Charts`, `AiAndOptions`, `OperationsAndTrading`, `Phase5Remediation`, `Task18CWiring`) | **18 passed, 0 failed, 0 skipped** (11.22s) | Executed in sandbox (`BypassSandbox: false`) |
| **Frontend `tsc --noEmit`** | TypeScript strict typecheck | **Passed (0 errors)** | Executed in sandbox |
| **Frontend `eslint .`** | ESLint static analysis | **Passed (0 errors/warnings)** | Executed in sandbox |
| **Frontend `vite build`** | Production bundle (`tsc -b && vite build`) | **Passed (4.52s)** | Output `frontend/dist/` (gitignored) |
| **Headless Chrome Route Audit** | All 9 live routes on `http://127.0.0.1:5173` | **9/9 rendered, 0 JS console errors** | `favicon.ico` returned 404 |
| **Live DB / Mutating E2E** | `verify_postgres_live.py`, `POST /paper/orders`, `POST /backtests/run`, `POST /ai/analyze`, 72h soak | **Skipped (Safety Rules)** | Skipped to preserve live PostgreSQL state |

---

## 14. Verified vs. Unverified Capabilities

- **Verified Live (Running Services):** FastAPI startup & health, PostgreSQL 16 connection & Alembic `head`, Delta REST product discovery (`1,411` products) & rate quota, Delta public WS (`12` candlestick channels, `0` reconnects), UTC daily `1d` candle & Fibonacci pivots, Options chain discovery & BS Greeks (`BTC`), Gemini health probe (`gemini-3.5-flash-lite`), 5 supervised workers, batched WS persistence, and all 9 frontend routes in headless Chrome.
- **Verified via Isolated Tests Only:** Full `POST /ai/analyze` LLM structured JSON parsing with mocked HTTP, RAG BM25 ingestion/retrieval, paper trading fills/partial exits/SL/TP/cooldowns/lockout, chronological backtester + OOS split, and DB outage failover.
- **Unverified Live (Read-Only Audit Constraint or Blocked by `BLK-001`):** End-to-end live `LONG`/`SHORT` signal generation & auto-paper execution (blocked by `BLK-001` `< 27` `4h` bars), live `POST /ai/analyze` persistence, live `POST /backtests/run` execution, actual `pg_restore` drill, and 72-hour continuous soak endurance (`0.03h` elapsed).

---

## 15. Weighted Score (Out of 100)

| Category | Weight | Score | Confidence | Key Evidence & Deductions |
|---|---:|---:|---|---|
| Core architecture and engineering quality | 10 | 8.0 | High | Clean modular FastAPI/React architecture, Alembic, bounded queues; `-2.0` for missing `logger` in 2 routers (`BLK-002`) & in-memory AI selection (`BLK-005`). |
| Trading strategy correctness | 15 | 9.5 | High | Strict anti-look-ahead math & fail-closed validation; `-5.5` for `BLK-001` starving live signals on startup/downtime (`6 < 27` bars) & `BLK-003` missing post-sweep SL invalidation. |
| Market data and Delta integration | 12 | 9.0 | High | Live Delta REST + WS verified with coalesced DB writes; `-3.0` for `BLK-001` insufficient 5-bar startup backfill / unrecorded cross-restart gap & `BLK-006` uncached `/v2/products`. |
| AI intelligence and reliability | 8 | 7.0 | Medium | Live Gemini health passed, strong SSRF & injection guards; `-1.0` for unverified live `/ai/analyze` write path (read-only rule) & ephemeral provider selection (`BLK-005`). |
| Options analytics | 8 | 7.0 | High | Verified live on `BTC` chain, accurate BS Greeks & `mark_iv` provenance; `-1.0` for uncached 15-page `/v2/products` fetches per call (`BLK-006`). |
| Paper trading and risk management | 12 | 9.5 | Medium-High | Fail-closed Decimal engine, row locking, idempotency, zero exchange auth; `-2.5` for `BLK-002` crash on REST enrichment error, `BLK-005` order filter bug, & unverified live PG trade cycle. |
| Backtesting and quantitative integrity | 10 | 8.5 | Medium-High | Causal slicing, OOS split, conservative intrabar rules; `-1.5` for inheriting `BLK-003` & unverified live PG `/backtests/run`. |
| Frontend and user experience | 10 | 8.0 | High | 0 JS console errors across 9 routes, 18/18 tests, clean `lightweight-charts`; `-2.0` for `BLK-005` order filter mismatch, shared health-button spinner, & `favicon.ico` 404. |
| Security and data integrity | 10 | 7.5 | High | Secret redaction, SSRF pinning, non-superuser PG role, CORS/headers; `-2.5` for `BLK-004` zero inbound auth/rate-limiting on mutating endpoints. |
| Operational readiness and monitoring | 5 | 4.0 | High | Live workers, telemetry, backup/restore scripts; `-1.0` for 72h soak uncompleted & monitor rejecting all streams due to `BLK-001`. |
| **TOTAL** | **100** | **78.0** | **High** | **Strong engineering core undermined by 2 P1 runtime blockers.** |

---

## 16. P0 / P1 / P2 / P3 Blocker Register

### `BLK-001` — P1 (Major): Insufficient Startup/Reconnect Backfill Lookback & Unrecorded Cross-Restart Candle Gaps
- **Affected Module:** Market Data Ingestion & Strategy Warmup (`MarketDataService`, `CandleStreamManager`)
- **Exact Files:** `app/services/market_data_service.py` (`_discover_and_activate_locked`, `_run_reconnect_backfill`), `app/market_data/candle_stream.py` (`backfill_after_reconnect`, `hydrate_confirmed_candles`)
- **Observed Behaviour:** `_run_reconnect_backfill()` calls `backfill_after_reconnect()` with default `lookback_intervals=5`, fetching only 5 candles per timeframe. Additionally, when DB hydration loads an older bar (e.g., `1h` at `12:00Z`) and the 5-bar backfill starts at `14:00Z`, the internal gap (`13:00Z`) is never recorded in `state.missing_timestamps` and never backfilled.
- **Expected Behaviour:** Startup and reconnect backfill should ensure at least `ema_min_warmup_bars` + swing buffer (e.g. `>= 35–60` completed candles per resolution) are hydrated/backfilled and scan the combined hydrated + backfilled series for internal gaps so `_periodic_backfill_loop` repairs them automatically.
- **Evidence:** Live `/monitoring/status`, `/strategy/signals`, `/alerts`, and `/options/chain` rejected `BTCUSD`, `ETHUSD`, `XRPUSD` (`18/18` evaluations `NO_TRADE`) with `Insufficient completed candles for 4h: 6 < 27` and `Missing candle gap in 1h between 2026-12-17T12:00:00+00:00 and 2026-12-17T14:00:00+00:00`.
- **Impact:** Live autonomous strategy monitor, Trading Terminal EMA9/swings on `4h`/`1h`, AI deterministic verdict, and options underlying context cannot emit valid signals until 108 hours (4.5 days) of continuous uptime accumulate.
- **Conditions:** Every fresh startup or restart after >5-candle downtime.
- **Recommended Remediation Direction:** Pass explicit warmup `lookback_intervals` (e.g. `>= 40`) in `_run_reconnect_backfill()` when stream depth is below warmup, and recompute internal gaps across `state.entries` after `backfill_and_confirm()`.

### `BLK-002` — P1 (Major): Undefined `logger` Causes `NameError` (HTTP 500) in API Exception Fallbacks
- **Affected Module:** Trading & Market-Data API Routers
- **Exact Files:** `app/api/trading.py` (line `286` in `submit_manual_paper_order`), `app/api/market_data.py` (line `362` in `get_chart_analysis`)
- **Observed Behaviour:** Both files call `logger.warning(...)` inside `except Exception` fallback blocks without `import logging` or `logger = logging.getLogger(__name__)`.
- **Expected Behaviour:** Fallback handlers should log a sanitized warning and continue graceful degradation (fail-closed RiskDecision in `POST /paper/orders`, stream-buffer fallback in `GET /market-data/chart-analysis`).
- **Evidence:** Confirmed by direct file inspection and Python AST scan across `app/**/*.py`.
- **Impact:** Transient Delta REST errors during manual paper orders or DB query errors during chart analysis produce unhandled HTTP 500 `NameError` crashes instead of graceful fail-closed responses.
- **Conditions:** Any exception inside `md.rest_client.get_all_products()`/`get_ticker()` in `submit_manual_paper_order` or `_load_from_db()` in `get_chart_analysis`.
- **Recommended Remediation Direction:** Add `import logging` and `logger = logging.getLogger(__name__)` to both modules and add unit tests triggering those exception paths.

### `BLK-003` — P2 (Moderate): Deterministic Strategy Does Not Check Post-Sweep Stop-Loss Invalidation
- **Affected Module:** Deterministic Strategy Engine
- **Exact Files:** `app/strategy/setup_generator.py` (lines `266–316`), `app/strategy/swings.py` (lines `90–156`)
- **Observed Behaviour:** `evaluate_trade_setup` takes the latest sweep in the 20-bar lookback window and derives `stop_loss` from `sweep_extreme_price`, without checking whether candles *after* `sweep_candle_timestamp` up to `evaluation_time` already broke `stop_loss`.
- **Expected Behaviour:** A setup whose stop-loss was already breached by subsequent completed candles prior to `evaluation_time` should be invalidated (`NO_TRADE`).
- **Evidence:** Code inspection of `setup_generator.py` lines `266–316`.
- **Impact:** Strategy and backtester can emit setups whose stop-loss was already violated before the signal timestamp.
- **Conditions:** When a sweep occurred 2–19 bars before `evaluation_time` and price breached `stop_loss` afterward while MTF EMA9 remained aligned.
- **Recommended Remediation Direction:** Scan completed trigger candles after `sweep.sweep_candle_timestamp` and reject the sweep if `low <= stop_loss` (LONG) or `high >= stop_loss` (SHORT).

### `BLK-004` — P2 (Moderate): No Authentication or Inbound Rate Limiting on Mutating / Cost-Incurring Endpoints
- **Affected Module:** FastAPI Application Security Boundary
- **Exact Files:** `app/main.py`, `app/api/trading.py`, `app/api/ai_options.py`, `app/api/persistence.py`
- **Observed Behaviour:** Mutating endpoints (`POST /paper/account/reset`, `PUT /risk/config`, `PUT /ai/providers/select`, `POST /rag/documents`, `POST /ai/analyze`, `POST /backtests/run`) accept unauthenticated requests without rate limits.
- **Expected Behaviour:** Sensitive/mutating and LLM-invoking endpoints should enforce local token/session authentication and rate limiting if ever exposed beyond single-user loopback.
- **Evidence:** Inspection of all 4 FastAPI routers and `app/main.py`.
- **Impact:** Any local process or non-CORS client can reset paper accounts, alter risk limits, or trigger billable Gemini API calls.
- **Conditions:** Continuous whenever backend is running.
- **Recommended Remediation Direction:** Add optional local API token middleware and per-IP/route rate limiting.

### `BLK-005` — P2 (Moderate): Paper Orders Endpoint Ignores Symbol Filter & AI Provider Selection Is Ephemeral
- **Affected Module:** Paper Trading API & AI Registry
- **Exact Files:** `app/api/trading.py` (lines `243–254`), `frontend/src/api/client.ts` (lines `598–603`), `frontend/src/pages/TradingTerminalPage.tsx` (line `100`), `app/ai/provider.py` (`select_provider`)
- **Observed Behaviour:** `TradingTerminalPage` passes `symbol` to `GET /paper/orders`, but `list_paper_orders` only accepts `limit` and `offset`, silently returning all symbols. Separately, `PUT /ai/providers/select` stores provider/model selection only in memory, reverting to `.env` on restart.
- **Expected Behaviour:** `GET /paper/orders` should filter by `symbol` and `status` when provided; runtime AI provider/model selection should persist if expected across restarts.
- **Evidence:** Direct code comparison of `app/api/trading.py` vs. `frontend/src/api/client.ts` and `app/ai/provider.py`.
- **Impact:** Misleading per-instrument order history in the Trading Terminal and unexpected AI model reset on server restart.
- **Conditions:** Multiple symbols traded in paper mode; backend restart after switching AI provider/model in UI.
- **Recommended Remediation Direction:** Add `symbol` and `status` query filters to `list_paper_orders`/`PaperTradingService.list_orders`, and persist active AI provider selection if desired.

### `BLK-006` — P2 (Moderate): Uncached Multi-Page `/v2/products` Calls in Options Analytics
- **Affected Module:** Options Analytics Service
- **Exact Files:** `app/derivatives/options_analytics.py` (`_fetch_option_products_map`, lines `437–445`)
- **Observed Behaviour:** Every call to `/options/underlyings`, `/options/chain`, or `/options/analyze-contract` re-fetches all `1,411` products (~15 paginated REST requests) with zero TTL cache.
- **Expected Behaviour:** Cache the option product catalogue briefly (e.g., 30–60s TTL) to avoid redundant REST pagination and rate-limit consumption.
- **Evidence:** Live backend logs showing ~15 `/v2/products` requests per `/options/chain` call alongside `/v2/rate_limits/quota` (`current_quota: 27`).
- **Impact:** Unnecessary latency and rapid Delta public REST quota consumption during active options browsing.
- **Conditions:** Every options endpoint call.
- **Recommended Remediation Direction:** Add a short-TTL async cache with lock around `_fetch_option_products_map()`.

### `BLK-007` — P3 (Minor): Missing `favicon.ico` (404) & Shared Health-Button Loading State in Settings
- **Affected Module:** Frontend Static Assets & Settings UX
- **Exact Files:** `frontend/index.html`, `frontend/src/pages/SettingsPage.tsx` (lines `348–356`)
- **Observed Behaviour:** Browser requests to `/favicon.ico` return HTTP 404; clicking "Test Health" on one AI provider disables and changes the label to `"Checking..."` on all 7 provider cards simultaneously.
- **Expected Behaviour:** Serve a local favicon and track pending health-check state per `provider_id`.
- **Evidence:** Headless Chrome network log (`404` on `/favicon.ico`) and `SettingsPage.tsx` inspection.
- **Impact:** Minor browser network noise and minor Settings UI feedback ambiguity.
- **Conditions:** Initial page load; clicking "Test Health" in Settings.
- **Recommended Remediation Direction:** Add a local SVG/ICO favicon and track `checkingProviderId` in `SettingsPage.tsx`.

---

## 17. Important Limitations & Missing Evidence

1. **Read-Only Audit Boundary:** Mutating live endpoints (`POST /paper/orders`, `POST /paper/account/reset`, `PUT /risk/config`, `POST /backtests/run`, `POST /ai/analyze`, `POST /rag/documents`) and `scripts/verify_postgres_live.py` / `scripts/restore_db.ps1` were **not** executed against the live PostgreSQL database to strictly preserve existing database state.
2. **End-to-End Live Signal Generation Unverified:** Because `BLK-001` prevented live `4h` and `1h` streams from reaching `27` completed candles, no live `LONG` or `SHORT` signal—and thus no live automated paper fill—occurred during the hosting window.
3. **72-Hour Soak Test:** Not executed (`0.03h / 72.00h` elapsed at audit time), per safety rule #11.

---

## 18. Product Maturity Assessment

The system is at an **Advanced Alpha / Pre-Personal-Production Prototype** stage: the core mathematical, risk, backtesting, database schema, security redaction, and UI foundations are cohesive and unusually disciplined for an automated trading intelligence workstation, but **two P1 defects (`BLK-001`, `BLK-002`)** prevent the live trading-intelligence loop from operating reliably out-of-the-box without manual multi-day warmup.

---

## 19. Recommended Remediation Order

1. **Fix `BLK-001` (P1):** Increase startup/reconnect backfill lookback to satisfy strategy warmup (`>= 40–60` bars per timeframe) and run post-backfill gap detection across hydrated + fetched candles.
2. **Fix `BLK-002` (P1):** Add `logger = logging.getLogger(__name__)` in `app/api/trading.py` and `app/api/market_data.py` with regression tests for exception fallback paths.
3. **Fix `BLK-003` (P2):** Add post-sweep stop-loss invalidation checks in `evaluate_trade_setup`.
4. **Fix `BLK-005` & `BLK-006` (P2):** Wire `symbol`/`status` filters in `GET /paper/orders`, add short-TTL caching to `_fetch_option_products_map()`, and decide on persistent storage for runtime AI provider selection.
5. **Harden `BLK-004` & `BLK-007` (P2/P3):** Add optional API auth + rate limiting if non-loopback access is ever planned, fix `SettingsPage` per-provider health indicator, and add a local favicon.
6. **Re-verify & Soak:** Run live `verify_postgres_live.py`, end-to-end paper/backtest/AI verification, and only then proceed to Task 19 / 72-hour soak testing.

---

## 20. Final Audit Verdict

**Verdict:** **`NOT READY — MAJOR BLOCKERS`**  
**Overall Score:** **`78.0 / 100`**
