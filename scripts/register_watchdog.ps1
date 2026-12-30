# Register or unregister the ChanakyaTradeWatchdog Windows Scheduled Task
# cleanly with ZERO console window flash (GUI-subsystem pythonw.exe + run_hidden.py)
# and scoped strictly to NSE/BSE weekday market hours (Mon-Fri 09:10-15:55 IST).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\register_watchdog.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\register_watchdog.ps1 -Unregister

[CmdletBinding()]
param(
    [string]$TaskName = "ChanakyaTradeWatchdog",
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

# Mon-Fri 09:10 IST, repeating every 5 minutes for 6h45m (covers 09:10-15:55 IST).
# PS 5.1 New-ScheduledTaskTrigger -Weekly does not expose -RepetitionInterval, so copy
# the Repetition pattern from a temporary -Once trigger.
$WeeklyTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "09:10"
$RepTemplate = New-ScheduledTaskTrigger -Once -At "09:10" -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Hours 6 -Minutes 45)
$WeeklyTrigger.Repetition = $RepTemplate.Repetition

$Settings = New-ScheduledTaskSettingsSet `
    -Hidden `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -AllowStartIfOnBatteries:$false `
    -DontStopIfGoingOnBatteries:$false `
    -StartWhenAvailable:$false

$UserIdentity = if ($env:USERDOMAIN) { "$($env:USERDOMAIN)\$($env:USERNAME)" } else { $env:USERNAME }
$Principal = New-ScheduledTaskPrincipal -UserId $UserIdentity -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $WeeklyTrigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "ChanakyaTrade market-hours process watchdog (hidden via pythonw.exe; Mon-Fri 09:10-15:55 IST every 5 min)." `
    -Force | Out-Null

Write-Host "[+] Registered '$TaskName' cleanly:" -ForegroundColor Green
Write-Host "    Execute:  $PythonW" -ForegroundColor DarkGray
Write-Host "    Schedule: Mon-Fri 09:10-15:55 IST, every 5 min (Hidden, zero console popup)" -ForegroundColor DarkGray
