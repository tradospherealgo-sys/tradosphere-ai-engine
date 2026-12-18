<#
.SYNOPSIS
    Registers (or removes) a per-user Windows Scheduled Task that starts the
    Tradosphere supervisor at logon and restarts it if it ever exits.

.DESCRIPTION
    The task runs scripts\supervisor.py with the repository's .venv pythonw.exe
    (no console window). The supervisor itself restarts the backend on crash or
    hang; the Scheduled Task restarts the supervisor (every 1 minute, up to 999
    times) and starts it again after reboot/logon. Runs as the current user, no
    elevation, no stored password.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
    powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$Uninstall,
    [string]$TaskName = "TradosphereSupervisor"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'." -ForegroundColor Green
    } else {
        Write-Host "Scheduled task '$TaskName' is not registered."
    }
    return
}

$pythonw = Join-Path $repoRoot ".venv\Scripts\pythonw.exe"
$supervisor = Join-Path $repoRoot "scripts\supervisor.py"
if (-not (Test-Path $pythonw)) { throw "Virtualenv interpreter not found at $pythonw" }
if (-not (Test-Path $supervisor)) { throw "Supervisor not found at $supervisor" }

# Validate the environment before registering anything.
& (Join-Path $repoRoot ".venv\Scripts\python.exe") $supervisor --once-check
if ($LASTEXITCODE -ne 0) { throw "Supervisor environment check failed (exit $LASTEXITCODE)" }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$supervisor`"" -WorkingDirectory $repoRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartInterval (New-TimeSpan -Minutes 1) -RestartCount 999 `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Keeps the Tradosphere AI Engine backend running (scripts\supervisor.py)" -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName' (starts at logon, restarts on exit)." -ForegroundColor Green
Write-Host "Start now:  Start-ScheduledTask -TaskName $TaskName"
Write-Host "Logs:       $repoRoot\logs\supervisor.log"
Write-Host "Note: keep the laptop from sleeping (Settings > Power) for continuous market data."
