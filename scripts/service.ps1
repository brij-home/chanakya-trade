# ==============================================================================
# ChanakyaTrade — Ultra-Fast Background Service Manager (Windows PowerShell)
# ==============================================================================
# Usage:
#   .\scripts\service.ps1 -Action start
#   .\scripts\service.ps1 -Action stop
#   .\scripts\service.ps1 -Action restart
#   .\scripts\service.ps1 -Action status
#   .\scripts\service.ps1 -Action restart -NoFrontend
#   .\scripts\service.ps1 -Action restart -ForceBuildWeb
# ==============================================================================

[CmdletBinding()]
param (
    [ValidateSet("start", "stop", "restart", "status")]
    [string]$Action = "restart",
    [switch]$NoFrontend,
    [switch]$SkipBuildWeb,
    [switch]$ForceBuildWeb,
    [string]$ApiHost = "127.0.0.1",
    [int]$ApiPort = 8765,
    [int]$VitePort = 5173,
    [int]$TimeoutSeconds = 90,
    [switch]$Reload,
    [switch]$Calibrate,
    [switch]$SplitWorker,
    [switch]$Monolith
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
$LogDir = Join-Path $RootDir ".logs"
$PythonExe = if (Test-Path (Join-Path $RootDir ".venv\Scripts\python.exe")) {
    Join-Path $RootDir ".venv\Scripts\python.exe"
} elseif (Test-Path "C:\Users\brije\AppData\Local\Programs\Python\Python313\python.exe") {
    "C:\Users\brije\AppData\Local\Programs\Python\Python313\python.exe"
} else {
    "python.exe"
}
$FrontendDir = Join-Path $RootDir "macos-app"
$PidFile = Join-Path $LogDir "services.json"

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
Remove-Item env:ELECTRON_RUN_AS_NODE -ErrorAction SilentlyContinue

function Stop-ChanakyaServices {
    Write-Host "[*] Stopping existing ChanakyaTrade background services..." -ForegroundColor Cyan
    
    # 1. Fast PID termination from services.json (< 10ms)
    if (Test-Path $PidFile) {
        try {
            $pData = Get-Content -Path $PidFile -Raw | ConvertFrom-Json
            if ($pData.backend_pid) {
                Stop-Process -Id $pData.backend_pid -Force -ErrorAction SilentlyContinue
            }
            if ($pData.worker_pid) {
                Stop-Process -Id $pData.worker_pid -Force -ErrorAction SilentlyContinue
            }
            if ($pData.frontend_pid) {
                Stop-Process -Id $pData.frontend_pid -Force -ErrorAction SilentlyContinue
            }
        } catch {}
        Remove-Item -Path $PidFile -Force -ErrorAction SilentlyContinue
    }

    # 2. Fast port listener termination (< 20ms)
    foreach ($port in @($ApiPort, $VitePort)) {
        try {
            $pids = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique
            foreach ($p in $pids) {
                if ($p -and $p -ne 0 -and $p -ne $PID) {
                    Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
                }
            }
        } catch {}
    }

    # 2b. Stop any detached standalone compute worker processes
    try {
        $workerProcs = Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%engine.worker_runner%'" -ErrorAction SilentlyContinue
        foreach ($wp in $workerProcs) {
            if ($wp.ProcessId -and $wp.ProcessId -ne $PID) {
                Stop-Process -Id $wp.ProcessId -Force -ErrorAction SilentlyContinue
            }
        }
    } catch {}

    # 3. Always run quick_cleanup to safely purge orphaned Electron/node/uvicorn processes
    try {
        & (Join-Path $ScriptDir "quick_cleanup.ps1") | Out-Null
    } catch {}
}

function Get-ServiceStatus {
    Write-Host "`n=== ChanakyaTrade Service Status ===" -ForegroundColor Cyan
    $backendLive = $false
    $frontendLive = $false

    try {
        $bPort = Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
        $hTest = $null
        try { $hTest = Invoke-RestMethod -Uri "http://${ApiHost}:${ApiPort}/health" -TimeoutSec 1 -ErrorAction SilentlyContinue } catch {}
        if ($bPort -or ($hTest -and $hTest.status -eq "alive")) {
            $backendLive = $true
            $owningPid = if ($bPort) { $bPort.OwningProcess } else { "Active" }
            Write-Host " [+] Backend (FastAPI):  RUNNING on http://${ApiHost}:${ApiPort} (PID: $owningPid)" -ForegroundColor Green
            try {
                $prov = Invoke-RestMethod -Uri "http://${ApiHost}:${ApiPort}/api/system/code-provenance" -TimeoutSec 2 -ErrorAction SilentlyContinue
                if ($prov -and $prov.is_stale_in_memory) {
                    Write-Host " [!] STALE BYTECODE:     In-memory code lags disk! $($prov.stale_files_count) file(s) modified after boot." -ForegroundColor Yellow
                    Write-Host "     Action Needed:      Run .\scripts\service.ps1 -Action restart to reload fresh bytecode." -ForegroundColor Yellow
                } elseif ($prov) {
                    Write-Host "     Code Provenance:    FRESH (Commit: $($prov.git_commit), Uptime: $($prov.uptime_seconds)s)" -ForegroundColor DarkGray
                }
                $syncSt = Invoke-RestMethod -Uri "http://${ApiHost}:${ApiPort}/api/maintenance/sync-status" -TimeoutSec 2 -ErrorAction SilentlyContinue
                if ($syncSt -and $syncSt.last_premarket_sync_date) {
                    Write-Host "     Pre-Market Levels:  PRIMED (Session: $($syncSt.last_premarket_sync_date))" -ForegroundColor Green
                } elseif ($syncSt) {
                    Write-Host "     Pre-Market Levels:  AUTO-PRIMING ON-BOOT" -ForegroundColor DarkGray
                }
            } catch {}
        } else {
            Write-Host " [-] Backend (FastAPI):  STOPPED (port $ApiPort not listening)" -ForegroundColor DarkGray
        }
    } catch {
        Write-Host " [-] Backend (FastAPI):  UNKNOWN" -ForegroundColor DarkGray
    }

    try {
        $pInfo = if (Test-Path $PidFile) { Get-Content -Path $PidFile -Raw | ConvertFrom-Json } else { $null }
        $workerMatch = Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%engine.worker_runner%'" -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like "python*" } | Sort-Object WorkingSetSize -Descending | Select-Object -First 1
        $wPid = if ($workerMatch) { $workerMatch.ProcessId } elseif ($pInfo) { $pInfo.worker_pid } else { $null }
        $wAlive = $wPid -and (Get-Process -Id $wPid -ErrorAction SilentlyContinue)
        if ($wAlive) {
            Write-Host " [+] Compute Worker:     RUNNING (CHANAKYA_PROCESS_ROLE=compute, PID: $wPid)" -ForegroundColor Green
        } elseif ($pInfo -and $pInfo.process_role -eq "split") {
            Write-Host " [-] Compute Worker:     STOPPED (expected split PID: $wPid)" -ForegroundColor Yellow
        } else {
            $inlineRole = if ($pInfo -and $pInfo.process_role) { $pInfo.process_role } else { 'all' }
            Write-Host " [i] Compute Worker:     INLINE (CHANAKYA_PROCESS_ROLE=$inlineRole)" -ForegroundColor DarkGray
        }
        $dbTopo = if ($pInfo -and $pInfo.consolidated_dbs -eq $true) { "CONSOLIDATED (oms.db / alerts.db / platform.db)" } else { "LEGACY" }
        Write-Host " [i] SQLite Topology:    $dbTopo" -ForegroundColor DarkGray
    } catch {}

    try {
        $fPort = Get-NetTCPConnection -LocalPort $VitePort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
        $fTest = $null
        # Vite binds IPv4 only; probe 127.0.0.1 first and allow a warm-up margin so a
        # cold Invoke-WebRequest does not report a healthy server as STOPPED.
        foreach ($probeHost in @("127.0.0.1", "localhost")) {
            try {
                $fTest = Invoke-WebRequest -Uri "http://$($probeHost):$VitePort" -UseBasicParsing -TimeoutSec 3 -ErrorAction SilentlyContinue
                if ($fTest) { break }
            } catch {}
        }
        if ($fPort -or ($fTest -and $fTest.StatusCode -lt 500)) {
            $frontendLive = $true
            $fPid = if ($fPort) { $fPort.OwningProcess } else { "Active" }
            Write-Host " [+] Frontend (Vite/UI): RUNNING on http://localhost:$VitePort (PID: $fPid)" -ForegroundColor Green
        } else {
            Write-Host " [-] Frontend (Vite/UI): STOPPED (port $VitePort not listening)" -ForegroundColor DarkGray
        }
    } catch {
        Write-Host " [-] Frontend (Vite/UI): UNKNOWN" -ForegroundColor DarkGray
    }

    Write-Host "====================================`n" -ForegroundColor Cyan
    return ($backendLive -and ($NoFrontend -or $frontendLive))
}

if ($Action -eq "stop") {
    Stop-ChanakyaServices
    Write-Host "[+] All services cleanly stopped." -ForegroundColor Green
    exit 0
}

if ($Action -eq "status") {
    Get-ServiceStatus | Out-Null
    exit 0
}

# --- Action: start or restart ---

Stop-ChanakyaServices

# 0. Optional 90-day Fyers Historical Model Calibration
if ($Calibrate) {
    Write-Host "[*] Executing 90-day institutional Fyers model calibration..." -ForegroundColor Cyan
    & $PythonExe (Join-Path $ScriptDir "calibrate_fyers_historical_models.py")
    Write-Host " [+] Model calibration complete." -ForegroundColor Green
}

# 1. Smart Web static bundle sync: guarantees any UI source changes reflect
if (-not $NoFrontend -and -not $SkipBuildWeb -and (Test-Path "$FrontendDir\package.json")) {
    $staticIndex = Join-Path $RootDir "web\static\index.html"
    $needsBuild = $false
    $buildReason = ""

    if ($ForceBuildWeb) {
        $needsBuild = $true
        $buildReason = "Forced rebuild requested (-ForceBuildWeb)"
    } elseif (-not (Test-Path $staticIndex)) {
        $needsBuild = $true
        $buildReason = "web/static/index.html not found"
    } else {
        # Check if any UI source file is newer than the built static bundle
        $staticTime = (Get-Item $staticIndex).LastWriteTime
        $latestSrc = Get-ChildItem -Path "$FrontendDir\src" -Recurse -File -ErrorAction SilentlyContinue | 
            Sort-Object LastWriteTime -Descending | Select-Object -First 1

        if ($latestSrc -and $latestSrc.LastWriteTime -gt $staticTime) {
            $needsBuild = $true
            $buildReason = "UI source changed ($($latestSrc.Name) updated at $($latestSrc.LastWriteTime.ToString('HH:mm:ss')))"
        }
    }

    if ($needsBuild) {
        Write-Host "[*] UI change detected: $buildReason. Synchronizing web static bundle..." -ForegroundColor Cyan
        Push-Location $FrontendDir
        try {
            & cmd.exe /c "npm.cmd run build:web:fast" | Out-Null
            if ($LASTEXITCODE -ne 0) {
                throw "Fast web build failed with exit code $LASTEXITCODE"
            }
            Write-Host " [+] Web bundle synchronized to web/static/" -ForegroundColor Green
        } catch {
            Write-Error "Fast web build failed: $_"
            exit 1
        } finally {
            Pop-Location
        }
    } else {
        Write-Host " [+] Web static bundle is up-to-date (no UI source changes). Skipping rebuild." -ForegroundColor DarkGray
    }
}

# 2. Launch FastAPI backend completely detached in background (WindowStyle = Hidden)
$backendOut = Join-Path $LogDir "backend.log"
$backendErr = Join-Path $LogDir "backend_err.log"

Write-Host "[*] Launching hidden background FastAPI Sidecar on http://${ApiHost}:${ApiPort} ..." -ForegroundColor Cyan

$startupClass = [wmiclass]"Win32_ProcessStartup"
$startupInfo = $startupClass.CreateInstance()
$startupInfo.ShowWindow = 0  # SW_HIDE (0): zero black console window

$processClass = [wmiclass]"Win32_Process"
$UseSplitWorker = ($SplitWorker -or (-not $Monolith))
$reloadFlag = if ($Reload) { "--reload" } else { "" }
$userProf = [System.Environment]::GetFolderPath('UserProfile')
$UseConsolidatedDbs = "1"
$DotEnvPath = Join-Path $RootDir ".env"
if (Test-Path $DotEnvPath) {
    try {
        $dbFlagLine = Get-Content -Path $DotEnvPath -ErrorAction SilentlyContinue |
            Where-Object { $_ -match '^\s*CHANAKYA_USE_CONSOLIDATED_DBS\s*=' } | Select-Object -Last 1
        if ($dbFlagLine) {
            $UseConsolidatedDbs = ($dbFlagLine -split '=', 2)[1].Trim().Trim('"').Trim("'")
        }
    } catch {}
}
$processRoleEnv = if ($UseSplitWorker) { "control" } else { "all" }
$Gg4ConstituentCtx = if ($env:GG4_CONSTITUENT_CONTEXT) { $env:GG4_CONSTITUENT_CONTEXT } else { "1" }
$backendCmd = "cmd.exe /c `"set USERPROFILE=$userProf&& set TRADING_PLATFORM_DATA=$userProf\.trading_platform&& set CHANAKYA_PROCESS_ROLE=$processRoleEnv&& set CHANAKYA_USE_CONSOLIDATED_DBS=$UseConsolidatedDbs&& set CHANAKYA_ASYNC_TIER2_SCRUTINY=1&& set GG4_CONSTITUENT_CONTEXT=$Gg4ConstituentCtx&& set PYTHONUNBUFFERED=1&& set PYTHONIOENCODING=utf-8&& `"$PythonExe`" -u -m uvicorn web.api:app --host $ApiHost --port $ApiPort $reloadFlag > `"$backendOut`" 2> `"$backendErr`"`""
$bRes = $processClass.Create($backendCmd, $RootDir, $startupInfo)
$backendPid = $bRes.ProcessId

# 3. Wait for FastAPI sidecar to bind port with fast 100ms polling BEFORE launching frontend
Write-Host "[*] Waiting for FastAPI Sidecar to initialize on http://${ApiHost}:${ApiPort} ..." -ForegroundColor Gray
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$backendReady = $false

while ($sw.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
    Start-Sleep -Milliseconds 250
    try {
        $conn = Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($conn) {
            $backendReady = $true
            $backendPid = $conn.OwningProcess
            break
        }
    } catch {}
    try {
        $h = Invoke-RestMethod -Uri "http://${ApiHost}:${ApiPort}/health" -TimeoutSec 1 -ErrorAction SilentlyContinue
        if ($h -and $h.status -eq "alive") {
            $backendReady = $true
            $conn = Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($conn) { $backendPid = $conn.OwningProcess }
            break
        }
    } catch {}
}

if (-not $backendReady) {
    Write-Warning "Backend did not bind to port $ApiPort within $TimeoutSeconds seconds. Check $backendErr"
    exit 1
}

if (-not $backendPid -or -not (Get-Process -Id $backendPid -ErrorAction SilentlyContinue)) {
    $conn = Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { $backendPid = $conn.OwningProcess }
}

Write-Host " [+] FastAPI Sidecar is healthy and listening on http://${ApiHost}:${ApiPort} (PID: $backendPid)" -ForegroundColor Green

# Keep real-time trading sidecar at Normal priority so Windows does not starve WebSocket ping/pong heartbeats.
try {
    if ($backendPid) {
        $pObj = Get-Process -Id $backendPid -ErrorAction SilentlyContinue
        if ($pObj) {
            $pObj.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::Normal
            Write-Host " [+] Process priority calibrated to Normal (Real-time WebSocket & OMS responsiveness)" -ForegroundColor DarkGray
        }
    }
} catch {}

# 4. Launch Standalone Compute Worker (default Control/Compute split unless -Monolith)
$workerPid = $null
if ($UseSplitWorker) {
    $workerOut = Join-Path $LogDir "worker.log"
    $workerErr = Join-Path $LogDir "worker_err.log"
    Write-Host "[*] Launching detached Compute Worker (CHANAKYA_PROCESS_ROLE=compute) ..." -ForegroundColor Cyan
    $workerCmd = "cmd.exe /c `"set USERPROFILE=$userProf&& set TRADING_PLATFORM_DATA=$userProf\.trading_platform&& set CHANAKYA_PROCESS_ROLE=compute&& set CHANAKYA_USE_CONSOLIDATED_DBS=$UseConsolidatedDbs&& set CHANAKYA_ASYNC_TIER2_SCRUTINY=1&& set GG4_CONSTITUENT_CONTEXT=$Gg4ConstituentCtx&& set PYTHONUNBUFFERED=1&& set PYTHONIOENCODING=utf-8&& `"$PythonExe`" -u -m engine.worker_runner > `"$workerOut`" 2> `"$workerErr`"`""
    $wRes = $processClass.Create($workerCmd, $RootDir, $startupInfo)
    $workerPid = $wRes.ProcessId
    Start-Sleep -Milliseconds 500
    try {
        $pyWorker = Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%engine.worker_runner%'" -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like "python*" } | Sort-Object WorkingSetSize -Descending | Select-Object -First 1
        if ($pyWorker) { $workerPid = $pyWorker.ProcessId }
    } catch {}
    if ($workerPid -and (Get-Process -Id $workerPid -ErrorAction SilentlyContinue)) {
        Write-Host " [+] Compute Worker started (PID: $workerPid, logs: $workerOut)" -ForegroundColor Green
    } else {
        Write-Warning "Compute Worker failed to stay running; check $workerErr"
    }
}

