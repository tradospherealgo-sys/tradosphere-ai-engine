# Delta Exchange India — Authenticated API Integration (read-only)

Status: backend implemented and tested with mocks. **Not yet verified against the real Delta API.** No trading functionality exists or is permitted.

## Scope
- Public market data (unchanged): `app/exchange/delta_rest.py`, `delta_ws.py`, `delta_market_feed.py`.
- Authenticated client (new): `app/exchange/delta_auth.py` — **GET only**. No order, position, leverage, transfer or withdrawal code exists.
- Only endpoint used: `GET /v2/wallet/balances`, solely to prove the signature is accepted. Only the *number* of wallet rows is reported; balances are not returned, logged or stored.
- `GET /v2/profile` is **not** used: Delta's changelog states it is rejected for API keys from 2026-08-19.

## Credential setup (local only)
Never paste keys into a chat, ticket, log or Git. In your own terminal:

```bash
cd ~/Desktop/Workspace/tradosphere-ai-engine
python3 scripts/set_delta_credentials.py
```

The script requires an interactive terminal, refuses if `.env` is not git-ignored, reads both values with hidden input, preserves all other `.env` lines, writes atomically, sets mode `600`, and never prints the values. Environment variables: `DELTA_API_KEY`, `DELTA_API_SECRET` (loaded as `SecretStr` by `app/config.py`). If absent or blank the app runs public-data-only exactly as before.

## API key permissions
Create the key in Delta India → API Management. Delta documents two permissions: *Read Data* and *Trading*. Grant **Read Data only; do not enable Trading.** Note: Delta's own docs are inconsistent on whether wallet balances need Trading permission (the Common Errors section says so; the MCP section lists balances under Read). If the verification returns `UnauthorizedApiAccess`/HTTP 403 with a Read-only key, tell the owner before changing permissions — do not enable Trading without a separate decision.

## IP whitelisting
Delta states only IP addresses located in India can be whitelisted, for both Read-only and Trading keys; multiple IPv4/IPv6 addresses may be comma-separated. If your machine is dual-stack, whitelist both addresses or requests may leave from a non-whitelisted one. Error: `ip_not_whitelisted_for_api_key`.

## Authentication mechanism
Base URL `https://api.india.delta.exchange`. Headers: `api-key`, `timestamp`, `signature`, `User-Agent` (plus `Accept`/`Content-Type: application/json`).

```
signature = hex( HMAC_SHA256( secret, METHOD + timestamp + path + query_string + body ) )
```
- `timestamp`: Unix seconds, identical in header and signed string. Delta accepts signatures only ~5 s old, so each request is signed immediately before sending; no retries.
- `query_string` includes the leading `?` and is built once, then used both for signing and for the URL (they cannot diverge). Empty if no params.
- `body`: compact JSON (`separators=(",",":")`), empty string if none (reserved; the client sends no bodies).
- UTF-8 encoding, hex digest output.

## Read-only verification procedure
1. Complete the credential setup above (owner only).
2. Run:
```bash
python3 scripts/verify_delta_auth.py
```
Output is a JSON status (`credentials_configured`, `authenticated`, `status`, `http_status`, `error_code`, `wallet_asset_count`). Exit code 0 only when authenticated.

## Security precautions
- `.env` is git-ignored; keep it mode `600` (`chmod 600 .env`).
- Secrets are `SecretStr`; masked in `repr`, `model_dump`, logs; never in exceptions (network exception text is dropped, error codes are allow-listed to short alphanumerics).
- Credentials are sent only to `delta_rest_base_url` (default Delta India). Do not change that setting to another host.
- Rotate the key immediately if it is ever shown in a terminal, chat, screenshot or log.
- No API route exposes credentials; no dashboard form exists yet.

## Troubleshooting
| status / error_code | Meaning / action |
|---|---|
| `not_configured` | Run `scripts/set_delta_credentials.py`. |
| `invalid_api_key` | Wrong or revoked key; re-enter. |
| `Signature Mismatch` | Wrong secret (re-enter), or stray whitespace/quotes in `.env`. |
| `SignatureExpired` | System clock skew >5 s; sync time (`sudo sntp -sS time.apple.com`). |
| `ip_not_whitelisted_for_api_key` | Whitelist your current public IP(s) (India-located). |
| `UnauthorizedApiAccess` / 403 | Key lacks permission for the endpoint; see permissions note. |
| `Request blocked by CDN` | Missing/blocked `User-Agent` or IP block. |
| `timeout` / `network_error` | Connectivity; retry later. |
