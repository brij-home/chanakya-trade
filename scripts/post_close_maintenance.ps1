<#
.SYNOPSIS
    Safe, idempotent post-close maintenance runner for ChanakyaTrade.
.DESCRIPTION
    Dry-run by default (-Plan). With -Execute, stops background services, backs up SQLite DBs,
    runs non-destructive foundation remediation (archives bad rows & nulls extreme IV skew/slope),
    compacts fragmented warehouse Parquet dirs (with compact.lock), vacuums market_data.db,
    and restarts the service. Refuses to run during active NSE/BSE derivative hours (09:00-15:45 IST)
    unless -Force is passed.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\post_close_maintenance.ps1 -Plan
    powershell -ExecutionPolicy Bypass -File scripts\post_close_maintenance.ps1 -Execute
#>
param(
    [switch]$Plan,
    [switch]$Execute,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) { $PyExe = "python" }

$Ist = [System.TimeZoneInfo]::FindSystemTimeZoneById("India Standard Time")
$NowIst = [System.TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $Ist)
$Hm = $NowIst.Hour * 100 + $NowIst.Minute
$IsWeekday = $NowIst.DayOfWeek -notin @([DayOfWeek]::Saturday, [DayOfWeek]::Sunday)
$InActiveHours = $IsWeekday -and ($Hm -ge 900) -and ($Hm -le 1545)

Write-Host "=== ChanakyaTrade Post-Close Maintenance ($($NowIst.ToString('yyyy-MM-dd HH:mm:ss')) IST) ==="

if (-not $Execute -or $Plan) {
    Write-Host "[PLAN] Dry-run mode (pass -Execute after 15:45 IST to mutate)."
    & $PyExe -c "import json; from engine.foundation_integrity import plan_foundation_remediation; print(json.dumps(plan_foundation_remediation(), indent=2))"
    & $PyExe (Join-Path $RepoRoot "scripts\compact_lake.py") --plan
    & $PyExe (Join-Path $RepoRoot "scripts\compact_lake.py") --compact-warehouse
    exit 0
}

if ($InActiveHours -and -not $Force) {
    Write-Error "Refusing offline DB/Parquet maintenance during active derivative hours ($($NowIst.ToString('HH:mm')) IST). Run after 15:45 IST or pass -Force."
    exit 2
}

Write-Host "[1/6] Stopping background services..."
powershell -ExecutionPolicy Bypass -File (Join-Path $RepoRoot "scripts\service.ps1") -Action stop

try {
    Write-Host "[2/6] Running non-destructive foundation remediation (with DB backup)..."
    & $PyExe -c "import json; from engine.foundation_remediation import apply_foundation_remediation; print(json.dumps(apply_foundation_remediation(offline_confirmed=True, create_backup=True), indent=2))"
    if ($LASTEXITCODE -ne 0) { throw "foundation_remediation failed ($LASTEXITCODE)" }

    Write-Host "[3/6] Compacting fragmented warehouse Parquet partitions (lock-guarded)..."
    & $PyExe (Join-Path $RepoRoot "scripts\compact_lake.py") --compact-warehouse --execute
    if ($LASTEXITCODE -ne 0) { throw "compact_warehouse failed ($LASTEXITCODE)" }

    Write-Host "[4/6] Reclaiming dead SQLite pages in market_data.db..."
    & $PyExe (Join-Path $RepoRoot "scripts\compact_lake.py") --vacuum-market-db
    if ($LASTEXITCODE -ne 0) { throw "vacuum_market_db failed ($LASTEXITCODE)" }

    Write-Host "[5/6] Reaping stale 0-byte lock sidecars..."
    & $PyExe (Join-Path $RepoRoot "scripts\compact_lake.py") --reap-locks --execute
}
finally {
    Write-Host "[6/6] Restarting ChanakyaTrade services..."
    powershell -ExecutionPolicy Bypass -File (Join-Path $RepoRoot "scripts\service.ps1") -Action restart
}
Write-Host "[SUCCESS] Post-close maintenance finished."
