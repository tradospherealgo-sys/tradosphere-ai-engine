# TASK-27A-FINAL — Complete Stabilisation Closure Report

**Date:** 2026-12-20 · **Branch:** `feature/delta-auth-ml-intelligence` @ `950f476` · **Nothing committed or pushed.**
**Verdict: COMPLETE, with the accepted limitations in §10.** No critical or high-priority stabilisation blocker remains. Every acceptance criterion is evidenced below; where evidence has limits (soak length, signals not organically produced) they are stated, not hidden.

## 1. Runtime defects (all fixed, tested)
| Defect | Root cause | Fix | Evidence |
|---|---|---|---|
| Feed died permanently after N lifetime drops (RT-C1) | retry counter reset only on clean shutdown | budget counts *consecutive* failures, refunded by a stable data-bearing session (`stable_session_seconds`) | 11 lifecycle tests; 12-drop test |
| Failed feed never restarted | `failed` was terminal | **Bounded auto-recovery**: cool-down 60 s doubling (cap 900 s), ≤5 cycles, stable session resets; then terminal until `start()`. Cancellable; shutdown never reconnects | 5 tests; real-socket drill (§7) |
| Feed invisible to health | no check | `order_flow` readiness check, state machine, watchdog alert, warm-up detail | 13 health tests; live `/health` |
| Identical per-TF windows / ×4 evidence | single 5-min window; `of:{tf}` evidence key | per-TF windows + coverage/`insufficient_history`; fingerprint-deduped fusion | 9 + 6 tests |
| DB outage log flood / repeated processing | unconditional logging; evaluate→halt every poll | deferral + `LogThrottle`; DB health-ping/connect logs throttled with recovery log | 8 + 4 tests; live logs |
| **NEW real-PostgreSQL finding** | After a real connection loss `DatabaseManager` kept a stale cached "connected" flag, so the first poll skipped the deferral path, ran the old "halting accepted signal" branch and counted it as a paper rejection | on first detection (persistence failed **and** manager now disconnected) the monitor treats it as an outage: defers, counts once, leaves the bar unmarked | `test_signal_first_seen_during_real_outage…` (failed before fix, passes after). The SQLite stand-in could not reveal this. |
| `or True` assertion, env config | see 27A report | fixed earlier | wiring tests |

## 2. PostgreSQL reliability — verified against real PostgreSQL 16
Setup (temporary, approved): disposable `postgres:16-alpine` container on `127.0.0.1:55432`, test-only credentials; removed afterwards, Docker Desktop quit. `pg_dump`/`pg_restore`/`psql` were provided to the backup tests by **temporary shell shims that `docker exec` the container's own tools** (no host install, no dependency change; shims lived in the session scratchpad).
- `test_postgres_integration.py`: 4 passed.
- `test_task22_backup.py`: **2 passed** (backup → verify → restore drill → corruption detection; drill refuses source DB). The two previously skipped backup tests are therefore *executed*.
- **New `test_postgres_outage_workflows_27a.py` (6 passed)** — the outage is a *real* connection loss: the app talks to PostgreSQL through a local TCP proxy whose listener and live sockets are destroyed and later restored; verification queries bypass the proxy:
  1. healthy path → exactly 1 evaluation, 1 order, 1 position;
  2. signal first seen during outage → 5 polls, nothing recorded/counted/executed, status discloses `db_degraded`; after recovery exactly 1 evaluation/order/position, re-poll does nothing;
  3. outage after execution, new bar after recovery → no duplicate order (same sweep), exactly 1 new evaluation, 1 duplicate-signal suppression;
  4. monitor restart after recovery (in-memory dedupe lost) → DB eval-key makes it idempotent (`duplicate_evals_skipped=1`, no new rows);
  5. paper execution during outage is refused (not silently accepted), nothing persisted; after recovery the same idempotency key creates exactly 1 order and a replay is recognised;
  6. 3 outage/recovery flaps → no extra asyncio tasks, still exactly one record of each kind.
- Earlier drill (27A-C): write refused during `docker stop`, 1 failure log line for 30 pings, reconnect in ~1 s, 1 recovery log line.

