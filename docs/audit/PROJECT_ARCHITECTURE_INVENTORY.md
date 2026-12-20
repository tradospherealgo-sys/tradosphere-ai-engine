# Project Architecture Inventory — MASTER-AUDIT-001

Snapshot: `feature/delta-auth-ml-intelligence` @ `950f476`, 238 tracked files. Line counts are physical lines (`wc -l`).

## 1. Top-level layout
| Path | Role | Size / note |
|---|---|---|
| `app/` | FastAPI backend (Python 3.12) | ≈30.8 k lines, 17 packages |
| `frontend/` | React 19 + Vite 7 + Tailwind 4 + TanStack Query + lightweight-charts | 9 pages (≈5.8 k lines), `api/` 2.1 k lines, 7 test files |
| `tests/` | pytest | 47 files, ≈17 k lines, 690 collected cases |
| `scripts/` | Ops + data tooling | 18 files; 8 PowerShell (Windows-only), supervisor, backfill, validate, features, labels, soak, DB backup |
| `alembic/` | Migrations | 5 version files; `migrations/` empty dir (legacy) |
| `docs/` | `exchange/` (1), `ml/` (6) | no architecture or runbook doc beyond README |
| `reports/` | `TASK_20A_LOCAL_PRODUCT_AUDIT.md` | prior audit (Windows host, 78/100 "NOT READY") |
| `data/` | Parquet datasets (not versioned) | candles 12 MB, features 101 MB, labels 119 MB, plus 112 MB + 113 MB + 76 MB backup/staging copies |
| `.github/workflows/ci.yml` | CI | backend (+Postgres 16) and frontend jobs; no deploy |
| Missing | `Dockerfile`, compose, IaC, `docs/architecture`, CHANGELOG, LICENSE | – |

## 2. Backend modules (by size)
| Package | Key files (lines) | Purpose | Status |
|---|---|---|---|
| `services` | `market_data_service` 1808, `strategy_monitor` 633 | Orchestrates REST discovery/backfill, WS consumer, persistence, workers, strategy loop | VERIFIED (live boot) |
| `paper_trading` | `service` 2761 | Decimal-accurate simulated broker, restart recovery | IMPLEMENTED (tests; DB path not live-run here) |
| `ai` | `provider` 1219, `service` 743, `url_security` | 7 providers, fallback, budget, SSRF guard | IMPLEMENTED (not called) |
| `database` | `models` 795, `repositories` 1082, `session` 339 | SQLAlchemy 2 / PostgreSQL / Alembic | IMPLEMENTED; **down on this host** |
| `api` | `persistence` 986, `ai_options` 576, `trading` 562, `market_data` 511, `intelligence` 81 | 45 paths / 48 operations (OpenAPI) | VERIFIED (contract diff, live probes) |
| `backtesting` | `engine` 812, `validation`, `analytics`, `runner` | Anti-look-ahead rule-strategy backtests, IS/OOS | IMPLEMENTED (tests) |
| `core` | `telemetry` 721, `security`, `health`, `watchdog`, `logging`, `api_token` | Health, soak telemetry, auth boundary | VERIFIED (live) |
| `exchange` | `delta_ws` 826, `delta_rest` 642, `delta_market_feed` 563, `delta_auth` 334, `schemas` | Delta India clients | see Exchange audit |
| `ml` | `labeling` 961, `structural` 696, `features`, `dataset`, `eligibility`, `alignment` | Offline dataset/feature/label pipeline | VERIFIED (causality) — **runtime-disconnected** |
| `intelligence` | `fusion`, `smc`, `order_flow`, `live_order_flow`, `volume`, `market_structure`, `schemas` | Context/evidence report | PARTIAL (see ML/intel audit) |
| `strategy` | `setup_generator`, `confluence`, `data_quality`, `ema_alignment`, `fibonacci`, `swings`, `indicators` | The actual trade-idea engine (liquidity sweep + Fib pivots + EMA-9) | IMPLEMENTED |
| `risk`, `execution`, `derivatives`, `alerts`, `rag`, `market_data` | engine 575; fill/funding; Black-Scholes/options 688; notifier/service; RAG; normalizer/candle_stream | supporting domains | IMPLEMENTED |

## 3. Frontend inventory
Pages: Overview, Trading Terminal, Backtesting, Options Analytics, AI Intelligence (route redirects to `/`; nav entry exists), Alerts, Performance, Trade Journal, Settings. Shared: `components/{chart,layout,ui}`, `lib/{chartAdapters,marketDerived,theme,workspace}`, `api/{client,hooks,types,queryClient}`. Vite dev/preview proxy `/api → 127.0.0.1:8000` and injects the local token (`localApiToken.js`).
Contract check: every path in `client.ts` exists in the backend OpenAPI; the backend routes **not** used by the frontend are `/intelligence/report`, `/health/{live,ready,database}`, `/market-data/rate-limit-quota`, `/`. Real-time: polling via TanStack Query (no WebSocket from browser to backend). Runtime rendering of the UI **was not exercised** in this audit; vitest was blocked.

## 4. Configuration and environment handling
`pydantic-settings` (`app/config.py`, 349 lines) reading `.env` (override `TRADOSPHERE_ENV_FILE`); `.env.example` (94 lines) documents most settings. **Gaps:** `TRADOSPHERE_LIVE_SYMBOLS`, `TRADOSPHERE_LIVE_ORDER_FLOW`, `TRADOSPHERE_SUPERVISOR_TOKEN` are raw `os.environ` reads outside `Settings` (not honoured from `.env`, undocumented). Two WS hosts are configured differently (`delta_ws_url` setting vs hard-coded constant in the market feed).

## 5. Actual vs intended architecture
| Intended (docs/commit messages) | Actual |
|---|---|
| Intelligence (SMC, structure, volume, order flow) drives signals | Intelligence is a **standalone read-only report**; strategy/paper engine uses a separate rule stack; UI does not display it |
| ML predictive layer | Offline **data** pipeline only; no model, no runtime hook |
| Authenticated Delta access | Client exists, **not wired** to the app |
| Single configuration path | Mixed `Settings` + raw env vars |
| Windows workstation product | Works on macOS for dev; ops scripts Windows-only |

## 6. Duplicate / disconnected modules
- Two analytical stacks: `app/strategy/{swings,…}` vs `app/intelligence/{market_structure,smc}` (+ SMC reused inside `app/ml/structural`) — overlapping swing/structure logic implemented more than once.
- Two WebSocket clients (candles vs trades/book) with divergent reconnect semantics (the newer one is weaker, RT-C1).
- `app/ml/*`, `DeltaAuthClient`, `migrations/` (empty): present but not on any runtime path.
- `frontend/dist`, `frontend/tsconfig*.tsbuildinfo`, `node_modules` are present in the working tree (ignored).
