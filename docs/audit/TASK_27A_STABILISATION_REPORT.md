# TASK-27A — Runtime & Intelligence Stabilisation Report

**Date:** 2026-12-20 · **Branch:** `feature/delta-auth-ml-intelligence` @ `950f476` · **Reference:** MASTER-AUDIT-001 (58/100)
**Overall status: PARTIAL** — all code-level acceptance criteria are met and verified; real-PostgreSQL behaviour and the Fix-8 integration work remain open (see §10–11). Nothing was committed or pushed.

## 1. Executive summary
Seven defects were fixed with regression tests; Fix 8 was inspection-only, as scoped. Backend suite: **683 → 731 passed** (+48 new tests), 7 skipped (unchanged, need PostgreSQL), 0 failed. A live run against the public Delta feeds confirmed the new behaviour: `order_flow` appears in `/health`; per-timeframe windows are independent and honestly reported as *insufficient history* until they fill; DB-outage logging dropped from ~1 line/2 s to ~1/min; shutdown is clean with no task exceptions.

## 2. Pre-development Git state
Branch `feature/delta-auth-ml-intelligence` @ `950f476`, in sync with origin. Staged: none. Unstaged: none. Untracked: `data/`, `docs/audit/` (unchanged by this task). Stashes: none. **No drift from the audit** — RT-C1…C5 reproduced from code reading (line numbers moved slightly; root causes identical). Baseline: 683 passed / 7 skipped, matching the audit.

## 3. Original audit findings addressed
RT-C1 (reconnect budget), RT-C4 (health), RT-C2 (identical TF windows + ×4 evidence), RT-C5 (DB outage/log flood), vacuous assertion (`or True`), RT-C3 (env config), RT-C6/C7 (integration inspection).

## 4. Root causes
| ID | Root cause |
|---|---|
| RT-C1 | `attempt` reset only in the `try … else:` branch, reached only on clean shutdown; every drop of a healthy session consumed lifetime budget. |
| RT-C4 | No order-flow check in `evaluate_readiness`/watchdog; feed + consumer tasks unobserved. |
| RT-C2 | `LiveOrderFlowService.report()` used one `default_lookback` (5 m) for every timeframe; the trade deque (5000 prints) could not even hold 4 h. |
| Fusion ×4 | `fusion._collect_evidence` keyed order-flow evidence `of:{tf}`, so identical measurements counted once per timeframe. |
| RT-C5 | With DB down the monitor still ran a full evaluate → "halt" path every poll for every stream, logging each time, and re-counting rejected evaluations. |
| Assertion | `assert of or True`: the test fed *empty* candles, so `order_flow` was `{}` and the assertion was made vacuous to pass. |
| RT-C3 | `TRADOSPHERE_LIVE_*` read via `os.environ`; pydantic-settings loads `.env` into `Settings` only, never into `os.environ`. |

## 5. Source files changed
`app/exchange/delta_market_feed.py`, `app/intelligence/live_order_flow.py`, `app/intelligence/fusion.py`, `app/core/health.py`, `app/core/watchdog.py`, `app/core/log_throttle.py` (new), `app/services/strategy_monitor.py`, `app/services/market_data_service.py`, `app/config.py`, `app/main.py`, `.env.example` (commented example only). Tests: `tests/test_app_live_order_flow_wiring.py` (modified) + 5 new `*_27a.py` files. **Not touched:** `.env`, `data/`, CSV/Parquet datasets, model artifacts, dependencies, git state.

