# ChanakyaTrade Process Watchdog (Windows PowerShell)
# Checks FastAPI (:8765) and Compute Worker telemetry freshness during active trading hours.
# If stopped or stale beyond threshold (and cooldown elapsed), restarts via scripts\service.ps1.
# Safe to schedule via scripts\register_watchdog.ps1 (GUI-subsystem pythonw.exe + run_hidden.py).
# Never modifies live trading flags.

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
$PowerShellExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"

function Write-WatchLog([string]$Msg) {
    if (-not (Test-Path $LogsDir)) {
        New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null
    }
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    Add-Content -Path $WatchLog -Value "[$ts] $Msg" -Encoding UTF8
    Write-Output "[$ts] $Msg"
}

function Test-TcpPortFast([string]$TargetHost, [int]$Port, [int]$TimeoutMs = 1000) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($TargetHost, $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
            return $false
        }
        $client.EndConnect($iar)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
        $client.Dispose()
    }
}

# Enforce API liveness Mon-Fri 06:25-15:50 IST (covers 06:35 token refresh, 08:00 LODR poll, 08:45 warmup)
# and enforce compute_telemetry freshness strictly during active market hours 09:10-15:50 IST.
$now = Get-Date
$hhmm = $now.Hour * 100 + $now.Minute
$isWeekday = ($now.DayOfWeek -ne [System.DayOfWeek]::Saturday) -and ($now.DayOfWeek -ne [System.DayOfWeek]::Sunday)
if (-not $ForceCheck -and (-not $isWeekday -or $hhmm -lt 625 -or $hhmm -gt 1550)) {
    exit 0
}
$checkTelemetry = $ForceCheck -or ($hhmm -ge 910 -and $hhmm -le 1550)

$needRestart = $false
$reasons = @()

# 1. Check FastAPI TCP listener on 8765 (<10ms vs slow Test-NetConnection)
$apiUp = Test-TcpPortFast -TargetHost "127.0.0.1" -Port 8765 -TimeoutMs 1000
if (-not $apiUp) {
    $needRestart = $true
    $reasons += "backend_8765_down"
}

# 2. Check compute_telemetry.json freshness (active market hours only to avoid pre-open thrash)
if ($checkTelemetry) {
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
if (-not (Test-Path $LogsDir)) {
    New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null
}
$nowEpoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
Set-Content -Path $CooldownFile -Value "$nowEpoch" -Encoding ASCII

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $PowerShellExe
$psi.Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$ServiceScript`" -Action restart"
$psi.WorkingDirectory = $RepoRoot
$psi.UseShellExecute = $false
$psi.CreateNoWindow = $true
$psi.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true

$proc = New-Object System.Diagnostics.Process
$proc.StartInfo = $psi
try {
    [void]$proc.Start()
    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    if (-not $proc.WaitForExit(180000)) {
        try { $proc.Kill() } catch {}
        Write-WatchLog "RESTART timed out after 180s."
        exit 124
    }
    $outText = $stdoutTask.GetAwaiter().GetResult()
    $errText = $stderrTask.GetAwaiter().GetResult()
    foreach ($line in ($outText -split "`r?`n")) {
        if ($line.Trim()) { Add-Content -Path $WatchLog -Value "  $line" -Encoding UTF8 }
    }
    foreach ($line in ($errText -split "`r?`n")) {
        if ($line.Trim()) { Add-Content -Path $WatchLog -Value "  [stderr] $line" -Encoding UTF8 }
    }
    Write-WatchLog "RESTART finished (exit=$($proc.ExitCode))."
    exit $proc.ExitCode
} catch {
    Write-WatchLog "RESTART launch error: $_"
    exit 1
} finally {
    $proc.Dispose()
}