# 5. Launch Frontend (if requested)
$frontendPid = $null
if (-not $NoFrontend -and (Test-Path $FrontendDir)) {
    $frontendOut = Join-Path $LogDir "frontend.log"
    $frontendErr = Join-Path $LogDir "frontend_err.log"

    Write-Host "[*] Launching hidden background Vite Dev Server on http://localhost:$VitePort ..." -ForegroundColor Cyan
    Remove-Item env:ELECTRON_RUN_AS_NODE -ErrorAction SilentlyContinue

    $frontendCmd = "cmd.exe /c `"npm.cmd run dev:web > `"$frontendOut`" 2> `"$frontendErr`"`""
    $fRes = $processClass.Create($frontendCmd, $FrontendDir, $startupInfo)
    $frontendPid = $fRes.ProcessId

    $frontendReady = $false
    while ($sw.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
        try {
            $fConn = Get-NetTCPConnection -LocalPort $VitePort -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($fConn) {
                $frontendReady = $true
                if ($fConn.OwningProcess) { $frontendPid = $fConn.OwningProcess }
                break
            }
        } catch {}
        try {
            $fResTest = Invoke-WebRequest -Uri "http://127.0.0.1:$VitePort" -UseBasicParsing -TimeoutSec 1 -ErrorAction SilentlyContinue
            if ($fResTest -and $fResTest.StatusCode -lt 500) {
                $frontendReady = $true
                break
            }
        } catch {}
        Start-Sleep -Milliseconds 100
    }
    if ($frontendReady) {
        Write-Host " [+] Frontend Desktop & Vite are listening on http://localhost:$VitePort (PID: $frontendPid)" -ForegroundColor Green
    } else {
        Write-Host " [*] Frontend is initializing in background (check $LogDir\frontend.log)" -ForegroundColor Yellow
    }
}

# Save PID info
$recordedRole = if ($UseSplitWorker) { "split" } else { "all" }
$pids = @{
    backend_pid = $backendPid
    worker_pid = $workerPid
    process_role = $recordedRole
    consolidated_dbs = ($UseConsolidatedDbs -eq "1")
    frontend_pid = $frontendPid
    started_at = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
}
$pids | ConvertTo-Json | Set-Content -Path $PidFile -Force

Write-Host "`n[SUCCESS] ChanakyaTrade background services restarted in $([math]::Round($sw.Elapsed.TotalSeconds, 2))s!" -ForegroundColor Green
Write-Host "  • Logs: $LogDir\backend.log, $LogDir\frontend.log" -ForegroundColor DarkGray
Write-Host "  • Management: .\scripts\service.ps1 [status | stop | restart]" -ForegroundColor DarkGray

exit 0
