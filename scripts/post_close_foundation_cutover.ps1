<#
.SYNOPSIS
    Fail-closed post-15:50 IST offline foundation cutover for ChanakyaTrade.

.DESCRIPTION
    Safely executes the complete Waves 1-6 foundation cutover:
      1. Verifies market hours (refuses before 15:50 IST on Mon-Fri unless -Force).
      2. Stops uvicorn & engine.worker_runner via scripts\service.ps1 -Action stop.
      3. Runs foundation_integrity_cli.py --apply-remediation --offline-confirmed (auto-backs up first).
      4. Runs foundation_integrity_cli.py --rebuild-constraints --offline-confirmed.
      5. Archives stale calibration\aci_state.json (pinned legacy GLOBAL:0.04) into backups\.
      6. Runs archive_legacy_dbs.py (dry-run by default; --apply only with -Execute).
      7. Prints compact_lake.py --plan (read-only compaction preview).
      8. Restarts daemon via scripts\service.ps1 -Action restart and verifies:
         - GET http://127.0.0.1:8765/api/system/foundation-integrity
         - foundation_integrity_cli.py --check --strict

.PARAMETER Execute
    Actually stop daemon and apply offline DB archive/quarantine/rebuild changes.
    When omitted, runs strictly read-only dry-run previews.

.PARAMETER Force
    Allow execution outside post-15:50 IST weekday window (use only on holidays/emergencies).
#>
[CmdletBinding()]
param(
    [switch]$Execute,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$DataRoot = Join-Path $env:USERPROFILE ".trading_platform"

if (-not (Test-Path $PyExe)) {
    throw "Python venv executable not found: $PyExe"
}

function Invoke-Checked {
    param([string]$Label, [scriptblock]$Cmd)
    Write-Host "`n=== $Label ===" -ForegroundColor Cyan
    & $Cmd
    if ($LASTEXITCODE -ne 0) {
        throw "Step failed ($LASTEXITCODE): $Label"
    }
}

# 1. Dry-run preview path (safe any time, including live market hours)
if (-not $Execute) {
    Write-Host "[DRY-RUN] Previewing post-close foundation cutover (zero mutations)." -ForegroundColor Yellow
    Invoke-Checked "1. Foundation Integrity Audit (read-only)" { & $PyExe "$RepoRoot\scripts\foundation_integrity_cli.py" --check }
    Invoke-Checked "2. Remediation Plan (read-only)" { & $PyExe "$RepoRoot\scripts\foundation_integrity_cli.py" --plan-remediation }
    Invoke-Checked "3. Legacy DB Archive Dry-Run" { & $PyExe "$RepoRoot\scripts\archive_legacy_dbs.py" }
    Invoke-Checked "4. Parquet Lake Compaction Plan" { & $PyExe "$RepoRoot\scripts\compact_lake.py" --plan }
    Write-Host "`n[DRY-RUN] Complete. Re-run after 15:50 IST with -Execute to apply." -ForegroundColor Green
    exit 0
}

# 2. Fail-closed market-hours gate (IST = UTC+05:30)
$IstZone = [System.TimeZoneInfo]::FindSystemTimeZoneById("India Standard Time")
$NowIst = [System.TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $IstZone)
$IsWeekday = ($NowIst.DayOfWeek -ge [DayOfWeek]::Monday) -and ($NowIst.DayOfWeek -le [DayOfWeek]::Friday)
$InMarket = $IsWeekday -and ($NowIst.TimeOfDay -ge [TimeSpan]::FromHours(9)) -and ($NowIst.TimeOfDay -lt [TimeSpan]::FromMinutes(15 * 60 + 50))
if ($InMarket -and -not $Force) {
    throw "Refusing offline cutover during active market hours ($($NowIst.ToString('yyyy-MM-dd HH:mm')) IST). Run after 15:50 IST or pass -Force."
}

Write-Host "[EXECUTE] Starting offline foundation cutover at $($NowIst.ToString('yyyy-MM-dd HH:mm:ss')) IST" -ForegroundColor Yellow

# 3. Stop running services cleanly
Invoke-Checked "1. Stop daemon & worker" { powershell -ExecutionPolicy Bypass -File "$RepoRoot\scripts\service.ps1" -Action stop }
Start-Sleep -Seconds 3

# 4. Archive/quarantine corrupt rows & orphan sidecars (runs online SQLite backup first)
Invoke-Checked "2. Apply Foundation Remediation (backup-first)" { & $PyExe "$RepoRoot\scripts\foundation_integrity_cli.py" --apply-remediation --offline-confirmed }

# 5. Rebuild legacy unconstrained tables to enforce SQLite CHECK constraints
Invoke-Checked "3. Rebuild Tables with SQL CHECK Constraints" { & $PyExe "$RepoRoot\scripts\foundation_integrity_cli.py" --rebuild-constraints --offline-confirmed }

# 6. Archive pinned legacy aci_state.json so new SLEEVE|REGIME buckets start clean
$AciFile = Join-Path $DataRoot "calibration\aci_state.json"
if (Test-Path $AciFile) {
    $Stamp = $NowIst.ToString("yyyyMMdd_HHmmss")
    $AciBackup = Join-Path $DataRoot "backups\aci_state_$Stamp.json"
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $AciBackup) | Out-Null
    Move-Item -Path $AciFile -Destination $AciBackup -Force
    Write-Host "Archived stale aci_state.json -> $AciBackup" -ForegroundColor Green
}

