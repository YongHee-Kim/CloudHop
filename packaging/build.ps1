<#
.SYNOPSIS
  Build a single-file cloudhop.exe with PyInstaller and sign it.

.EXAMPLE
  .\packaging\build.ps1              # build + sign -> dist\cloudhop.exe
  .\packaging\build.ps1 -NoSign      # build only
  .\packaging\build.ps1 -NoTimestamp # sign without contacting the timestamp server
#>
param(
    [switch]$NoSign,
    [switch]$NoTimestamp,
    # Python to build with. Default: the project's .venv, else python on PATH (CI).
    [string]$Python,
    # Signing certificate thumbprint in Cert:\CurrentUser\My. Default: the one in signing\sign.ps1.
    [string]$Thumbprint
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ($Python) { $python = $Python }
elseif (Test-Path (Join-Path $root ".venv\Scripts\python.exe")) { $python = Join-Path $root ".venv\Scripts\python.exe" }
else { $python = "python" }

& $python -m PyInstaller --version *> $null
if ($LASTEXITCODE -ne 0) { throw "PyInstaller missing. Run: $python -m pip install -e `".[build]`"" }

$tcss = Join-Path $root "src\cloudhop\tui\styles.tcss"

Push-Location $root
try {
    & $python -m PyInstaller `
        --noconfirm --clean --onefile --console `
        --name cloudhop `
        --python-option "X utf8" `
        --paths src `
        --add-data "$tcss;cloudhop\tui" `
        --collect-submodules cloudhop `
        --collect-submodules textual `
        --collect-data textual `
        --collect-submodules rich `
        --distpath dist `
        --workpath build\pyinstaller `
        --specpath build `
        packaging\cloudhop_entry.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)." }

    $exe = Join-Path $root "dist\cloudhop.exe"
    Write-Host "Built $exe"

    if (-not $NoSign) {
        $signScript = Join-Path $root "signing\sign.ps1"
        if (-not (Test-Path $signScript)) {
            throw "signing\sign.ps1 not found. Signing is local-only (the folder is git-ignored); use -NoSign here."
        }
        $signArgs = @{ Path = $exe }
        if ($NoTimestamp) { $signArgs.NoTimestamp = $true }
        if ($Thumbprint) { $signArgs.Thumbprint = $Thumbprint }
        & $signScript @signArgs
    }
}
finally {
    Pop-Location
}
