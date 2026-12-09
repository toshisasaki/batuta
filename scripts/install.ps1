param(
    [ValidateSet("", "postgres", "all", "dev")]
    [string]$Extras = ""
)

$ErrorActionPreference = "Stop"
if ($PSVersionTable.PSVersion.Major -ge 7 -and $PSVersionTable.PSVersion.Minor -ge 4) {
    $PSNativeCommandUseErrorActionPreference = $true
}

function Invoke-Checked {
    param([scriptblock]$Command, [string]$Label)
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed ($Label) with exit code $LASTEXITCODE"
    }
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ExtraSpec = if ($Extras -eq "dev") { "[dev,postgres]" } elseif ($Extras) { "[$Extras]" } else { "" }
$Target = "$RepoRoot$ExtraSpec"

Write-Host "==> Installing Batuta from $Target..." -ForegroundColor Cyan

if ($Extras -ne "dev" -and (Get-Command uv -ErrorAction SilentlyContinue)) {
    Invoke-Checked { uv tool install --force $Target } "uv tool install"
    $BinHint = "batuta"
} elseif ($Extras -ne "dev" -and (Get-Command pipx -ErrorAction SilentlyContinue)) {
    Invoke-Checked { pipx install --force $Target } "pipx install"
    $BinHint = "batuta"
} else {
    Invoke-Checked { python -c "import sys; assert sys.version_info >= (3, 11), 'Python >=3.11 required'" } "python version check"
    $VenvDir = Join-Path $RepoRoot ".venv"
    if (-not (Test-Path $VenvDir)) {
        Invoke-Checked { python -m venv $VenvDir } "python -m venv"
    }
    $PipBin = Join-Path $VenvDir "Scripts\pip.exe"
    if ($Extras -eq "dev") {
        Invoke-Checked { & $PipBin install -e $Target } "pip install -e"
    } else {
        Invoke-Checked { & $PipBin install $Target } "pip install"
    }
    $BinHint = Join-Path $VenvDir "Scripts\batuta.exe"
}

Write-Host ""
Write-Host "Batuta installed successfully!" -ForegroundColor Green
Write-Host "Next steps:"
Write-Host "  1. $BinHint setup                          # Guided interactive setup"
Write-Host "  2. $BinHint doctor                         # Verify environment readiness"
Write-Host "  3. $BinHint serve --with-worker --open     # Launch dashboard + worker"
