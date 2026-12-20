# Runtime Failure and Interruption Report — MASTER-AUDIT-001

**Audit date:** 2026-12-20 · **Branch/HEAD:** `feature/delta-auth-ml-intelligence` @ `950f476` · **Mode:** audit-only, no source changes.

## 1. How runtime was inspected

| Method | Detail |
|---|---|
| Full app boot | `uvicorn app.main:app` on `127.0.0.1:8765`, real `.env`, `LOG_DIR` redirected to the session scratchpad, ~115 s uptime, then SIGINT. Public Delta REST + both public WebSockets were contacted (no authenticated call, no orders). |
| Probes | `/health/live`, `/health/ready`, `/health`, `/health/market-data`, `/health/system`, `/intelligence/report` (BTCUSD, XRPUSD, DOGEUSD, invalid timeframe), POST without token, bad Host, 200-request concurrent burst. |
| Fault injection | Fake-socket reproduction of the order-flow feed reconnect logic (in-memory, scratch script, nothing written to repo). |
| Static | Code read of `main.py` lifespan, `delta_market_feed.py`, `live_order_flow.py`, `fusion.py`, `api/intelligence.py`. |

**Environment limitation:** this Mac has **no PostgreSQL** (nothing on :5432) although `.env` has `DATABASE_ENABLED=true`. DB-backed paths were therefore exercised only as a *dependency-failure* scenario, not as a healthy run. The 7 DB/backup tests that need Postgres were skipped.

## 2. Dependency map and failure propagation

```
Delta REST (public) ──► MarketDataService ──► CandleStreamManager (in-memory buffers)
Delta WS candles   ──►        │   (public-socket.india…)         │
                              │                                   ├──► /intelligence/report ──► fusion(structure, SMC, volume, order-flow)
PostgreSQL ◄─────────► DatabaseManager ◄── persistence workers    │
   │                          │                                   └──► StrategyMonitor ──► PaperTradingService ──► RiskEngine
   │                          └──► readiness (essential) ──► HealthWatchdog ──► AlertService ──► webhook/telegram
   └── if DOWN: StrategyMonitor pauses ALL bar processing; paper execution halted; /health/ready = 503

Delta WS trades+L2 (socket.india…, separate client) ──► DeltaMarketFeedClient ──► LiveOrderFlowService ──► /intelligence/report only
        (NOT in readiness, NOT in watchdog, NOT restarted if it dies)

Frontend (Vite proxy /api, injects local token) ──► all routers EXCEPT /intelligence
app/ml  : offline scripts only (no runtime import).     DeltaAuthClient : scripts only (no runtime import).
```

Blast radius summary: **PostgreSQL is the single hard dependency** (strategy + paper + readiness). **Order-flow feed is a silent leaf** (its death degrades only intelligence, but nothing reports it).

## 3. CONFIRMED failures / defects

### RT-C1 — Order-flow feed dies permanently after N lifetime disconnects — **P1 (reproduced)**
- **Component:** `DeltaMarketFeedClient.run()` — `app/exchange/delta_market_feed.py:520-562`; consumer `LiveOrderFlowService._consume` `app/intelligence/live_order_flow.py:130-139`.
- **Root cause:** `attempt` is reset to 0 only in the `else:` branch of the `try`, which executes only if `_run_session` returns *without exception* (i.e., only on shutdown). A connection that succeeds, streams, then drops is counted as another failure. After `max_reconnect_attempts` (default 10) disconnects **over the whole process lifetime**, `run()` `break`s, sets `_terminated`, and the consumer exits on `ConnectionError`. Nothing restarts either task.
- **Trigger:** 10 ordinary WS drops (hours/days of uptime on a flaky link).
- **Affected:** live order-flow → `/intelligence/report` silently falls to `no_live_state`/stale for all symbols; no alert, no health signal (see RT-C4).
- **Reproduction (executed):** fake socket that connects OK, sends one frame, then raises `ConnectionClosed`; `max_reconnect_attempts=3`. Output: `run() ended on its own after sessions = 4 | each session connected successfully | terminated = True`.
- **Contrast:** the candle client `delta_ws.py` resets `_consecutive_reconnects` on healthy sessions (line ~585) — the newer feed client regressed this.
- **Fix:** reset `attempt` once a session has received data; supervise/restart the task; surface in health.

### RT-C2 — Order-flow reports are identical for every timeframe — **P1 (live evidence)**
- **Component:** `LiveOrderFlowService.report()` `live_order_flow.py:155-203`; called per-TF in `api/intelligence.py:70-73`.
- **Root cause:** `timeframe` is only a label; every TF uses the same trailing 5-minute trade window (`default_lookback`).
- **Live evidence (BTCUSD):** 4h, 1h, 15m and 5m all returned `buy_volume=3898.0, sell_volume=3587.0, delta=311.0, cvd=311.0, book_imbalance=0.1005…`.
- **Consequence:** "multi-timeframe order flow" is a single 5-minute number reported four times; `fusion.py:140-146` adds one evidence item **per timeframe**, so a directional pressure would be counted ×4 and inflate `evidence_strength` (code-confirmed; not triggered in the sample because pressure was `balanced`). "CVD" is a 5-minute rolling delta, not session CVD.

