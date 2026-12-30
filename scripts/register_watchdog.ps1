# Register or unregister the ChanakyaTradeWatchdog Windows Scheduled Task
# cleanly with ZERO console window flash (GUI-subsystem pythonw.exe + run_hidden.py)
# and scoped strictly to NSE/BSE weekday pre-market + session hours (Mon-Fri 06:25-15:55 IST).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\register_watchdog.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\register_watchdog.ps1 -WakeToRun
#   powershell -ExecutionPolicy Bypass -File scripts\register_watchdog.ps1 -Unregister

[CmdletBinding()]
param(
    [string]$TaskName = "ChanakyaTradeWatchdog",
    [string]$StartTime = "06:25",
    [switch]$WakeToRun,
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[+] Unregistered scheduled task '$TaskName'." -ForegroundColor Green
    } else {
        Write-Host "[i] Scheduled task '$TaskName' does not exist." -ForegroundColor DarkGray
    }
    exit 0
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$DataRoot = if ($env:TRADING_PLATFORM_DATA) { $env:TRADING_PLATFORM_DATA } else { Join-Path $HOME ".trading_platform" }
$WatchLog = Join-Path (Join-Path $DataRoot "logs") "watchdog.log"
$RunHiddenPy = Join-Path $PSScriptRoot "run_hidden.py"
$WatchdogPs1 = Join-Path $PSScriptRoot "watchdog.ps1"
$PowerShellExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"

# Resolve GUI-subsystem pythonw.exe (never fall back to console python.exe/powershell.exe)
$PythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonW)) {
    $pyCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyCmd -and (Test-Path $pyCmd.Source)) {
        $PythonW = $pyCmd.Source
    } else {
        throw "pythonw.exe not found (checked $PythonW and PATH). Cannot register zero-popup watchdog task."
    }
}
if (-not (Test-Path $RunHiddenPy)) {
    throw "Missing launcher script: $RunHiddenPy"
}
if (-not (Test-Path $WatchdogPs1)) {
    throw "Missing watchdog script: $WatchdogPs1"
}

$TaskArgs = "`"$RunHiddenPy`" --log `"$WatchLog`" --timeout 240 --cwd `"$RepoRoot`" -- `"$PowerShellExe`" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$WatchdogPs1`""
$Action = New-ScheduledTaskAction -Execute $PythonW -Argument $TaskArgs -WorkingDirectory $RepoRoot

# Mon-Fri StartTime (default 06:25 IST) through 15:55 IST, repeating every 5 minutes.
# PS 5.1 New-ScheduledTaskTrigger -Weekly does not expose -RepetitionInterval, so copy
# the Repetition pattern from a temporary -Once trigger.
$startDt = [datetime]::ParseExact($StartTime, "HH:mm", $null)
$endDt = [datetime]::ParseExact("15:55", "HH:mm", $null)
$duration = $endDt - $startDt
if ($duration.TotalMinutes -lt 5) {
    throw "StartTime '$StartTime' must be at least 5 minutes before 15:55."
}
$WeeklyTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $StartTime
$RepTemplate = New-ScheduledTaskTrigger -Once -At $StartTime -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration $duration
$WeeklyTrigger.Repetition = $RepTemplate.Repetition

$Settings = New-ScheduledTaskSettingsSet `
    -Hidden `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -AllowStartIfOnBatteries:$false `
    -DontStopIfGoingOnBatteries:$false `
    -StartWhenAvailable:$WakeToRun.IsPresent `
    -WakeToRun:$WakeToRun.IsPresent

$UserIdentity = if ($env:USERDOMAIN) { "$($env:USERDOMAIN)\$($env:USERNAME)" } else { $env:USERNAME }
$Principal = New-ScheduledTaskPrincipal -UserId $UserIdentity -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $WeeklyTrigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "ChanakyaTrade pre-market & market-hours watchdog (hidden pythonw.exe; Mon-Fri $StartTime-15:55 IST every 5 min)." `
    -Force | Out-Null

Write-Host "[+] Registered '$TaskName' cleanly:" -ForegroundColor Green
Write-Host "    Execute:  $PythonW" -ForegroundColor DarkGray
Write-Host "    Schedule: Mon-Fri $StartTime-15:55 IST, every 5 min (Hidden, WakeToRun=$($WakeToRun.IsPresent))" -ForegroundColor DarkGray
