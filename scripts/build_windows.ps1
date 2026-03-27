param(
    [string]$EnvPrefix = ".conda",
    [switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$specPath = Join-Path $repoRoot "packaging\\tabletop_master.spec"
$installerPath = Join-Path $repoRoot "packaging\\TabletopMaster.iss"
$resolvedEnvPrefix = if ([System.IO.Path]::IsPathRooted($EnvPrefix)) { $EnvPrefix } else { Join-Path $repoRoot $EnvPrefix }

Push-Location $repoRoot
try {
    Write-Host "Building PyInstaller bundle from Conda env at '$resolvedEnvPrefix'..."
    conda run -p $resolvedEnvPrefix pyinstaller --clean $specPath

    if ($SkipInstaller) {
        Write-Host "Skipping installer build."
        exit 0
    }

    $isccCandidates = @(
        "${env:ProgramFiles(x86)}\\Inno Setup 6\\ISCC.exe",
        "${env:ProgramFiles}\\Inno Setup 6\\ISCC.exe"
    )

    $isccPath = $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $isccPath) {
        throw "Inno Setup 6 was not found. Install it or rerun with -SkipInstaller."
    }

    Write-Host "Building installer with Inno Setup..."
    & $isccPath $installerPath
}
finally {
    Pop-Location
}
