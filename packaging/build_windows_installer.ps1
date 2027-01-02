param(
    [switch]$InstallPyInstaller,
    [switch]$SkipBackend
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DesktopDir = Join-Path $RepoRoot "apps\desktop"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$IconIco = Join-Path $DesktopDir "assets\icon.ico"

# 1. Ensure brand icons exist
if (-not (Test-Path $IconIco)) {
    Write-Host "[1/4] Generating app icons..."
    & $PythonExe (Join-Path $PSScriptRoot "generate_icons.py")
    if ($LASTEXITCODE -ne 0) { throw "Icon generation failed." }
} else {
    Write-Host "[1/4] App icons already exist."
}

# 2. Build frozen Python backend
if (-not $SkipBackend) {
    Write-Host "[2/4] Building frozen Python backend..."
    if ($InstallPyInstaller) {
        & (Join-Path $PSScriptRoot "build_backend.ps1") -InstallPyInstaller
    } else {
        & (Join-Path $PSScriptRoot "build_backend.ps1")
    }
    if ($LASTEXITCODE -ne 0) { throw "Backend build failed." }
} else {
    Write-Host "[2/4] Skipping backend build (-SkipBackend)."
}

# 3. Build Next.js static export
Write-Host "[3/4] Building Next.js static export..."
Push-Location $DesktopDir
try {
    npm run build
    if ($LASTEXITCODE -ne 0) { throw "Next.js build failed." }

    # 4. Package Windows NSIS installer + portable zip
    Write-Host "[4/4] Packaging Windows installer (.exe) and portable (.zip)..."
    npx --yes electron-builder@25 --win --x64 --config electron-builder.yml
    if ($LASTEXITCODE -ne 0) { throw "electron-builder packaging failed." }
} finally {
    Pop-Location
}

Write-Host "Release artifacts written to: $DesktopDir\release"
