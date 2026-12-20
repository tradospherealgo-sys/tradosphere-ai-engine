# TASK-27A-C — Stabilisation Blocker Closure Report

**Date:** 2026-12-20 · **Branch:** `feature/delta-auth-ml-intelligence` @ `950f476` (nothing committed/pushed)
**Status: PARTIAL (updated after PostgreSQL approval).** Items 1, 2 and 3 are COMPLETE and evidenced. Items 4 and 5 are delivered as designs/contracts only, as instructed; decisions are pending. Two backup tests remain BLOCKED (need host `pg_dump`/client tools) and one live-feed smoke test is opt-in.

## 0. Starting state
Read `TASK_27A_STABILISATION_REPORT.md`. Worktree on entry = the uncommitted 27A work (11 modified, 6 new, plus untracked `data/`, `docs/audit/`); all preserved. Baseline: 731 passed / 7 skipped.

## 1. PostgreSQL verification — COMPLETE (after approval)
Initially blocked (no local PostgreSQL, Docker daemon off, no Compose file). On approval: started Docker Desktop, pulled `postgres:16-alpine`, ran a disposable container `tradosphere-pg-test27` bound to `127.0.0.1:55432` (test-only credentials, database `tradosphere_test`), then **removed the container** and quit Docker Desktop. The `postgres:16-alpine` image remains in the local Docker cache.
- `tests/test_postgres_integration.py`: **4 passed** (migrations reach head & match ORM, statement timeout enforced, unreachable PG fails fast, paper idempotency under concurrent writers). Note: this file holds 4 tests; the audit's "7 skipped" also counted other opt-in tests.
- Full suite with `TEST_DATABASE_URL` set: **744 passed, 3 skipped, 0 failed**. Remaining skips: `test_delta_market_feed.py:476` live-feed smoke (opt-in `DELTA_LIVE_TEST=1`), and 2 in `test_task22_backup.py` — **BLOCKED**: need `BACKUP_TEST_DATABASE_URL` and host PostgreSQL client tools (`pg_dump`), not installed; not claimed as passed.
- **Real outage/recovery drill** (`DatabaseManager` against the container; script in session scratchpad): connect + write OK → `docker stop` → 30 pings all `connected=False` with **1** failure log line; a write raised `DatabaseUnavailableError` (not silently dropped) → `docker start` → reconnected in ~1 s via `ensure_connected`, 1 `connectivity recovered` log line → write succeeded; table rows `['before','after']` (the during-outage write was correctly refused, no duplicate/ghost rows).
- Not covered: the strategy monitor/paper trading against real PostgreSQL during an outage (control flow proven with SQLite stand-in in 27A); a multi-day soak.

