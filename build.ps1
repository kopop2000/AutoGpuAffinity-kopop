$ErrorActionPreference = "Stop"
$repoRoot = $PSScriptRoot
$buildRoot = Join-Path $repoRoot "build"
$distRoot = Join-Path $buildRoot "pyinstaller-dist"
$workRoot = Join-Path $buildRoot "pyinstaller-work"
$packageRoot = Join-Path $buildRoot "AutoGpuAffinity"
$entryPoint = Join-Path $repoRoot "AutoGpuAffinity\main.py"

Push-Location $repoRoot
try {
    if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
        throw "Python was not found on PATH."
    }
    if (-not (Test-Path $entryPoint)) {
        throw "Application entry point not found: $entryPoint"
    }

    if (Test-Path $buildRoot) {
        Remove-Item -LiteralPath $buildRoot -Recurse -Force
    }
    New-Item -ItemType Directory -Path $distRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $workRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $packageRoot -Force | Out-Null

    & python -m PyInstaller --noconfirm --clean --onefile --name AutoGpuAffinity `
        --paths (Join-Path $repoRoot "AutoGpuAffinity") `
        --distpath $distRoot --workpath $workRoot --specpath $buildRoot `
        --hidden-import=win32com.client --hidden-import=pythoncom --hidden-import=pywintypes `
        $entryPoint

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE."
    }

    $exePath = Join-Path $distRoot "AutoGpuAffinity.exe"
    if (-not (Test-Path $exePath)) {
        throw "PyInstaller did not produce AutoGpuAffinity.exe."
    }

    Copy-Item -LiteralPath $exePath -Destination $packageRoot
    Copy-Item -LiteralPath (Join-Path $repoRoot "AutoGpuAffinity\bin") -Destination $packageRoot -Recurse
    Copy-Item -LiteralPath (Join-Path $repoRoot "AutoGpuAffinity\config.ini") -Destination $packageRoot
    Copy-Item -LiteralPath (Join-Path $repoRoot "LICENSE") -Destination $packageRoot
    Copy-Item -LiteralPath (Join-Path $repoRoot "README.md") -Destination $packageRoot

    Write-Host "Build completed: $packageRoot"
    Write-Host "Executable: $(Join-Path $packageRoot 'AutoGpuAffinity.exe')"
}
finally {
    Pop-Location
}
