<#
.SYNOPSIS
  Start the AI service in bearer mode with a masked token prompt (design doc 13.2.3).

.DESCRIPTION
  Order: masked input -> format check -> inject into this process environment ->
  run child "python -m app.main" -> wait -> finally remove the token entry.
  - Does NOT generate, store, or pass the token on the command line.
  - Does NOT pick AI_PROVIDER automatically: -Provider is mandatory.
  - Cancel / empty / invalid format => the server is not started.
  - Other required settings are left to the server's own startup validation;
    the server exit code is returned.
  Kept ASCII-only so Windows PowerShell 5.1 reads it without a BOM.

.EXAMPLE
  .\scripts\start-ai.ps1 -Provider mock
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('mock', 'gemini')]
    [string]$Provider
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$python = if (Test-Path $venvPython) { $venvPython } else { 'python' }

$prevProvider = $env:AI_PROVIDER
$prevAuthMode = $env:AI_AUTH_MODE
$secure = $null
$plain = $null
$exitCode = 1

try {
    $secure = Read-Host 'AI server token' -AsSecureString
    if ($null -eq $secure -or $secure.Length -eq 0) {
        Write-Host 'Token input empty or cancelled. Server not started.'
        exit 1
    }
    $plain = [System.Net.NetworkCredential]::new('', $secure).Password
    # Full match, length 43, no trimming or correction (\z = true end of string)
    if ($plain.Length -ne 43 -or -not ($plain -cmatch '^[A-Za-z0-9_-]{43}\z')) {
        Write-Host 'Token format invalid (expected 43 chars of [A-Za-z0-9_-]). Server not started.'
        exit 1
    }

    $env:AI_SERVER_AUTH_TOKEN = $plain
    $env:AI_AUTH_MODE = 'bearer'
    $env:AI_PROVIDER = $Provider
    $plain = $null

    Push-Location $projectRoot
    try {
        & $python -m app.main
        $exitCode = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
}
finally {
    Remove-Item Env:AI_SERVER_AUTH_TOKEN -ErrorAction SilentlyContinue
    if ($null -eq $prevAuthMode) { Remove-Item Env:AI_AUTH_MODE -ErrorAction SilentlyContinue } else { $env:AI_AUTH_MODE = $prevAuthMode }
    if ($null -eq $prevProvider) { Remove-Item Env:AI_PROVIDER -ErrorAction SilentlyContinue } else { $env:AI_PROVIDER = $prevProvider }
    if ($null -ne $secure) { $secure.Dispose() }
    Remove-Variable secure, plain -ErrorAction SilentlyContinue
}
exit $exitCode