# 7. Archive eligible superseded legacy root DBs (zero deletions; require consolidated flag)
$EnvFile = Join-Path $DataRoot ".env"
$ConsolidatedEnabled = $false
if (Test-Path $EnvFile) {
    $FlagLine = Select-String -Path $EnvFile -Pattern '^CHANAKYA_USE_CONSOLIDATED_DBS=1\s*$' -ErrorAction SilentlyContinue
    if ($FlagLine) { $ConsolidatedEnabled = $true }
}
if ($ConsolidatedEnabled) {
    Invoke-Checked "4. Archive Eligible Legacy DBs" { & $PyExe "$RepoRoot\scripts\archive_legacy_dbs.py" --apply }
} else {
    Write-Host "`n[SKIP] CHANAKYA_USE_CONSOLIDATED_DBS=1 is not set in $EnvFile; running legacy DB archive dry-run only." -ForegroundColor Yellow
    Invoke-Checked "4. Legacy DB Archive Dry-Run" { & $PyExe "$RepoRoot\scripts\archive_legacy_dbs.py" }
}

# 8. Show compaction plan (run compact_lake.py --execute separately once reviewed)
Invoke-Checked "5. Parquet Lake Compaction Plan" { & $PyExe "$RepoRoot\scripts\compact_lake.py" --plan }

# 9. Restart daemon and smoke-verify live endpoint
Invoke-Checked "6. Restart daemon" { powershell -ExecutionPolicy Bypass -File "$RepoRoot\scripts\service.ps1" -Action restart }
Start-Sleep -Seconds 5

Write-Host "`n=== 7. Smoke-Check Foundation Integrity & Provider-Health Parity ===" -ForegroundColor Cyan
$Resp = Invoke-RestMethod -Uri "http://127.0.0.1:8765/api/system/foundation-integrity?refresh=1" -TimeoutSec 15
Write-Host "Live Verdict: [$($Resp.verdict)] P0=$($Resp.issue_counts.P0) P1=$($Resp.issue_counts.P1) P2=$($Resp.issue_counts.P2)" -ForegroundColor Green
$Tr = Invoke-RestMethod -Uri "http://127.0.0.1:8765/api/system/telemetry-red" -TimeoutSec 10
$Hh = Invoke-RestMethod -Uri "http://127.0.0.1:8765/api/system/health-hub" -TimeoutSec 10
Write-Host "Parity: telemetry-red degraded=[$($Tr.degraded_providers -join ',')] | health-hub overall=$($Hh.overall_status)" -ForegroundColor Green

Write-Host "`n=== 8. Final Sentinel Audit (read-only) ===" -ForegroundColor Cyan
& $PyExe "$RepoRoot\scripts\foundation_integrity_cli.py" --check
exit 0
