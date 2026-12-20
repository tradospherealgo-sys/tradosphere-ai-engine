# Test Coverage and Quality Audit — MASTER-AUDIT-001

## 1. Execution results (actually run in this audit)

| Suite | Command (read-only; isolated from `.env`) | Result | Class |
|---|---|---|---|
| Backend pytest | `.venv-mac/bin/python -m pytest -q -p no:cacheprovider` (Python 3.12.13) | **683 passed, 7 skipped, 0 failed, 0 errors**, 75.66 s, 1 deprecation warning (starlette TestClient+httpx) | **Passed** |
| – skipped (7) | `-rs` | 1 live Delta feed smoke (`DELTA_LIVE_TEST`), 4 PostgreSQL integration (`TEST_DATABASE_URL`), 2 backup/restore (`BACKUP_TEST_DATABASE_URL` + PG client tools) | **Blocked** (no PostgreSQL on this host) |
| TypeScript | `node node_modules/typescript/bin/tsc -p tsconfig.app.json --noEmit` | exit 0, no diagnostics | **Passed** |
| ESLint | `node node_modules/eslint/bin/eslint.js .` | exit 0, no output | **Passed** |
| Frontend vitest | `node node_modules/vitest/vitest.mjs run` (+ single-file, `--pool=forks`) | Starts `RUN v3.2.7`, **hangs without producing a result**; killed. 7 test files, ~19 `it/test` blocks by static count | **Blocked** (cause undetermined; `node_modules` is a Windows-installed tree with non-executable `.bin` shims) |
| Vite production build | not run (writes `frontend/dist`) | – | **Not executed** |
| Coverage % | `pytest-cov` not installed | – | **Not measured** |
| Live exchange smoke | skipped by design | – | **Not executed** |

Test inventory: 47 files in `tests/`, 383 `def test_` functions expanding to 690 collected cases, ≈17,000 lines of tests vs ≈30,800 lines of `app/`. Earlier reports quoted 655 and 211 passing; the suite has grown.

Total counted: 690 collected = 683 passed + 7 skipped. Failed 0. Frontend: no count obtainable.

## 2. Isolation quality (strength)
`tests/conftest.py` clears every `Settings`-mapped env var, disables `.env`, redirects `LOG_DIR` to a temp dir and disables token auto-provisioning; CI step asserts `logs/tradosphere.log` is untouched. Running the suite did not alter the repository (`git status` unchanged; `logs/tradosphere.log` mtime unchanged).

## 3. Quality strengths
- Oracle/differential tests for features and labels (`test_ml_features_audit.py`, `test_ml_labeling.py`, `test_ml_structural_audit.py`); causality tests (`test_liquidity_sweep_causality.py`, `test_ml_structural.py`).
- Reliability tests: supervisor, endurance, e2e reliability, remediation suites (`test_p0_remediation.py`, `test_p1_endurance.py`, `test_pre_soak_remediation.py`), security (`test_task22_security.py`), paper-trading parity and Decimal accounting.
- Exchange clients tested with injected sockets/HTTP, including malformed frames and reconnect.

## 4. Tests that pass without validating the behaviour that matters
| Evidence | Why it is weak |
|---|---|
| `tests/test_app_live_order_flow_wiring.py:117` — `assert of or True  # soft` | Always true. The test passed while all four timeframes return the identical 5-min order-flow report (RT-C2). Its only strict check is that one "unavailable" note is absent. |
| `test_delta_market_feed.py` reconnect tests (`max_reconnect_attempts=0/3`, `test_reconnect_and_resubscribe`) | Verify a reconnect *happens*, not that the budget **resets after a healthy session**; RT-C1 was reproduced in ≈20 lines against a green suite. |
| Postgres integration tests are opt-in and skipped by default | The persistence/recovery contract (the product's single hard dependency) is **unverified in the default run**; relies on CI's Postgres service, whose status was not inspected. |
| Frontend tests mock the API layer | Pass/fail says nothing about live contract drift; I verified the contract separately via OpenAPI (45 backend paths, only `/intelligence/report` and health/ops routes un-consumed, no frontend path missing in backend). |

## 5. Untested or thinly tested critical paths
1. Order-flow feed lifetime (reset of attempt counter, restart of consumer after termination, readiness exposure).
2. Per-timeframe semantics of order-flow and evidence double-counting in `fusion.py`.
3. `/intelligence/report` under concurrency and with deep buffers (performance).
4. Live-vs-offline feature parity (no test compares `app.intelligence` live buffers to `app.ml` offline features).
5. PostgreSQL outage → recovery → backlog reconciliation under the real driver (only simulated).
6. Authenticated Delta calls against the real API (never run); whitelist/IPv4 behaviour.
7. Frontend rendering against a real backend (no e2e/Playwright); error boundaries and loading states only unit-tested.
8. Long-duration soak / memory growth (tooling exists: `scripts/soak_monitor.py`; no result seen in repo).
9. Windows-specific operational scripts (PowerShell autostart/backup) — untestable here.

## 6. Verdict
Backend test health is **good** (large, isolated, deterministic, green). Confidence is lower for the integration seams (feed lifecycle, DB-backed paths, frontend runtime) which is exactly where the confirmed defects sit. Frontend test status is **unknown** in this audit, not "failed".