## 2. Failed order-flow feed recovery — COMPLETE
**Reproduced:** after budget exhaustion the run loop `break`s and `state=failed` was terminal until a manual `start()` (27A report §11).
**Design (bounded):** after the per-cycle retry budget is exhausted the client stays visibly `failed`, cools down `recovery_cooldown_seconds` (default 60 s, doubling, capped at 900 s), then starts a fresh budget. At most `max_recovery_cycles` (default 5) cycles in a row; a *stable* session (data + ≥ `stable_session_seconds`) resets the cycle count; a flapping feed never does. After the last cycle: `recovery_exhausted=true`, run loop ends (terminal; manual `start()` still works and resets everything). `0` disables auto-recovery. Worst-case attempts are therefore bounded: `(1 + cycles) × (1 + max_reconnect_attempts)` connection attempts between stable sessions. The cool-down is a plain cancellable `asyncio.sleep`; `aclose()` during cool-down ends cleanly with no reconnect and reports `disconnected` (an intentional stop is no longer shown as `failed`).
**Files:** `app/exchange/delta_market_feed.py` (new params, `recovery_*` health fields and snapshot keys `recovery_cycles`, `max_recovery_cycles`, `recovery_exhausted`, `next_recovery_in_seconds`). Existing readiness/watchdog consume `state` unchanged.
**Tests (5 new, in `test_order_flow_lifecycle_27a.py`):** auto-recovery from `failed`; repeated failure bounded (exact connection count 6); flapping after recovery doesn't reset cycles; shutdown during cool-down clean (no reconnect, no loop exceptions); manual restart after exhaustion.
**Runtime evidence (real sockets, local throwaway server `ws://127.0.0.1:8799`, no external services):**
```
0.02s healthy   | 0.08s reconnecting fails=1 | 0.19s reconnecting fails=2
0.34s failed (fails=3, recov=1)             <- budget exhausted, cooling down
0.95s healthy   <- automatic recovery       | 0.99s reconnecting (server dropped again)
1.00s SERVER OFF -> 1.16s failed (recov=2)  <- bounded cycle 2
2.20s SERVER BACK -> 2.32s healthy (trades resume), stable at 4.00s: fails=0 recov=0 (cycles reset)
4.01s after aclose(): state=disconnected, runner done, new sessions after close = 0, unhandled loop exceptions = 0
```
(The websockets traceback in the raw output is the demo server's own handler at its shutdown, not the client.)

## 3. Database health-ping logging — COMPLETE
**Reproduced:** live run in 27A showed `Database health ping failed (OperationalError)` every ~6 s during an outage (`DatabaseManager.ping()`/`connect()` logged unconditionally; the watchdog probes every few seconds).
**Fix:** `DatabaseManager` now uses a thread-safe `LogThrottle` (60 s per kind): first failure logs immediately, repeats are counted and reported in the next emitted line (`…; 12 repeats suppressed`), and the first success after an outage logs `Database connectivity recovered` once and resets the throttle so a new outage logs immediately. Connectivity *state* tracking is unchanged — only logging is throttled. **Files:** `app/database/session.py`, `app/core/log_throttle.py` (added a lock). **Tests (4 new, `test_db_ping_logging_27ac.py`):** 100 failures → 1 log line; resumes after interval with suppressed count; recovery logged once and a new outage logs again; silent when healthy.
**Runtime:** ~100 s boot with no PostgreSQL: 2 failure lines total (09:09:19 `0 repeats suppressed`, 09:10:19 `12 repeats suppressed`) vs ~1 per 6 s before; `order_flow ok`; SIGINT → "Application shutdown complete", 0 tracebacks.

## 4. Four-hour order-flow history — DESIGN, awaiting decision (no code changed)
**Investigation (read-only):**
- `DeltaRestClient` has no trade-history method. The public endpoint `GET /v2/trades/{symbol}` exists and returns the same schema as the feed (price/size/timestamp/aggressor roles) but **only the latest 50 prints (~10–15 s of tape)**; `limit`, `page_size`, `start_time`, `end_time` were all ignored (still 50). A REST backfill of 4 h is therefore **not possible** with existing/public data.
- The WS `all_trades_snapshot` burst on subscribe is similarly small. Candle data exists but order flow must never be inferred from OHLCV (module rule, preserved).

**Options**
| | Option | Pros | Risks |
|---|---|---|---|
| A (current) | Explicit warm-up: 5m/15m/1h/4h report `insufficient_history` until their window is covered | Honest, zero new state | 4h blind for 4 h after each restart; fusion simply has no 4h order-flow evidence |
| B | Persist per-minute buy/sell/delta aggregates (and last book) to disk/Postgres every minute; on restart reload and mark the offline interval as a gap | 4h/1h usable within minutes after a restart *if the process was down briefly*; no fabrication | New persistence + schema/migration (needs approval); gap handling must stay correct (downtime inside a window must still be reported insufficient or explicitly partial); aggregates cannot feed absorption detection |
| C | REST backfill | — | Not feasible (see above) |
**Recommendation:** keep A for now (already surfaced in `/health`-adjacent notes and per-TF `insufficient_history`); consider B in a dedicated approved task, with unit tests that downtime gaps are never bridged. Never substitute another timeframe's window.

## 5. Intelligence integration boundary — DOCUMENTED (no implementation)
**Producer contract** `GET /intelligence/report` (read-only; goes through the app security middleware: token/rate-limit/host rules):
- Query: `symbol` (required, 1–64 chars), `primary_timeframe` ∈ {`5m`,`15m`,`1h`,`4h`} (default `15m`).
- 200 → `IntelligenceReport`: required `instrument, primary_timeframe, generated_at, regime, directional_bias, data_quality_ok, scores`; optional maps keyed by timeframe `structure, smc, volume, order_flow` (each `OrderFlowReport`: `availability.{trade_prints,book_l2_snapshot}`, `buy_volume, sell_volume, delta, cvd, book_imbalance, aggressive_pressure, notes[]` incl. `window_seconds=…` / `insufficient_history[tf]:…`); `bullish_evidence/bearish_evidence/conflicting_evidence[]`, `per_timeframe_freshness_seconds`, `data_quality_issues[]`, `setup_candidates[]` (non-executable), `invalidation_conditions[]`, `no_trade_reasons[]`.
- `scores` are explicitly *not* calibrated probabilities.
- Errors actually returned: 400 (`primary_timeframe`/`symbol_required`), 422, 502 (`candle_fetch_failed:<tf>`), 503 (`market_data_service_unavailable`, `market_data_stream_manager_unavailable`). **OpenAPI documents only 200/422** — a contract gap to fix.
**Missing consumers / dependencies:**
- Dashboard: no type in `frontend/src/api/types.ts`, no call in `client.ts`, no page/panel. Needed: TS types mirroring the schema (generate from OpenAPI), a typed client call, and a UI that renders `data_quality_ok`, `no_trade_reasons`, per-TF `insufficient_history` and evidence lists. Display-only.
- Strategy engine: `app/strategy`, `app/services/strategy_monitor` import nothing from `app.intelligence`; two parallel analytical stacks. Needed (if ever): a read-only adapter that attaches an `IntelligenceReport` summary to a `TradeSetup` as annotation, behind a feature flag, with no effect on acceptance/execution until validated out-of-sample. Not to be wired to execution.
- Operational: health of the underlying feeds is now visible via `/health` (`order_flow`); consumers should treat `data_quality_ok=false` or `insufficient_history` as "no evidence", never as neutral/positive.
**Decision needed:** approve (a) read-only dashboard panel, (b) annotation-only strategy adapter, (c) OpenAPI error documentation.

## 6. Tests
| Run | Result |
|---|---|
| Full backend (`pytest -q`) | **740 passed, 7 skipped, 0 failed** (baseline of this task 731; +9 new) |
| New this task | 4 (`test_db_ping_logging_27ac.py`) + 5 (lifecycle recovery) — all passed |
| Order-flow lifecycle + feed + health files | 47 passed, 1 skipped (live-feed smoke, opt-in) |
| With PostgreSQL (`TEST_DATABASE_URL`) | **744 passed, 3 skipped, 0 failed**; 4 PG integration tests passed |
| **BLOCKED** | 2 backup tests (need host `pg_dump` tools / `BACKUP_TEST_DATABASE_URL`); 1 opt-in live-feed smoke not run |
| Frontend | Not re-run (no frontend files changed; previous tsc/eslint/vitest 19/19 stand) |

## 7. Files changed this task
`app/exchange/delta_market_feed.py`, `app/database/session.py`, `app/core/log_throttle.py`, `tests/test_order_flow_lifecycle_27a.py`, `tests/test_db_ping_logging_27ac.py` (new), this report. No `.env`, credentials, datasets, dependencies or git state touched.

## 8. Remaining architectural decisions
1. ~~PostgreSQL verification~~ done (§1); backup-tool tests still need `pg_dump` (approval to install/use a container-based client).
2. 4h history: stay with explicit warm-up (A) or fund persisted aggregates (B).
3. Intelligence integration scope (§5).
4. Default recovery tuning (5 cycles, 60 s → 900 s) is a judgement call; adjustable via constructor/`Settings` later.
5. Whether order-flow should become an *essential* readiness dependency (currently non-essential: degrades, never 503).

## 9. Final Git status
Branch `feature/delta-auth-ml-intelligence` @ `950f476`. Modified (12): `.env.example`, `app/config.py`, `app/core/health.py`, `app/core/watchdog.py`, `app/database/session.py`, `app/exchange/delta_market_feed.py`, `app/intelligence/fusion.py`, `app/intelligence/live_order_flow.py`, `app/main.py`, `app/services/market_data_service.py`, `app/services/strategy_monitor.py`, `tests/test_app_live_order_flow_wiring.py`. New untracked: `app/core/log_throttle.py`, 6 `tests/*_27a*.py|*_27ac.py`, plus pre-existing untracked `data/`, `docs/audit/`. Staged: none. **No commits, no pushes.**

## Acceptance
Feed auto-recovery bounded and tested ✔ · health-ping logging throttled/recovery-logged ✔ · 4h design presented ✔ (decision pending) · integration contract documented ✔ (implementation pending approval) · PostgreSQL verification ✔ (4 integration tests + real outage drill). **Overall: PARTIAL** — only the 4h-history decision, integration implementation approval, 2 backup tests and a DB-backed soak remain.