## 3. 4h order-flow history — decision made and implemented
Facts: the public REST `/v2/trades/{symbol}` returns only the last 50 prints and ignores `limit/page_size/start_time/end_time`; there is no trade tape history; OHLCV must never be used to infer order flow. **Reliable, causally valid backfill is therefore impossible.** Persisting our own per-minute aggregates would add a schema/migration, gap-bridging risk and a restart-window correctness burden for modest benefit on a single-operator tool.
**Decision: documented warm-up policy** (the correct, honest engineering choice at this scope): after every start/gap each window must be observed live; unfilled windows report `insufficient_history` (never another window's numbers); `LiveOrderFlowService.warmup_status()` publishes per-timeframe `ready / coverage_seconds / eta_seconds`, surfaced in `/health` (`warmup=5m:ready,15m:ready,1h:eta1211s,4h:eta12011s` seen live) and in the dashboard panel ("warming up"). Tests: 2 new (progress, readiness, gap restart, health exposure). Persisted aggregates remain a possible future enhancement (no longer a blocker).

## 4. Intelligence integration — implemented and tested
- **API contract** (`GET /intelligence/report`, read-only): query `symbol` (required), `primary_timeframe`∈{5m,15m,1h,4h}; 200 `IntelligenceReport` (required: `instrument, primary_timeframe, generated_at, regime, directional_bias, data_quality_ok, scores`); **OpenAPI now documents 400/502/503/422** (previously only 200/422). Report assembly moved to `app/intelligence/service.py::build_report` (shared by API and adapter; no I/O beyond in-memory buffers).
- **Dashboard:** `IntelligencePanel` on the Overview page (types, `apiClient.getIntelligenceReport`, `useIntelligenceReportQuery`, 30 s refresh, GET only). Shows data-quality, bias/regime, evidence, no-trade reasons, per-TF order flow incl. "warming up", and a read-only disclosure. Tolerant to malformed payloads (an existing page test exposed a crash path; fixed). No unrelated components changed.
- **Read-only strategy annotation adapter** (`app/intelligence/annotation.py`): after each evaluation the monitor stores an `IntelligenceAnnotation` (alignment supports/conflicts/neutral/unavailable, bias, regime, data quality, evidence counts, `advisory_only=true`) exposed in `/monitoring/status.intelligence_annotations`. Setting `intelligence_annotation_enabled` (default true).
- **Safety proofs (tests):** identical accepted/rejected/execution/position outcomes with no annotator, a *conflicting* annotator and a *crashing* annotator (real paper trade path executed); a static guard test asserts only `__init__`, `_annotate_readonly` and `get_status` touch annotations and that `app/paper_trading` and `app/risk` never reference intelligence. Annotations cannot trigger trades or bypass risk controls.

## 5. Exact files changed
Modified: `.env.example`, `app/api/intelligence.py`, `app/config.py`, `app/core/health.py`, `app/core/watchdog.py`, `app/database/session.py`, `app/exchange/delta_market_feed.py`, `app/intelligence/fusion.py`, `app/intelligence/live_order_flow.py`, `app/main.py`, `app/services/market_data_service.py`, `app/services/strategy_monitor.py`, `frontend/src/api/{client,hooks,types}.ts`, `frontend/src/pages/OverviewPage.tsx`, `tests/test_app_live_order_flow_wiring.py`.
New: `app/core/log_throttle.py`, `app/intelligence/{annotation,service}.py`, `frontend/src/components/IntelligencePanel.tsx`, `frontend/src/test/IntelligencePanel.test.tsx`, tests `test_{order_flow_lifecycle,order_flow_timeframes,fusion_order_flow_evidence,order_flow_health,db_outage_handling}_27a.py`, `test_db_ping_logging_27ac.py`, `test_intelligence_integration_27a.py`, `test_postgres_outage_workflows_27a.py`; reports in `docs/audit/`. Untouched: `.env`, credentials, `data/`, datasets, dependencies, git history.

## 6. Test results
| Suite | Result |
|---|---|
| Backend baseline at start of 27A | 683 passed, 7 skipped |
| **Backend, all opt-ins (PostgreSQL integration, outage workflows, backup via container tools)** | **766 passed, 1 skipped, 0 failed** (85.5 s) |
| Remaining skip | `test_delta_market_feed.py` live smoke (opt-in). **Run separately** with `DELTA_LIVE_TEST=1` against the public read-only channels: passed (6 passed in the `-k live` selection). |
| Backend without DB env (default CI-less run) | previously 740 passed / 7 skipped; PG-opt-in tests skip as designed |
| Frontend `tsc -b`, `eslint` | 0 errors, 0 warnings |
| Frontend Vitest | **8 files, 21 tests passed** (was 7/19) |
New tests this phase: 8 (intelligence) + 6 (PG outage workflows) + 2 (warm-up) + 4 (frontend: 2) etc.; total backend tests added across 27A: ~83.

## 7. Runtime and shutdown evidence
- Real-socket recovery drill (local throwaway WS server): healthy → flapping → `failed` (cooldown) → auto-recovered → server OFF → `failed` (cycle 2) → server back → healthy; stable ⇒ cycles reset; `aclose()` ⇒ `disconnected`, 0 new sessions, 0 unhandled loop exceptions (run twice, identical).
- App boot/shutdown against live public feeds (27A and 27A-C): SIGINT → "Application shutdown complete", 0 tracebacks; 40-min soak below ended with `exit 0`.

## 8. PostgreSQL-backed paper-trading soak (40 min)
Real app (`uvicorn`, `APP_ENV=development`, `.env` not loaded) + PostgreSQL 16 database `tradosphere_soak` (fresh, Alembic head) + live public Delta candles/trades/book, `PAPER_TRADING_AUTO_EXECUTE=true`, sampled every 30 s (80 samples, 2394 s). A real outage was injected: `docker stop` at t=740 s, `docker start` at t=891 s (151 s).
- Health: 75 healthy, 5 unhealthy — exactly the outage window (t=771–891); `database` check `fail`→`ok` automatically; watchdog logged one `Service unhealthy: database` error; process alive in every sample; `order_flow` **ok in 80/80** samples (0 reconnects).
- DB result: 50 evaluations / **50 distinct evaluation keys** (no duplicates), 782 persisted candles, 0 duplicate order idempotency keys, 0 alerts; strategy: 48 evaluations in-process counter (+ startup), 0 accepted, 48 rejected (no setup in this market window), 0 paper orders.
- RSS: 104.8 MB at end vs 107.6 MB at start (max 107.7 MB) — no growth; readings dipped to ~49–52 MB during the outage window (cause not determined; not a leak).
- Logs: 0 tracebacks; 6 WARNING lines total (throttled DB messages), 1 ERROR (watchdog during the outage); shutdown clean.
- Warm-up evidence: `5m:ready,15m:ready,1h:eta1211s,4h:eta12011s` at the end.
**Limits (honest):** 40 minutes, not multi-day; **no organic trade signal fired**, so paper order/position behaviour during outage is evidenced by the deterministic real-PostgreSQL workflow tests (§2), not by the soak; no 5-minute bar closed during the 151 s outage, so the monitor's deferral path was exercised by §2 tests rather than the soak.

## 9. Git status
`feature/delta-auth-ml-intelligence` @ `950f476`; staged: none; modified 17 tracked files (730 insertions, 94 deletions); new untracked source/test files listed in §5 plus pre-existing untracked `data/` and `docs/audit/`. **No commits, no pushes, no destructive operations.** Side effect to know: launching Docker Desktop auto-restarted *your other* containers (twm-*, supabase, n8n, …) via their own restart policies; I did not manage them, and quitting Docker Desktop returned the host to its previous (all-stopped) state.

## 10. Outstanding risks / accepted limitations
1. Soak is 40 min; recommend a ≥24–72 h PostgreSQL-backed supervised soak as a gate before paper-trading reliance (not a stabilisation blocker).
2. Backup tests ran with the container's `pg_dump` via shims; native host client tools are still not installed (infrastructure requirement accepted as test-time only).
3. 4h order-flow evidence is absent for 4 h after each restart/gap (designed, visible).
4. Fusion counts nested windows with different measurements as separate confirmations (documented policy; conservative alternative = one vote per tape).
5. Annotation is advisory and unvalidated; it must not be promoted to a decision input without out-of-sample evaluation (separate task).
6. `RT-S1` (queue overflow counted as malformed), shallow candle buffers (RT-C7), shared-token auth, no kill switch: unchanged audit items outside 27A scope.
7. psycopg real-connection behaviour with PostgreSQL covered; behaviour with managed/pooled PostgreSQL (pgbouncer, failover) untested.

## 11. Recommended next task
Commit TASK-27A (as logically split commits, with your authorisation), run the multi-day supervised PostgreSQL paper soak, then proceed to the baseline-first ML evaluation harness (audit P0) — no model training before that.
