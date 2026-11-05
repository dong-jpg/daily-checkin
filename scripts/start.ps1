param(
    [int]$Port = 8771,
    [ValidateSet('msedge', 'chrome')][string]$Browser = 'msedge'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Project environment missing. Follow README.md to install first.'
}
Push-Location -LiteralPath $root
try {
    & $python -m linuxdo_reader serve --port $Port --browser $Browser
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
