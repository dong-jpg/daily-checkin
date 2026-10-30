[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [ValidatePattern('^(?:[01]\d|2[0-3]):[0-5]\d$')]
    [string]$DailyAt = "10:05",
    [string]$DataDir = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
if ($env:OS -ne "Windows_NT") { throw "Windows Task Scheduler is required." }

$TaskName = "DailyCheckin.Local.Daily"
$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$PythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path -LiteralPath $PythonW -PathType Leaf)) {
    throw "Missing .venv\Scripts\pythonw.exe. Install and validate the app before enabling the schedule."
}
if ([string]::IsNullOrWhiteSpace($DataDir)) {
    if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) { throw "LOCALAPPDATA is unavailable; pass -DataDir." }
    $DataDir = Join-Path $env:LOCALAPPDATA "DailyCheckin"
}
$DataDir = [System.IO.Path]::GetFullPath($DataDir)
if ($DataDir -match '["\r\n]') { throw "DataDir contains invalid characters." }
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$QuotedDataDir = '"' + ($DataDir -replace '(\\+)$', '$1$1') + '"'
$Arguments = "-m daily_checkin --data-dir $QuotedDataDir run --execute"
$At = [DateTime]::Today.Add([TimeSpan]::ParseExact($DailyAt, 'hh\:mm', [Globalization.CultureInfo]::InvariantCulture))

Write-Warning "Opt-in: this task will request ACTUAL check-ins for enabled sites, daily and at logon."
if ($PSCmdlet.ShouldProcess("$TaskName ($CurrentUser)", "Register actual daily check-ins at $DailyAt and at logon")) {
    $Action = New-ScheduledTaskAction -Execute $PythonW -Argument $Arguments -WorkingDirectory $RepoRoot
    $Triggers = @(
        New-ScheduledTaskTrigger -Daily -At $At
        New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
    )
    $Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited
    $Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName $TaskName -TaskPath "\" -Action $Action -Trigger $Triggers -Principal $Principal -Settings $Settings -Description "DailyCheckin: local daily receipt-verified check-ins; user opt-in." -Force | Out-Null
    Write-Output "Installed $TaskName at $DailyAt (Windows local time), plus current-user logon."
    Write-Output "Data directory: $DataDir"
    Write-Output "It has not been started by this script. Keep this user logged in; no password is stored."
}
