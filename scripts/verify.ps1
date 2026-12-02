param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

Push-Location $RepoRoot
try {
    & $Python -m compileall -q prototype
    if ($LASTEXITCODE -ne 0) {
        throw "Python compilation failed."
    }

    & $Python -m unittest discover -s prototype/tests -v
    if ($LASTEXITCODE -ne 0) {
        throw "Prototype tests failed."
    }

    if (Get-Command node -ErrorAction SilentlyContinue) {
        & node --check prototype/web/app.js
        if ($LASTEXITCODE -ne 0) {
            throw "Frontend JavaScript syntax check failed."
        }
    }
    else {
        Write-Warning "Node.js was not found; frontend syntax check was skipped."
    }

    Write-Host "Verification completed."
}
finally {
    Pop-Location
}
