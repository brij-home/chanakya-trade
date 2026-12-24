# ChanakyaTrade Process Watchdog (Windows PowerShell)
# Checks FastAPI (:8765) and Compute Worker telemetry freshness during active trading hours.
# If stopped or stale beyond threshold (and cooldown elapsed), restarts via scripts\service.ps1.
# Safe to schedule via Windows Task Scheduler every 3-5 minutes. Never modifies live trading flags.

param(
    [int]$MaxTelemetryStaleSec = 180,
    [int]$RestartCooldownSec = 300,
    [switch]$ForceCheck,
    [switch]$DryRun
)

$ErrorActionPreference = "Continue"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$DataRoot = if ($env:TRADING_PLATFORM_DATA) { $env:TRADING_PLATFORM_DATA } else { Join-Path $HOME ".trading_platform" }
$LogsDir = Join-Path $DataRoot "logs"
$WatchLog = Join-Path $LogsDir "watchdog.log"
$CooldownFile = Join-Path $LogsDir "watchdog_last_restart.txt"
$TelemetryFile = Join-Path $LogsDir "compute_telemetry.json"
$ServiceScript = Join-Path $PSScriptRoot "service.ps1"

New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

function Write-WatchLog([string]$Msg) {
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    Add-Content -Path $WatchLog -Value "[$ts] $Msg" -Encoding UTF8
    Write-Output "[$ts] $Msg"
}

# Only enforce auto-restart Mon-Fri 09:10-15:50 IST unless -ForceCheck supplied
$now = Get-Date
$hhmm = $now.Hour * 100 + $now.Minute
$isWeekday = ($now.DayOfWeek -ne [System.DayOfWeek]::Saturday) -and ($now.DayOfWeek -ne [System.DayOfWeek]::Sunday)
if (-not $ForceCheck -and (-not $isWeekday -or $hhmm -lt 910 -or $hhmm -gt 1550)) {
    exit 0
}

$needRestart = $false
$reasons = @()

# 1. Check FastAPI TCP listener on 8765
$apiUp = $false
try {
    $tcp = Test-NetConnection -ComputerName "127.0.0.1" -Port 8765 -InformationLevel Quiet -WarningAction SilentlyContinue
    $apiUp = [bool]$tcp
} catch {
    $apiUp = $false
}
if (-not $apiUp) {
    $needRestart = $true
    $reasons += "backend_8765_down"
}

# 2. Check compute_telemetry.json freshness
if (Test-Path $TelemetryFile) {
    $ageSec = ((Get-Date) - (Get-Item $TelemetryFile).LastWriteTime).TotalSeconds
    if ($ageSec -gt $MaxTelemetryStaleSec) {
        $needRestart = $true
        $reasons += "compute_telemetry_stale_$([int]$ageSec)s"
    }
} else {
    $needRestart = $true
    $reasons += "compute_telemetry_missing"
}

if (-not $needRestart) {
    exit 0
}

# 3. Respect cooldown to prevent crash-restart thrashing
if (Test-Path $CooldownFile) {
    try {
        $lastEpoch = [double](Get-Content $CooldownFile -Raw).Trim()
        $nowEpoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $elapsed = $nowEpoch - $lastEpoch
        if ($elapsed -lt $RestartCooldownSec) {
            Write-WatchLog "SKIP restart (cooldown $([int]$elapsed)s < ${RestartCooldownSec}s): $($reasons -join ', ')"
            exit 0
        }
    } catch {
        # Ignore corrupt cooldown file and proceed
    }
}

$reasonStr = $reasons -join ", "
if ($DryRun) {
    Write-WatchLog "DRY_RUN would restart service: $reasonStr"
    exit 0
}

Write-WatchLog "RESTARTING service: $reasonStr"
$nowEpoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
Set-Content -Path $CooldownFile -Value "$nowEpoch" -Encoding ASCII
& powershell -ExecutionPolicy Bypass -File $ServiceScript -Action restart 2>&1 | ForEach-Object {
    Add-Content -Path $WatchLog -Value "  $_" -Encoding UTF8
}
Write-WatchLog "RESTART dispatched."
