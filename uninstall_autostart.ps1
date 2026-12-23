# Stop KunResearch background processes and unregister the scheduled task
$ErrorActionPreference = "Continue"

$TaskName = "KunResearchAssistant"
$ScriptPath = Join-Path $PSScriptRoot "main.py"

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[OK] Removed scheduled task '$TaskName'."
} else {
    Write-Host "[i] Scheduled task '$TaskName' not found."
}

# Kill any lingering python/pythonw running this directory's main.py
$procs = Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -in @("python.exe", "pythonw.exe")) -and ($_.CommandLine -like "*$ScriptPath*")
}
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "[OK] Stopped process PID $($p.ProcessId) ($($p.Name))."
}
if (-not $procs) {
    Write-Host "[i] No running main.py process found for $PSScriptRoot."
}
