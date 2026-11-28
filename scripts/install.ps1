param(
    [ValidateSet("", "postgres", "all", "dev")]
    [string]$Extras = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ExtraSpec = if ($Extras -eq "dev") { "[dev,postgres]" } elseif ($Extras) { "[$Extras]" } else { "" }
$Target = "$RepoRoot$ExtraSpec"

Write-Host "==> Installing Batuta from $Target..." -ForegroundColor Cyan

if ($Extras -ne "dev" -and (Get-Command uv -ErrorAction SilentlyContinue)) {
    uv tool install --force $Target
    $BinHint = "batuta"
} elseif ($Extras -ne "dev" -and (Get-Command pipx -ErrorAction SilentlyContinue)) {
    pipx install --force $Target
    $BinHint = "batuta"
} else {
    $VenvDir = Join-Path $RepoRoot ".venv"
    if (-not (Test-Path $VenvDir)) {
        python -m venv $VenvDir
    }
    $PipBin = Join-Path $VenvDir "Scripts\pip.exe"
    & $PipBin install --upgrade pip | Out-Null
    if ($Extras -eq "dev") {
        & $PipBin install -e $Target
    } else {
        & $PipBin install $Target
    }
    $BinHint = Join-Path $VenvDir "Scripts\batuta.exe"
}

Write-Host ""
Write-Host "Batuta installed successfully!" -ForegroundColor Green
Write-Host "Next steps:"
Write-Host "  1. $BinHint setup                          # Guided interactive setup"
Write-Host "  2. $BinHint doctor                         # Verify environment readiness"
Write-Host "  3. $BinHint serve --with-worker --open     # Launch dashboard + worker"
