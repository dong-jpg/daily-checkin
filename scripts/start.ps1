[CmdletBinding()]
param(
    [ValidateRange(1024, 65535)]
    [int]$Port = 8769,
    [string]$DataDir = "",
    [switch]$NoBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
if ($env:OS -ne "Windows_NT") { throw "This launcher is for Windows only." }

$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$PythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
if ([string]::IsNullOrWhiteSpace($DataDir)) {
    if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) { throw "LOCALAPPDATA is unavailable; pass -DataDir." }
    $DataDir = Join-Path $env:LOCALAPPDATA "DailyCheckin"
}
$DataDir = [System.IO.Path]::GetFullPath($DataDir)
if ($DataDir -match '["\r\n]') { throw "DataDir contains invalid characters." }
$BaseUrl = "http://127.0.0.1:$Port"

function Open-Dashboard {
    if (-not $NoBrowser) {
        Start-Process -FilePath "$BaseUrl/" -WindowStyle Normal
    }
}

function Test-DailyCheckin {
    try {
        $Health = Invoke-RestMethod -Uri "$BaseUrl/health" -Method Get -TimeoutSec 2 -MaximumRedirection 0
        if ($Health.status -ne "ok") { return $false }
        # A generic HTTP 200, or another app's /health, is not our service.
        $Session = Invoke-RestMethod -Uri "$BaseUrl/api/session" -Method Get -TimeoutSec 2 -MaximumRedirection 0
        return ($Session.csrf_token -is [string] -and $Session.csrf_token.Length -ge 20 -and
            $Session.solver.solverq_configured -is [bool] -and
            $Session.solver.pigeon_configured -is [bool])
    } catch {
        return $false
    }
}

function Test-PortOpen {
    $Client = [System.Net.Sockets.TcpClient]::new()
    try {
        $Connect = $Client.ConnectAsync("127.0.0.1", $Port)
        return ($Connect.Wait(750) -and $Client.Connected)
    } catch {
        return $false
    } finally {
        $Client.Dispose()
    }
}

$Gate = [System.Threading.Mutex]::new($false, "Local\DailyCheckin.Launch.$Port")
$OwnsGate = $false
try {
    try { $OwnsGate = $Gate.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $OwnsGate = $true }
    if (-not $OwnsGate) {
        Write-Output "Another DailyCheckin launcher is starting this port. No second process was created."
        return
    }
    if (Test-DailyCheckin) {
        Write-Output "DailyCheckin is already available: $BaseUrl"
        Write-Output "No new process was created. The existing service's data directory was not changed."
        Open-Dashboard
        return
    }
    if (Test-PortOpen) {
        throw "Port $Port is occupied but DailyCheckin could not be verified. No process was started or stopped."
    }
    if (-not (Test-Path -LiteralPath $PythonW -PathType Leaf)) {
        throw "Missing .venv\Scripts\pythonw.exe. Install the project and Playwright first; see README.md."
    }
    # Start-Process joins arguments on Windows; double trailing backslashes inside quotes.
    $QuotedDataDir = '"' + ($DataDir -replace '(\\+)$', '$1$1') + '"'
    $Arguments = @("-m", "daily_checkin", "--data-dir", $QuotedDataDir, "serve", "--port", "$Port")
    $Child = Start-Process -FilePath $PythonW -ArgumentList $Arguments -WorkingDirectory $RepoRoot -WindowStyle Hidden -PassThru
    $Deadline = [DateTime]::UtcNow.AddSeconds(30)
    while ([DateTime]::UtcNow -lt $Deadline) {
        if (Test-DailyCheckin) {
            Write-Output "DailyCheckin is ready: $BaseUrl"
            Write-Output "PID: $($Child.Id). No login, check-in, or scheduled task was started."
            Open-Dashboard
            return
        }
        $Child.Refresh()
        if ($Child.HasExited) {
            throw "The service exited. Run .venv\Scripts\python.exe -m daily_checkin serve in a terminal to diagnose."
        }
        Start-Sleep -Milliseconds 500
    }
    throw "The service did not become ready in time (PID $($Child.Id)). It was not killed; inspect it before trying again."
} finally {
    if ($OwnsGate) { $Gate.ReleaseMutex() }
    $Gate.Dispose()
}
