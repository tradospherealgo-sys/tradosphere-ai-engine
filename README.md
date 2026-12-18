# Tradosphere AI Engine

AI-powered trading intelligence for Delta Exchange India.

## Core Strategy
- Liquidity sweep and reclaim
- Previous-day Fibonacci pivots
- Swing-based Fibonacci retracement
- EMA 9 alignment: 4H, 1H, 15M, 5M

## Safety
Manual trade ideas only. No automated order placement.

## Setup (Windows PowerShell)

Requires Python 3.12.

1. Create and activate the virtual environment:
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

2. Install dependencies (the lock file pins every package by hash):
```powershell
pip install --require-hashes -r requirements.lock.txt
# test tooling, for development only:
pip install -r requirements-dev.txt
```

3. Create your local environment file from the template:
```powershell
Copy-Item .env.example .env
```

## Running the API Server

Start the FastAPI development server with `uvicorn`:
```powershell
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Health endpoints:
- `GET /health/live` — process is up and the event loop answers (the supervisor's liveness probe)
- `GET /health/ready` — readiness gate: 200 only when database, market data and workers are healthy
- `GET /health/system` — current and peak memory, CPU, threads, open handles
- `GET /health/market-data`, `GET /health/database` — component detail
- `GET /market-data/rate-limit-quota` — Delta public REST quota left in the current window

## Operations runbook

### Normal operation (Windows workstation)
```powershell
# one-off: start under the supervisor (restarts on crash or hang, logs to logs\)
.\.venv\Scripts\python.exe scripts\supervisor.py
# permanent: start at logon and keep the supervisor itself alive
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
# remove it again
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Uninstall
```
The supervisor checks `/health/live` every 15 s; three failed probes kill the whole
process tree and restart it. A crash is noticed within about 1 s. Logs:
`logs\supervisor.log` (restarts, recoveries), `logs\backend-console.log` (raw backend
output), `logs\tradosphere.log` (structured JSON).

### Local API token
Mutating API calls need the header `X-Tradosphere-Token`. Unless `LOCAL_API_TOKEN` is set,
a random token is created on first start in `.runtime\local_api_token` (owner-only file).
The Vite dev and preview servers read it and add the header for the UI automatically.

### Alerts
Set `ALERT_WEBHOOK_URL` (Slack/Discord-compatible) or `ALERT_TELEGRAM_BOT_TOKEN` +
`ALERT_TELEGRAM_CHAT_ID` in `.env`. WARNING and above are pushed with a 15-minute
de-duplication window; a "Resolved:" message follows when the condition clears, and the
supervisor reports crash, hang and recovery.

### Backups and restore
```powershell
# daily backup at 02:30 with a second copy on another disk; weekly restore drill (Sunday 03:30)
powershell -ExecutionPolicy Bypass -File scripts\install_backup_task.ps1 -CopyTo "D:\TradosphereBackups"
# by hand
.\.venv\Scripts\python.exe scripts\db_backup.py backup --copy-to "D:\TradosphereBackups"
.\.venv\Scripts\python.exe scripts\db_backup.py verify backups\<file>.dump
.\.venv\Scripts\python.exe scripts\db_backup.py drill  backups\<file>.dump
```
`drill` restores into a throwaway `<db>_restore_drill` database, checks every table's row
count against the backup manifest and drops it; the live database is only read. Restoring
over the live database is deliberately separate: `scripts\restore_db.ps1 -ForceLiveRestore`
(it takes a safety backup first).

### AI cost control
`AI_DAILY_TOKEN_BUDGET` caps tokens per UTC day across all providers (0 = no cap). When the
cap is reached the engine keeps producing deterministic analysis without calling a
provider. `GET /ai/status` shows the budget and today's usage.

### Troubleshooting
| Symptom | Check |
|---|---|
| UI shows 401 on save/execute | the backend and Vite must share `.runtime\local_api_token`; restart both |
| `/health/ready` is 503 | `GET /health/database` and `/health/market-data` name the failing part |
| Restarts in `supervisor.log` | the line before "Restarting" gives the reason (exit code or hang) |
| No candles for one symbol | `GET /health/market-data` → `feed_statuses`; a quiet feed is resubscribed, then reconnected once |
| Backup task failed | `logs\backup-task.log`; run `db_backup.py backup` by hand to see the error |

## Running Tests

```powershell
pytest
```
# tradosphere-ai-engine
