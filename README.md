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

2. Install dependencies:
```powershell
pip install -r requirements.txt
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

Available endpoints:
- `GET /` — Service online status
- `GET /health` — Basic liveness check (does not verify database or exchange connectivity)

## Running Tests

```powershell
pytest
```
