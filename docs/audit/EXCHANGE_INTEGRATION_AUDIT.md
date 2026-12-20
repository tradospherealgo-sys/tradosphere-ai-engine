# Exchange Integration Audit (Delta Exchange India) — MASTER-AUDIT-001

No authenticated request, no order request and no wallet request was made during this audit. Public REST and public WebSocket were used by the locally started app only.

| Area | Status | Evidence |
|---|---|---|
| Public REST (`delta_rest.py`, 642 L) | **VERIFIED** (live) | Product discovery: 250 products discovered / 3 eligible perpetuals; `GET /v2/tickers/{BTC,ETH,XRP}USD` → 200; historical backfill `last_backfill_ok: true`; backoff, `Retry-After` parsing, cached product pages, rate-limit quota endpoint (`/market-data/rate-limit-quota`). Tests pass. |
| Pagination | **VERIFIED** (data + tests) | Task 26B-HF repaired cursor logic (inclusive `[start,end]`, descending response, `got_max + step` advance, progress guards). Resulting Parquet: 0 gaps/dups on 2 files re-read; coverage report 0 missing. |
| Candle WebSocket (`delta_ws.py`, 826 L) | **VERIFIED** (live) | `wss://public-socket.india.delta.exchange`; subscriptions acked for 5m/15m/1h/4h × 3 symbols; `reconnect_count 0`; reconnect counter resets on health; stale/quiet-feed escalation tested. `last_pong_at_monotonic` null (RT-S5). |
| Trade/L2 WebSocket (`delta_market_feed.py`) | **PARTIAL** | Different host (`wss://socket.india.delta.exchange`) and different client from candles. Live frames parsed (buy/sell/delta/book imbalance populated). Defects: reconnect budget never resets (RT-C1, reproduced), no health exposure (RT-C4), symbol list env-only (RT-C3). L2 is treated as snapshot-per-frame; crossed books rejected. |
| Data freshness | VERIFIED | `signal_freshness_seconds` ≈ 271 s on a 15m-primary report; `market_data_freshness` check OK; per-feed `is_stale` flags in `/health/market-data`. Daily refresh worker present. |
| Cache / DB handling | PARTIAL | Candle buffers + optional PostgreSQL persistence. DB unavailable here → persistence failure path exercised (logged every 2 s, no crash); DB-backed hydration/recovery **NOT TESTED** (7 Postgres/backup tests skipped). |
| Authentication & signing (`delta_auth.py`) | **IMPLEMENTED** (unit-tested, not live) | HMAC-SHA256 over `METHOD+timestamp+path+query+body`, fresh timestamp per request, no retry with old signature, `SecretStr` credentials, errors never contain secrets/signatures. `tests/test_delta_auth.py` passes. No live call made → real acceptance by Delta **NOT TESTED**. |
| API permission boundary | **VERIFIED** (code) | `delta_auth` exposes **GET only**; grep of `app/exchange`, `app/execution`, `app/paper_trading`, `app/services` for `/v2/orders`, `place_order`, `create_order`, POST/DELETE to the exchange: **no matches**. `paper_trading/service.py` declares the invariant "NEVER connects to authenticated exchange order endpoints". |
| IP whitelist / IPv4 vs IPv6 | IMPLEMENTED | `force_ipv4=True` binds `local_address="0.0.0.0"` so a per-IP whitelisted key is not presented from a rotating IPv6 address. Rejection (401/403) is mapped to `DeltaAuthRejectedError`. Not exercised live; behaviour behind CGNAT/changing public IPv4 undocumented. |
| Read-only wallet access | IMPLEMENTED, **unused** | `verify_connection()` uses `/v2/wallet/balances` and reports only the row count. `DeltaAuthClient` is imported by **no runtime module** (scripts `verify_delta_auth.py`, `set_delta_credentials.py` only). The UI/API cannot show real balances or positions. |
| Order integration readiness | **MISSING** (by design) | No order placement, amend, cancel, leverage or position-sync code; no exchange-side reconciliation, no idempotency/client-order-id handling, no WS private channels (orders/positions/fills), no clock-skew handling beyond the 5 s signature window. README: "Manual trade ideas only." |
| Error handling / rate limiting | VERIFIED (tests + live) | Outbound: retry/backoff/quota tracking; inbound: `BoundedRateLimiter` on AI/backtest/options/mutation routes. Intelligence and read routes are not rate-limited. |
| Credentials at rest | See security report | `.env` mode 600, untracked, never in git history. |

## Gaps before any live-order work
1. Live, read-only verification of `delta_auth` from the deployment host (whitelist, clock skew, permission scopes).
2. Private WebSocket (orders/positions) and reconciliation design.
3. Fix RT-C1 so the market feed self-heals; add feed health to readiness.
4. Decide on key scope (read-only vs trade) policy and keep separate keys per permission.
5. Exchange-side kill switch / reduce-only fallback design.
