<#
.SYNOPSIS
    Launches the Tradosphere AI workstation (FastAPI backend + Vite frontend) on Windows 11.
#>
[CmdletBinding()]
param(
    [switch]$BuildFrontendFirst
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$pyExe = Join-Path $repoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $pyExe)) {
    throw "Python virtual environment not found at $pyExe"
}

if ($BuildFrontendFirst) {
    Write-Host "Building frontend production bundle..." -ForegroundColor Cyan
    npm.cmd --prefix (Join-Path $repoRoot "frontend") run build
    if ($LASTEXITCODE -ne 0) { throw "Frontend build failed" }
}

Write-Host "Starting FastAPI backend on http://127.0.0.1:8000 ..." -ForegroundColor Cyan
$backend = Start-Process -FilePath $pyExe `
    -ArgumentList "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000" `
    -WorkingDirectory $repoRoot -PassThru

Write-Host "Starting Frontend on http://127.0.0.1:5173 ..." -ForegroundColor Cyan
$frontend = Start-Process -FilePath "npm.cmd" `
    -ArgumentList "--prefix", (Join-Path $repoRoot "frontend"), "run", "dev", "--", "--host", "127.0.0.1", "--port", "5173" `
    -WorkingDirectory $repoRoot -PassThru

Write-Host "Tradosphere AI Workstation running. Backend PID=$($backend.Id), Frontend PID=$($frontend.Id)" -ForegroundColor Green
Write-Host "Open http://127.0.0.1:5173 in your browser. Press Ctrl+C or stop both PIDs to shut down."
