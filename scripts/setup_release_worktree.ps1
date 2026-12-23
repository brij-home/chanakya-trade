<#
.SYNOPSIS
    Provision a clean detached release git worktree for ChanakyaTrade live hours.

.DESCRIPTION
    Separates live runtime bytecode (08:45-15:50 IST) from active AI/dev editing
    so `CODE_STALE` never fires mid-session. Dry-run by default; pass -Execute to create.

.PARAMETER TargetDir
    Path to the clean release worktree (default: sibling `chanakya-trade-live`).

.PARAMETER Ref
    Git commit, tag, or branch to check out detached (default: HEAD).

.PARAMETER Execute
    Actually create the git worktree (when omitted, previews commands only).
#>
[CmdletBinding()]
param(
    [string]$TargetDir = "",
    [string]$Ref = "HEAD",
    [switch]$Execute
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $TargetDir) {
    $ParentDir = Split-Path -Parent $RepoRoot
    $TargetDir = Join-Path $ParentDir "chanakya-trade-live"
}

$ResolvedRef = (git -C $RepoRoot rev-parse --short $Ref).Trim()
if ($LASTEXITCODE -ne 0 -or -not $ResolvedRef) {
    throw "Could not resolve git ref: $Ref"
}

Write-Host "Repo Root : $RepoRoot" -ForegroundColor Cyan
Write-Host "Release Dir: $TargetDir" -ForegroundColor Cyan
Write-Host "Pinned Ref : $Ref ($ResolvedRef)" -ForegroundColor Cyan

if (Test-Path $TargetDir) {
    throw "Target directory already exists: $TargetDir (remove or pick another -TargetDir)."
}

if (-not $Execute) {
    Write-Host "`n[DRY-RUN] Would run:" -ForegroundColor Yellow
    Write-Host "  git -C `"$RepoRoot`" worktree add --detach `"$TargetDir`" $ResolvedRef"
    Write-Host "`n[DRY-RUN] After creating, share the same .venv or bootstrap, then run:"
    Write-Host "  powershell -ExecutionPolicy Bypass -File `"$TargetDir\scripts\service.ps1`" -Action restart"
    Write-Host "Re-run with -Execute once the target commit is clean and CI-green." -ForegroundColor Green
    exit 0
}

git -C $RepoRoot worktree add --detach $TargetDir $ResolvedRef
if ($LASTEXITCODE -ne 0) {
    throw "git worktree add failed ($LASTEXITCODE)"
}

Write-Host "`n[SUCCESS] Clean release worktree created at $TargetDir @ $ResolvedRef" -ForegroundColor Green
Write-Host "Next: run service.ps1 ONLY from $TargetDir during 08:45-15:50 IST; edit only in $RepoRoot."
exit 0
