param(
    [string]$Python = "python",
    [int]$Port = 8000,
    [double]$StepDelay = 0.35,
    [switch]$OpenBrowser
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Url = "http://127.0.0.1:$Port"

Push-Location $RepoRoot
try {
    if ($OpenBrowser) {
        Start-Job -ScriptBlock {
            param($TargetUrl)
            Start-Sleep -Seconds 1
            Start-Process $TargetUrl
        } -ArgumentList $Url | Out-Null
    }

    & $Python -m prototype.wf_observe.server --host 127.0.0.1 --port $Port --step-delay $StepDelay
    if ($LASTEXITCODE -ne 0) {
        throw "WF Observatory server exited with code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
