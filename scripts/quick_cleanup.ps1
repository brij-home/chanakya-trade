# quick_cleanup.ps1 - Automated Cleanup & Recovery for Antigravity IDE & AI Agents
# Safely purges orphaned background processes, stale socket locks, and temp caches.

Write-Host "=======================================================" -ForegroundColor Cyan
Write-Host "   Antigravity IDE & AI Agent Quick Environment Cleanup" -ForegroundColor Cyan
Write-Host "=======================================================" -ForegroundColor Cyan

$currentPid = $PID
$killedCount = 0

# 1. Immediately release stale local socket bindings & locks on ports 8765 and 5173 (< 30ms)
try {
    $ports = @(8765, 5173)
    foreach ($targetPort in $ports) {
        $portProcs = Get-NetTCPConnection -LocalPort $targetPort -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique
        foreach ($p in $portProcs) {
            if ($p -and $p -ne 0 -and $p -ne $currentPid) {
                & taskkill.exe /PID $p /T /F 2>$null | Out-Null
                Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
                Write-Host " [+] Released stuck port $targetPort listener (PID $p)" -ForegroundColor Yellow
            }
        }
    }
} catch {
    # Non-admin or no active listener
}

# 2. Terminate orphaned headless Python/pytest/uvicorn and Electron/Vite worker processes using WQL filter (0.18s vs 31s)
try {
    $targetNames = @('python.exe', 'node.exe', 'electron.exe', 'cmd.exe')
    $zombieProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.Name -in $targetNames } | 
        Where-Object { 
            $_.ProcessId -ne $currentPid -and 
            ($_.CommandLine -notmatch "jedi|pylance|language-server|pylsp|debugpy|ms-python|antigravity-ide|service\.py|service\.ps1") -and (
                (($_.Name -match "python|pytest|uvicorn|electron") -and
                 ($_.CommandLine -match "chanakya-trade" -or $_.CommandLine -match "pytest" -or $_.CommandLine -match "uvicorn" -or $_.CommandLine -match "validate_all" -or $_.CommandLine -match "exec\(eval")) -or
                (($_.Name -match "node|electron") -and ($_.CommandLine -match "electron-vite|macos-app")) -or
                (($_.Name -match "cmd\.exe") -and ($_.CommandLine -match "uvicorn" -or $_.CommandLine -match "dev:renderer" -or $_.CommandLine -match "dev:web" -or $_.CommandLine -match "macos-app"))
            )
        }

    foreach ($proc in $zombieProcs) {
        try {
            & taskkill.exe /PID $proc.ProcessId /T /F 2>$null | Out-Null
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
            Write-Host " [+] Terminated orphaned background process: $($proc.Name) (PID $($proc.ProcessId))" -ForegroundColor Yellow
            $killedCount++
        } catch {
            # Silently ignore protected processes
        }
    }

    # 2b. Only terminate genuinely orphaned language-server/jedi processes whose parent IDE process exited.
    # Never kill live IDE-owned language servers based on cumulative KernelModeTime+UserModeTime!
    $orphanedLsProcs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.ProcessId -ne $currentPid -and
            ($_.CommandLine -match "jedi|language-server") -and
            $_.ParentProcessId -and
            -not (Get-Process -Id $_.ParentProcessId -ErrorAction SilentlyContinue)
        }
    foreach ($proc in $orphanedLsProcs) {
        try {
            & taskkill.exe /PID $proc.ProcessId /T /F 2>$null | Out-Null
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
            Write-Host " [+] Purged orphaned language-server process: PID $($proc.ProcessId) (dead parent PID $($proc.ParentProcessId))" -ForegroundColor Yellow
            $killedCount++
        } catch {}
    }
} catch {
    # Fallback to Get-Process if CIM unavailable
}

if ($killedCount -eq 0) {
    Write-Host " [v] No orphaned Python/uvicorn/Electron/Vite processes found." -ForegroundColor Green
} else {
    Write-Host " [v] Successfully purged $killedCount orphaned worker process(es)." -ForegroundColor Green
}

# 3. Clean temporary pytest and analysis caches
$cachePaths = @(
    "$PSScriptRoot\..\.pytest_cache",
    "$PSScriptRoot\..\.pytest_trading_platform"
)

foreach ($path in $cachePaths) {
    if (Test-Path $path) {
        try {
            Remove-Item -Path $path -Recurse -Force -ErrorAction SilentlyContinue
            Write-Host " [+] Cleaned cache directory: $(Split-Path $path -Leaf)" -ForegroundColor DarkGray
        } catch {
            # In-use files will skip gracefully
        }
    }
}

Write-Host "=======================================================" -ForegroundColor Cyan
Write-Host " [v] Environment cleanup complete!" -ForegroundColor Green
Write-Host " Tip: Press [Ctrl+Alt+R] (or Ctrl+Shift+P -> 'Developer: Restart Extension Host') to reset AI chat connection." -ForegroundColor Cyan
Write-Host "=======================================================" -ForegroundColor Cyan
