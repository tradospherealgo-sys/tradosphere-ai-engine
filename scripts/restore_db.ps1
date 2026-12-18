<#
.SYNOPSIS
    Restores a compressed PostgreSQL backup (.dump) into a target database safely.
.DESCRIPTION
    Supports restoring into a separate disposable verification database (-TargetDatabase) without
    touching the live database. Refuses destructive --clean restores onto the configured live
    database unless -ForceLiveRestore is explicitly specified, and takes a pre-restore backup first.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$DumpFile,
    [string]$TargetDatabase = "",
    [switch]$ForceLiveRestore,
    [switch]$SkipPreRestoreBackup,
    [string]$PgBinDir = "C:\Program Files\PostgreSQL\16\bin"
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path $DumpFile)) {
    throw "Dump file not found: $DumpFile"
}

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
$liveDbName = $uri.AbsolutePath.TrimStart('/')
$effectiveDb = if ([string]::IsNullOrWhiteSpace($TargetDatabase)) { $liveDbName } else { $TargetDatabase.Trim() }

if ($effectiveDb -notmatch '^[a-zA-Z_][a-zA-Z0-9_]*$') {
    throw "Invalid target database identifier '$effectiveDb'."
}

if ($effectiveDb -eq $liveDbName -and -not $ForceLiveRestore) {
    throw "Refusing destructive '--clean' restore against configured live database '$liveDbName'. Pass -TargetDatabase <disposable_db> to verify cleanly, or explicitly pass -ForceLiveRestore to overwrite the live database."
}

$pgRestore = Join-Path $PgBinDir "pg_restore.exe"
if (-not (Test-Path $pgRestore)) {
    throw "pg_restore.exe not found at $pgRestore"
}

if ($effectiveDb -eq $liveDbName -and -not $SkipPreRestoreBackup) {
    $backupScript = Join-Path $PSScriptRoot "backup_db.ps1"
    if (Test-Path $backupScript) {
        Write-Host "Running pre-restore safety backup before restoring live database '$effectiveDb'..." -ForegroundColor Yellow
        & $backupScript -PgBinDir $PgBinDir
        if ($LASTEXITCODE -ne 0) { throw "Pre-restore safety backup failed; aborting restore." }
    }
}

try {
    $env:PGPASSWORD = $dbPass
    & $pgRestore -h $dbHost -p $dbPort -U $dbUser -d $effectiveDb --clean --if-exists --no-owner --no-acl $DumpFile
    if ($LASTEXITCODE -ne 0) { throw "pg_restore failed for target database '$effectiveDb'" }
    Write-Host "Database '$effectiveDb' restored cleanly from $DumpFile" -ForegroundColor Green
}
finally {
    $env:PGPASSWORD = ""
    $dbPass = $null
}