## 6. Fixes explained
**Fix 1 – reconnect.** Budget counts *consecutive* failures. A session is a *recovered session* once it delivered ≥1 data frame (acks don't count) **and** stayed up `stable_session_seconds` (default 5 s); the budget is refunded as soon as that is true, mid-session. A flapping feed (frame then drop) never refunds, so loops stay bounded and end in `failed`. Exponential backoff/jitter unchanged. `CancelledError` always re-raised; `aclose()` sets stopping before closing so no reconnect follows; unexpected exceptions are counted (type name only), never kill the task. `start()` after `failed` resets state. Retry budget was **not** increased.
**Fix 2 – health.** `DeltaMarketFeedClient.state` ∈ `connecting | healthy | reconnecting | degraded (no frame for 60 s) | disconnected | failed`; `status_snapshot()` (in-memory, non-blocking, no secrets) feeds `LiveOrderFlowService.health_snapshot()` (also detects a dead consumer task). `/health` gains a non-essential `order_flow` check (ok / warn / fail ⇒ overall `degraded`, never `healthy` while the feed is dead; `/health/ready` is not flipped to 503 because order flow only affects intelligence). The watchdog raises one WARNING alert after N consecutive failed checks and resolves on recovery.
**Fix 3 – timeframes.** Windows `5m=5 min, 15m=15 min, 1h=60 min, 4h=240 min`, trailing `[now−W, now]`, start- and end-inclusive, future prints excluded. Retention is time-based (4 h + 1 min), capacity raised 5 000 → 200 000. Coverage tracking (armed by `start()`): if observation began / a feed gap ended / capacity evicted data inside the window, trade prints are reported **unavailable** with `insufficient_history[tf]:have=…:need=…` — never another window's numbers. Book imbalance (point-in-time) is still returned. Output schema unchanged (new info only in `notes`). *Consequence:* after every restart the 4 h window needs 4 h to become available.
**Fix 4 – fusion.** Order-flow evidence is grouped by measurement fingerprint (pressure, buy, sell, delta, cvd, book imbalance). Identical fingerprints = one observation, tagged with all timeframes (`of_pressure[5m+15m+1h+4h]=buy`); distinct measurements remain separate confirmations, so genuine multi-horizon agreement is kept. Unavailable/partial/balanced reports contribute nothing. **Assumption (documented):** 5m ⊂ 15m ⊂ 1h ⊂ 4h are nested, hence correlated even when numerically different; they are still counted separately because they measure different horizons — a conservative alternative (one vote per tape) would be a policy decision for a later task.
**Fix 5 – DB.** DB is a hard requirement for evaluation persistence, signal alerts, paper bars and paper execution; candles/intelligence do not need it. When the DB is down the monitor now *defers* (before evaluating): nothing is persisted/executed, the eval key is not marked seen, each deferred evaluation counted once, so the latest bar is evaluated exactly once on recovery. Status exposes `db_degraded`, `db_outage_since`, `db_deferred_evaluations_total`, `degraded_mode_note` (states the limitation, incl. that bars superseded during an outage are not evaluated retroactively). Logging is throttled (1 per 60 s with suppressed counts) via `LogThrottle`; recovery logged once. `force=True` path unchanged. No new persistence mechanism, no new tasks.
**Fix 6 – assertion.** Replaced with strict checks (4 timeframes present, trade prints + book available, correct volumes, per-TF `window_seconds`), using synthetic candles; plus a negative-control test proving the same expectations fail when the integration is removed.
**Fix 7 – config.** `live_order_flow_enabled` / `live_order_flow_symbols` added to `Settings` (`LIVE_ORDER_FLOW_ENABLED`, `LIVE_ORDER_FLOW_SYMBOLS`; legacy `TRADOSPHERE_LIVE_*` still accepted), so `.env` is honoured at Settings construction (lifespan start). Defaults unchanged (`true`, `BTCUSD,ETHUSD`). `.env` itself untouched.

## 7. New regression tests (48)
`test_order_flow_lifecycle_27a.py` (11): initial success/failure, disconnect+recovery, 12 lifetime drops, flapping bounded, exhaustion reported, stale→degraded, connecting, cancellation/no reconnect/no loop exceptions, unexpected-exception handling, restart after failure. `test_order_flow_timeframes_27a.py` (9): per-TF windows, boundaries, insufficient history, gap, eviction, identical inputs, unknown TF, retention. `test_fusion_order_flow_evidence_27a.py` (6): duplicate / independent / conflicting / missing. `test_order_flow_health_27a.py` (13): all 6 states, dead consumer, disabled, no secrets, watchdog alert/resolve, settings defaults/env/legacy/`.env` file. `test_db_outage_handling_27a.py` (8): available, down at startup, mid-run outage + recovery, 100 repeated failures, no extra tasks, forced path, persistence-worker throttling, throttle unit. Wiring file: 4 tests (1 new).

## 8. Before / after
| | Before | After |
|---|---|---|
| Backend pytest | 683 passed, 7 skipped, 0 failed | **731 passed, 7 skipped, 0 failed** (102.8 s) |
| `tsc -b` / `eslint .` | pass / pass | pass / pass (no frontend files changed) |
| Frontend vitest | "blocked (hang)" | **7 files, 19/19 passed** (see §10) |
Existing sets re-run individually after each change (feed, intelligence, monitor, paper, p0/p1) all green.

## 9. Runtime verification (uvicorn on :8766, real public Delta feeds, scratch log dir, read-only, no orders)
- Startup/services OK; `/health` → `order_flow ok state=healthy last_message_age_s=0.4 consecutive_failures=0/10 consumer_alive=True`.
- t=43 s: all four TF order-flow reports `insufficient_history` (honest); t=338 s: **5m available** (buy 12743 / sell 15729), 15m/1h/4h still insufficient; fusion emitted a single `of_pressure[5m]=sell`.
- DB (no PostgreSQL on this host = real outage): `/health` database `fail`, overall `unhealthy` (essential, as before); `/monitoring/status` → `db_degraded=true`, 12 deferred evaluations, degraded note; ~1 outage log line/min (6 in ~6 min) vs. ~1/2 s in audit.
- Shutdown via SIGINT: "MarketDataService stopped cleanly → Application shutdown complete", process exited, 0 tracebacks/task exceptions.
- Fault injection (reconnect/recovery/state transitions) performed through the deterministic fake-socket tests, not by cutting the live network.

## 10. Test status by category
- **Failed:** none. **Skipped:** the same 7 PostgreSQL-dependent tests as the baseline.
- **BLOCKED (not claimed as passed):** real PostgreSQL outage/recovery with psycopg; DB-backed paper trading; live forced-disconnect of the real exchange socket; 4 h-window availability in a live run (needs ≥4 h uptime).
- **Vitest:** earlier "hang" *not reproducible as a defect*: a trivial test, jsdom, Testing-Library, router and react-query imports all run; `Charts` and `Task18CWiring` pass; a single `App.test.tsx` run once exceeded 100 s with no output, but the full suite then passed 19/19 in one run (cold start/collect time is the most likely cause; unproven). Observations: `node_modules/.bin/*` still lacks execute bits and win32 optional binaries sit beside darwin ones; run via `node node_modules/vitest/vitest.mjs run`. No reinstall performed.

## 11. Remaining limitations / outstanding integration issues
- **Fix 8 (inspection only, nothing implemented):** `GET /intelligence/report` (response model `IntelligenceReport`; params `symbol`, `primary_timeframe`) has **no frontend consumer** (`frontend/src/api/client.ts`/`types.ts` have no matching type or call; "intelligence" hits are the unrelated AI page) and **no strategy dependency** (`app/strategy`/`services` import nothing from `app.intelligence`; only `app/ml` and `app/api/intelligence.py` do). The disconnection appears unintentional rather than designed; intelligence output is deliberately not connected to execution. Smallest safe next steps (separate task): add `IntelligenceReport` types + a read-only client call + one dashboard panel; keep any strategy use advisory-only (annotate evaluations) until validated.
- A failed feed is *reported* but not auto-restarted by a supervisor (restart requires `start()`); a supervised restart is a recommended follow-up.
- `DatabaseManager` still logs `Database health ping failed` every ~6 s during an outage (one line, not throttled; outside the touched paths).
- RT-S1 (queue overflow counted as malformed), RT-C7 (short candle buffers), RT-C3 XRPUSD coverage (now configurable via `.env`, default unchanged), SEC items: untouched.
- Multi-timeframe order-flow windows are nested/correlated (see Fix 4).
- 4 h order-flow history is empty for 4 h after each restart (by design, disclosed).

## 12. Post-fix risk assessment
Order-flow silent-failure risk: **High → Low-Medium** (visible + alert; no auto-restart). Duplicate-evidence inflation: **High → Low**. Timeframe mislabelling: **High → Low**. DB-outage observability/log flood: **Medium → Low**; behaviour with a real PostgreSQL unverified (**Medium**). Config surprise: **Medium → Low**. Capacity raise (200 k prints/symbol max) bounded memory worst case ≈ tens of MB per symbol; not measured under live load.

## 13. Git commit status
**Nothing committed or pushed.** Working tree: 11 modified files, 6 new files (`app/core/log_throttle.py` + 5 tests), plus pre-existing untracked `data/`, `docs/audit/`.

## 14. Recommended next task
(1) Review/commit TASK-27A as one change; (2) PostgreSQL-backed paper soak (multi-day) to close the BLOCKED items and the audit's outstanding P1; (3) small *TASK-27B-style* integration step: read-only intelligence panel + feed supervisor restart — only after approval. Task 27B/28 and ML training were not started.

## Acceptance checklist
Order-flow reconnect reliable ✔ · health real ✔ · TF windows ✔ · fusion dedupe ✔ · DB failure controlled/observable ✔ (SQLite stand-in; PostgreSQL BLOCKED) · DB recovery safe ✔ (same caveat) · invalid assertion repaired ✔ · config verified ✔ · boundaries documented ✔ (no integration built) · regression passes ✔ · runtime documented ✔ · no unrelated data/config changed ✔. **Verdict: PARTIAL** (PostgreSQL-dependent verification and the integration work are outstanding).
