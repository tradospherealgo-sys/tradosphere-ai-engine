# Security and Trading-Risk Audit — MASTER-AUDIT-001

No secret values appear in this report. Secret *names* and lengths only were inspected.

## 1. Secrets management
| Check | Result |
|---|---|
| `.env` tracked in git / history | No (`git log --all -- .env` empty; `.env.*` ignored except `.env.example`) |
| `.env` file mode | `-rw-------` (owner only); `.runtime/local_api_token` also 600 |
| Secrets present in `.env` | `DELTA_API_KEY`, `DELTA_API_SECRET`, `GEMINI_API_KEY` set (lengths 30/60/53) — a live exchange key lives on this developer machine; its permission scope **could not be determined without an authenticated call** |
| Hard-coded secrets in tracked files | Pattern scan: only four obviously fake fixtures in tests (`AIzaSy…SecretTestKey`, `…NeverLeak999`) used to prove redaction |
| In-code handling | `SecretStr` throughout; redaction tests for AI providers and webhook URLs; `DeltaAuthError` messages never include signature/body |
| Leak via logs | Pattern scan of the 416-line run log and the JSON log (~115 s run) for `AIza`, `api_key`, `signature`, `secret`, `X-Tradosphere`: 0 matches; httpx INFO lines show URLs only |
| Windows `.venv` and `.venv-mac` | untracked, ignored |

## 2. Authentication / authorization
- Single shared static token (`X-Tradosphere-Token`/Bearer) required on **mutating** requests; on loopback binds, **reads are unauthenticated** (`security.py:123-142`); reads require the token only when `HOST` is non-loopback. Verified: POST without token → 401.
- There is **no user model, no roles, no per-endpoint scopes**; whoever has the token can reset the paper account, change risk config, upload RAG documents and run AI calls (cost). Acceptable for a single-user workstation; **unacceptable for any multi-user/hosted deployment**.
- Host-header allow-list (bad Host → 403 verified), Origin/Sec-Fetch-Site check on mutating methods (a GET with a hostile Origin is allowed by design — verified 200).
- `/internal/shutdown` needs per-run supervisor token + loopback; returns 404 otherwise.
- `/docs`, `/redoc`, `/openapi.json` exposed (fine locally).
- CORS: explicit origin list, `allow_credentials=False`.

## 3. Input validation
Pydantic everywhere; invalid timeframe → 422 (verified); `RequestValidationError` handler sanitises non-finite floats; `symbol` has length bounds only (no allow-list) but is used as a dictionary key, not in SQL/shell. AI base URLs guarded by `url_security.py` (SSRF tests present). File upload (RAG) has size/type tests (task22 suites).

## 4. Trading permission separation and risk
| Control | Status |
|---|---|
| Live-order capability | **None exists.** No order endpoints are called anywhere in `app/`; Delta auth client is GET-only and unused at runtime. This is the strongest safety property of the product. |
| Paper trading | `PAPER_TRADING_AUTO_EXECUTE=true` in `.env` → strategy signals auto-open **simulated** positions (no exchange contact). |
| Risk engine (`risk/engine.py`) | Decimal limits: daily loss 3 % (+abs option), max 3 open positions, total exposure 100 %, per-instrument 40 %, per-underlying 50 %, stop-distance bounds, options premium/spread/quote-age limits; every rejection returns reasons. Unit-tested. |
| Position sizing | Risk-based sizing in paper service; contract specs "fail closed if missing" (`service.py:188`). |
| Fail-safe | DB outage → paper execution **halted** to avoid split-brain (`service.py:890`) — verified in logs (processing paused). |
| Kill switch | No global manual kill switch/"disable auto-execute" endpoint seen; only config + max-daily-loss. Operator must edit `.env` and restart. |
| Exchange-side protections | N/A (no live orders). Would be required before live: reduce-only mode, max order size, price-band checks, duplicate-order guard, reconciliation. |
| Alerts | Webhook/Telegram with dedupe, resolved messages. Not verified delivering (no endpoints configured in `.env`). |

## 5. Findings
| ID | Sev | Finding |
|---|---|---|
| SEC-1 | P1 (for any hosted use) | No real authN/Z — one shared token, reads open on loopback; not suitable beyond a single-user workstation. |
| SEC-2 | P2 | Live Delta key stored in plaintext `.env` on the dev host; scope/whitelist unknown; recommend read-only key, secret manager, and rotation. |
| SEC-3 | P2 | No operator kill switch for auto paper-execution or future live mode. |
| SEC-4 | P2 | AI provider (Gemini) receives analysis content; budget cap exists (`AI_DAILY_TOKEN_BUDGET`) but `.env` value not audited; data-egress policy undocumented. |
| SEC-5 | P3 | Intelligence/read routes not rate-limited; `/docs` exposed; per-IP limiter keyed on loopback behind a proxy would collapse to one bucket. |
| SEC-6 | P3 | Untracked 190 MB data folders not git-ignored (accidental commit risk, not a secret risk). |
| SEC-7 | P3 | Dependencies pinned with hashes (`requirements.lock.txt`) — good; no vulnerability scan was run (no tool installed; installs prohibited). |

## 6. Not assessed
Penetration testing, dependency CVE audit, Windows ACLs on `.runtime`, backup encryption, alert-channel secrets, live key scope.
