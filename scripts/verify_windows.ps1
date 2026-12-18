<#
.SYNOPSIS
    Windows verification for Tradosphere (Task 22, phase 13). Read-only by default.

.DESCRIPTION
    Runs the checks that cannot be proven from macOS and prints PASS / FAIL / SKIP for each:
      1  Python 3.12 virtualenv present
      2  Locked dependencies installed and consistent (pip check)
      3  Backend test suite (includes Windows process-tree kill, CTRL_BREAK stop and
         supervisor recovery tests, which run against stub children, not the live app)
      4  Telemetry reports current + peak memory, threads and handle count on Windows
      5  Supervisor environment check (--once-check)
      6  Autostart and backup Scheduled Tasks registered
      7  Frontend lint, type check, tests and build
      8  Newest backup verifies (checksum + archive readable; read-only)
      9  (only with -IncludeRestoreDrill) restore drill into a throwaway database on the
         PostgreSQL server named in .env. It creates and drops <db>_restore_drill and only
         reads the live database. Run it only when you are happy for that to happen.

    Nothing here changes .env, the live database, Scheduled Tasks or running processes.
    Copy the whole output back into the Task 22 report.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\verify_windows.ps1
    powershell -ExecutionPolicy Bypass -File scripts\verify_windows.ps1 -IncludeRestoreDrill
#>
[CmdletBinding()]
param(
    [switch]$IncludeRestoreDrill,
    [switch]$SkipFrontend
)

$ErrorActionPreference = "Continue"
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot
$py = Join-Path $repoRoot ".venv\Scripts\python.exe"
$results = New-Object System.Collections.Generic.List[string]

function Record([string]$name, [string]$status, [string]$detail = "") {
    $line = "{0,-5} {1}{2}" -f $status, $name, $(if ($detail) { " - $detail" } else { "" })
    $results.Add($line)
    $color = switch ($status) { "PASS" { "Green" } "FAIL" { "Red" } default { "Yellow" } }
    Write-Host $line -ForegroundColor $color
}

Write-Host "Tradosphere Windows verification  $(Get-Date -Format o)"
Write-Host "Windows $([Environment]::OSVersion.VersionString)"

# 1
if (Test-Path $py) {
    $ver = & $py -c "import sys; print('%d.%d.%d' % sys.version_info[:3])"
    if ($ver -like "3.12.*") { Record "Python virtualenv" "PASS" $ver } else { Record "Python virtualenv" "FAIL" "found $ver, need 3.12" }
} else {
    Record "Python virtualenv" "FAIL" ".venv missing: python -m venv .venv; .venv\Scripts\pip install --require-hashes -r requirements.lock.txt"
    $results | Out-Host; exit 1
}

# 2
$check = & $py -m pip check 2>&1
if ($LASTEXITCODE -eq 0) { Record "Dependencies consistent" "PASS" } else { Record "Dependencies consistent" "FAIL" ($check | Select-Object -First 3 | Out-String).Trim() }

# 3
$env:TRADOSPHERE_ENV_FILE = ""          # tests must not read .env
$pytestOut = & $py -m pytest -q -p no:cacheprovider 2>&1
$summary = ($pytestOut | Select-String -Pattern "passed|failed|error" | Select-Object -Last 1).Line
if ($LASTEXITCODE -eq 0) { Record "Backend tests" "PASS" $summary } else { Record "Backend tests" "FAIL" $summary; $pytestOut | Select-String "^FAILED" | Out-Host }
Remove-Item Env:\TRADOSPHERE_ENV_FILE -ErrorAction SilentlyContinue

# 4
$tel = & $py -c "from app.config import Settings; from app.core.telemetry import SystemTelemetryService as T; t=T(settings=Settings(_env_file=None)); t.sample_process_resources(); print(t.sample_process_resources().model_dump_json())" 2>&1
try {
    $o = $tel | Select-Object -Last 1 | ConvertFrom-Json
    if ($o.rss_mb -gt 0 -and $o.rss_peak_mb -ge $o.rss_mb -and $o.threads -ge 1 -and $o.open_handles -ge 1) {
        Record "Telemetry current/peak memory" "PASS" "rss=$($o.rss_mb) MB peak=$($o.rss_peak_mb) MB threads=$($o.threads) handles=$($o.open_handles)"
    } else { Record "Telemetry current/peak memory" "FAIL" ($tel | Out-String).Trim() }
} catch { Record "Telemetry current/peak memory" "FAIL" ($tel | Out-String).Trim() }

# 5
$once = & $py scripts\supervisor.py --once-check 2>&1
if ($LASTEXITCODE -eq 0) { Record "Supervisor environment" "PASS" } else { Record "Supervisor environment" "FAIL" ($once | Select-Object -Last 2 | Out-String).Trim() }

# 6
foreach ($t in @("TradosphereSupervisor", "TradosphereDbBackup", "TradosphereDbRestoreDrill")) {
    $task = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
    if ($task) {
        $info = Get-ScheduledTaskInfo -TaskName $t
        Record "Scheduled task $t" "PASS" "state=$($task.State) lastResult=$($info.LastTaskResult) lastRun=$($info.LastRunTime)"
    } else { Record "Scheduled task $t" "SKIP" "not registered (install_autostart.ps1 / install_backup_task.ps1)" }
}

# 7
if ($SkipFrontend) { Record "Frontend" "SKIP" "-SkipFrontend" }
elseif (-not (Get-Command npm -ErrorAction SilentlyContinue)) { Record "Frontend" "SKIP" "npm not on PATH" }
else {
    Push-Location frontend
    foreach ($step in @(@("ci", "ci"), @("lint", "run lint"), @("typecheck", "run typecheck"), @("tests", "test"), @("build", "run build"))) {
        $out = cmd /c "npm $($step[1]) 2>&1"
        if ($LASTEXITCODE -eq 0) { Record "Frontend $($step[0])" "PASS" } else { Record "Frontend $($step[0])" "FAIL" ($out | Select-Object -Last 3 | Out-String).Trim() }
    }
    Pop-Location
}

# 8 / 9
$dump = Get-ChildItem backups\*.dump -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($dump) {
    $v = & $py scripts\db_backup.py verify $dump.FullName 2>&1
    if ($LASTEXITCODE -eq 0) { Record "Backup verify $($dump.Name)" "PASS" ($v | Select-Object -Last 1) } else { Record "Backup verify $($dump.Name)" "FAIL" ($v | Out-String).Trim() }
    if ($IncludeRestoreDrill) {
        $d = & $py scripts\db_backup.py drill $dump.FullName 2>&1
        if ($LASTEXITCODE -eq 0) { Record "Restore drill" "PASS" ($d | Select-Object -Last 1) } else { Record "Restore drill" "FAIL" ($d | Out-String).Trim() }
    } else { Record "Restore drill" "SKIP" "pass -IncludeRestoreDrill to run it" }
} else { Record "Backup verify" "SKIP" "no backups\*.dump yet" }

Write-Host ""
Write-Host "===== SUMMARY ====="
$results | ForEach-Object { Write-Host $_ }
if ($results | Where-Object { $_ -like "FAIL*" }) { exit 1 } else { exit 0 }
