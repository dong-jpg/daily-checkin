[CmdletBinding(SupportsShouldProcess = $true)]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
if ($env:OS -ne "Windows_NT") { throw "Windows Task Scheduler is required." }

$TaskName = "DailyCheckin.Local.Daily"
$Existing = Get-ScheduledTask -TaskName $TaskName -TaskPath "\" -ErrorAction SilentlyContinue
if ($null -eq $Existing) {
    Write-Output "DailyCheckin's scheduled task is not installed. Nothing was changed."
    return
}
if ($PSCmdlet.ShouldProcess($TaskName, "Remove only the DailyCheckin scheduled task")) {
    Unregister-ScheduledTask -TaskName $TaskName -TaskPath "\" -Confirm:$false
    Write-Output "Removed $TaskName. No other task, browser profile, or local data was removed."
    Write-Output "An already running operation or dashboard process is not stopped by this script."
}
