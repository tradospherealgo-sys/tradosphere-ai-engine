<#
.SYNOPSIS
    Creates a compressed PostgreSQL backup of the Tradosphere database.
#>
[CmdletBinding()]
param(
    [string]$PgBinDir = "C:\Program Files\PostgreSQL\16\bin",
    [string]$BackupDir = "backups"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $repoRoot ".env"
if (-not (Test-Path $envPath)) {
    throw ".env file not found at $envPath"
}

$dbLine = Get-Content $envPath | Where-Object { $_ -match '^\s*DATABASE_URL\s*=' } | Select-Object -First 1
if (-not $dbLine) {
    throw "DATABASE_URL not found in .env"
}

$rawUrl = ($dbLine -replace '^\s*DATABASE_URL\s*=\s*', '').Trim().Trim('"')
$uri = [Uri]($rawUrl -replace '^postgresql\+psycopg://', 'postgresql://')
$userInfo = $uri.UserInfo.Split(':', 2)
$dbUser = [Uri]::UnescapeDataString($userInfo[0])
$dbPass = if ($userInfo.Length -gt 1) { [Uri]::UnescapeDataString($userInfo[1]) } else { "" }
$dbHost = $uri.Host
$dbPort = if ($uri.Port -gt 0) { $uri.Port } else { 5432 }
$dbName = $uri.AbsolutePath.TrimStart('/')

$outDir = Join-Path $repoRoot $BackupDir
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
$stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd_HHmmssZ")
$dumpFile = Join-Path $outDir "tradosphere_${stamp}.dump"

$pgDump = Join-Path $PgBinDir "pg_dump.exe"
if (-not (Test-Path $pgDump)) {
    throw "pg_dump.exe not found at $pgDump"
}

try {
    $env:PGPASSWORD = $dbPass
    & $pgDump -h $dbHost -p $dbPort -U $dbUser -F c -f $dumpFile $dbName
    if ($LASTEXITCODE -ne 0) { throw "pg_dump failed" }
    Write-Host "Backup saved to $dumpFile" -ForegroundColor Green
}
finally {
    $env:PGPASSWORD = ""
    $dbPass = $null
}
