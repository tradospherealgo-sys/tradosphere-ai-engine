<#
.SYNOPSIS
    Registers (or removes) per-user Scheduled Tasks for daily PostgreSQL backups and a
    weekly restore drill (scripts\db_backup.py).

.DESCRIPTION
    Daily 02:30   backup  -> backups\ (keeps 14) and a second copy in -CopyTo (another
                  disk, USB drive or a synced folder such as OneDrive) so one disk
                  failure cannot take the database and its backups together.
    Sunday 03:30  drill   -> restores the newest dump into <db>_restore_drill, compares
                  row counts with the backup manifest, then drops that database. The live
                  database is only read.
    Runs as the current user without elevation. Output: logs\backup-task.log.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install_backup_task.ps1 -CopyTo "D:\TradosphereBackups"
    powershell -ExecutionPolicy Bypass -File scripts\install_backup_task.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$CopyTo = "",
    [int]$Keep = 14,
    [string]$PgBinDir = "",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$names = @("TradosphereDbBackup", "TradosphereDbRestoreDrill")

if ($Uninstall) {
    foreach ($n in $names) {
        if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $n -Confirm:$false
            Write-Host "Removed $n"
        }
    }
    return
}

$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
$tool = Join-Path $repoRoot "scripts\db_backup.py"
if (-not (Test-Path $python)) { throw "Virtualenv interpreter not found at $python" }
if ([string]::IsNullOrWhiteSpace($CopyTo)) {
    Write-Warning "No -CopyTo given: backups stay on the same disk as the database."
}
$log = Join-Path $repoRoot "logs\backup-task.log"
$pgArg = if ($PgBinDir) { "--pg-bin-dir `"$PgBinDir`" " } else { "" }
$copyArg = if ($CopyTo) { "--copy-to `"$CopyTo`" " } else { "" }

# cmd /c lets the task append stdout/stderr to the log file.
$backupCmd = "/c `"`"$python`" `"$tool`" $pgArg backup $copyArg--keep $Keep >> `"$log`" 2>&1`""
$drillCmd = "/c `"for /f %f in ('dir /b /o-d `"$repoRoot\backups\*.dump`"') do (`"$python`" `"$tool`" $pgArg drill `"$repoRoot\backups\%f`" >> `"$log`" 2>&1 & exit /b)`""

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $names[0] -Force -Settings $settings -Principal $principal `
    -Action (New-ScheduledTaskAction -Execute "cmd.exe" -Argument $backupCmd -WorkingDirectory $repoRoot) `
    -Trigger (New-ScheduledTaskTrigger -Daily -At 2:30am) `
    -Description "Tradosphere PostgreSQL backup (scripts\db_backup.py backup)" | Out-Null

Register-ScheduledTask -TaskName $names[1] -Force -Settings $settings -Principal $principal `
    -Action (New-ScheduledTaskAction -Execute "cmd.exe" -Argument $drillCmd -WorkingDirectory $repoRoot) `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 3:30am) `
    -Description "Tradosphere restore drill into a disposable database (scripts\db_backup.py drill)" | Out-Null

Write-Host "Registered $($names -join ', '). Run one now: Start-ScheduledTask -TaskName TradosphereDbBackup" -ForegroundColor Green
Write-Host "Log: $log"