### RT-C3 — Order-flow coverage mismatch (XRPUSD) — **P2 (live evidence)**
- Candles stream for BTCUSD/ETHUSD/XRPUSD; order-flow feed subscribes only `BTCUSD,ETHUSD` (`main.py:198`). `/intelligence/report?symbol=XRPUSD` returns `order_flow_unavailable… no_live_state_for_symbol` for all TFs while structure/SMC are populated. Honest (not fabricated) but inconsistent.
- `TRADOSPHERE_LIVE_SYMBOLS` / `TRADOSPHERE_LIVE_ORDER_FLOW` are read from **process environment only** (`os.environ`), not from `Settings`/`.env`; there is no `load_dotenv` anywhere, so putting them in `.env` has **no effect**, and they are absent from `.env.example` and README.

### RT-C4 — Live order-flow feed is invisible to health/readiness/watchdog — **P2**
- `/health/ready` listed checks: database, exchange_rest, exchange_websocket, market_data_freshness, market_data_workers, strategy_warmup, strategy_monitor, ai_provider. **No order-flow check.** `grep` shows `delta_market_feed`/`live_order_flow_service` are referenced only in `main.py` and `api/intelligence.py`. This is what turns RT-C1 into a *silent* failure.

### RT-C5 — PostgreSQL outage stops the entire strategy/paper pipeline and floods logs — **P2 (observed; fail-closed by design)**
- Observed with DB down: `/health/ready` → 503 (`database: PostgreSQL unavailable: OperationalError`); for **every** 5m/15m/1h/4h bar × symbol, `strategy_monitor` logged `Paused paper bar processing during DB outage` (4 lines per symbol per poll); `market_data_service` logged `Database persistence failed (RuntimeError)` every ~2 s; watchdog raised ERROR `Service unhealthy: database`.
- Candles/intelligence kept working (they do not need the DB) — good isolation — but **signal evaluation is coupled to DB availability**. Log volume during an outage is high (~1 line/2 s plus per-bar bursts) with no rate-limited summarisation.

### RT-C6 — Intelligence layer is not consumed by the dashboard — **P2**
- OpenAPI diff vs `frontend/src/api/client.ts`: the only backend business route with no frontend caller is `GET /intelligence/report`. Also the strategy/paper engine does not import `app.intelligence` (grep). The SMC/structure/volume/order-flow work is reachable only by curl.

### RT-C7 — Intelligence analyses only a short in-memory window — **P2 (design limitation, live evidence)**
- `/health/market-data` buffers: 5m=92, 15m=60, 1h=48, 4h=45 bars per symbol. 4h structure therefore spans ~7.5 days (first swing at bar_index 13). The 1-year Parquet history is not used at runtime. Structure/regime labels are thin after every restart.

### RT-C8 — Frontend unit tests could not be executed — **Blocked (environment)**
- `node_modules/.bin/*` are not executable (Windows-installed tree, `@esbuild/win32-x64`, `@rollup/*-win32-*` present beside darwin variants). `tsc` and `eslint` (invoked via `node …`) exit 0. `vitest run` starts (`RUN v3.2.7`) and then **hangs with no test output** (even for a single file with `--pool=forks`); killed after ~10 min and ~60 s respectively. Root cause undetermined. Not a proven product defect.

## 4. SUSPECTED risks (not reproduced)

| ID | Sev | Risk | Basis |
|---|---|---|---|
| RT-S1 | P2 | Backpressure silently drops the *oldest* feed events (`_enqueue`) and counts overflow in `malformed_dropped`, mis-classifying data loss as parse errors. | Code `delta_market_feed.py:433-445`. |
| RT-S2 | P3 | `intelligence_report` is `async def` but does CPU work (4 TFs × SMC/structure) inline. 200 concurrent requests completed with p50 0.17 s / max 0.22 s and `/health/live` stayed ≤ 10 ms — acceptable now, will degrade with deeper buffers. | Load probe. |
| RT-S3 | P3 | `app = create_app()` at import time (`main.py:434-435`) configures logging and may create `.runtime/local_api_token` on import; any tool importing `app.main` has side effects. | Code; tests work around with env isolation. |
| RT-S4 | P2 | Soak/leak behaviour unproven: only ~2 min uptime observed (RSS 107→103 MB, 5 threads, 15 handles). Earlier docs mention soak tooling; no multi-hour run was performed in this audit. | Observation window. |
| RT-S5 | P3 | `last_pong_at_monotonic: null` on the candle WS after 30 s — unclear whether heartbeat/pong is tracked. | `/health/market-data`. |

## 5. Verified-good runtime behaviours

- Startup: all workers up, warm-up `100%` within ~25 s (the Task-20A BLK-001 warm-up blocker no longer reproduces); `GET /health/live` 1–18 ms.
- Graceful SIGINT: `Shutting down → MarketDataService stopped cleanly → Application shutdown complete`, process exited, port freed.
- Live order-flow path **does** reach `/intelligence/report` for BTCUSD (non-null buy/sell/delta/CVD/book imbalance from the real Delta feed).
- Failure surfaces honestly: unknown symbol → `data_quality_ok=false`, `no_trade_reasons=[data_quality_gate_failed,…]`, no fabricated data.
- Security boundary: POST without token → 401; bad `Host` → 403; invalid timeframe → 422.
- Task-20A `BLK-002` (`logger` NameError in `trading.py`/`market_data.py`) is fixed (`logger = logging.getLogger(__name__)` present).
- No stack traces / unhandled exceptions in the run log; the only ERROR line was the DB watchdog.
- Repository untouched by the run (`git status` still only `?? data/`).

## 6. Not inspected
Authenticated Delta calls (IP whitelist / IPv6 behaviour), PostgreSQL-backed recovery after restart, AI provider calls, Windows supervisor/autostart, long-duration memory behaviour, browser rendering.
