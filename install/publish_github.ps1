param(
    [string]$RepoName = "quota-handoff-guard",
    [ValidateSet("public", "private")]
    [string]$Visibility = "public",
    [string]$Description = "Auto-pause & structured handoff report plugin when agent 5h quota <= 10% or weekly quota < 5% (Antigravity, Codex, Claude Code)."
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
        Write-Error "GitHub CLI (gh) not found. Install from https://cli.github.com/ first."
    }

    & gh auth status *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host ""
        Write-Host "GitHub CLI is not authenticated yet." -ForegroundColor Yellow
        Write-Host "Please run the following command first, then re-run this script:" -ForegroundColor Cyan
        Write-Host "  gh auth login" -ForegroundColor Green
        Write-Host ""
        exit 1
    }

    $remotes = @(& git remote)
    if ($remotes -contains "origin") {
        $existingOrigin = (& git remote get-url origin)
        Write-Host "Remote 'origin' already set to $existingOrigin. Pushing..." -ForegroundColor Cyan
        & git push -u origin HEAD
        exit $LASTEXITCODE
    }

    Write-Host "Creating GitHub repository '$RepoName' ($Visibility) and pushing..." -ForegroundColor Cyan
    & gh repo create $RepoName "--$Visibility" --description $Description --source . --remote origin --push
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
    Write-Host "Published successfully!" -ForegroundColor Green
}
finally {
    Pop-Location
}
