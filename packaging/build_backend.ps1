param(
    [switch]$InstallPyInstaller
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$SpecPath = Join-Path $PSScriptRoot "personal-agent-backend.spec"
$DistDir = Join-Path $PSScriptRoot "dist"
$WorkDir = Join-Path $PSScriptRoot "build"
$TargetDir = Join-Path $RepoRoot "apps\desktop\resources\backend"

if (-not (Test-Path $PythonExe)) {
    throw "Virtualenv Python not found at $PythonExe. Run 'uv sync' first."
}

$HasPyInstaller = (& $PythonExe -c "import importlib.util; print('1' if importlib.util.find_spec('PyInstaller') else '0')").Trim()
if ($HasPyInstaller -ne "1") {
    if ($InstallPyInstaller) {
        Write-Host "Installing PyInstaller into .venv..."
        & $PythonExe -m pip install pyinstaller
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to install PyInstaller."
        }
    } else {
        throw "PyInstaller is not installed in .venv. Re-run with -InstallPyInstaller or run: uv pip install pyinstaller"
    }
}

Write-Host "Building frozen backend (--onedir) with PyInstaller..."
& $PythonExe -m PyInstaller --noconfirm --clean --distpath $DistDir --workpath $WorkDir $SpecPath
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed."
}

$BuiltDir = Join-Path $DistDir "personal-agent"
if (-not (Test-Path (Join-Path $BuiltDir "personal-agent.exe"))) {
    throw "Expected backend executable not found at $BuiltDir\personal-agent.exe"
}

if (Test-Path $TargetDir) {
    Remove-Item -Recurse -Force $TargetDir
}
New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
Copy-Item -Recurse -Force (Join-Path $BuiltDir "*") $TargetDir

$ExePath = Join-Path $TargetDir "personal-agent.exe"
Write-Host "Smoke testing frozen backend: $ExePath --help"
& $ExePath --help | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Frozen backend smoke test failed."
}

Write-Host "Frozen backend ready at $TargetDir"
