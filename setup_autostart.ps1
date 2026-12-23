# Register Windows Scheduled Task to start KunResearch silently with pythonw.exe 45s after logon
$ErrorActionPreference = "Stop"

$TaskName = "KunResearchAssistant"
$WorkDir  = $PSScriptRoot
$PythonW  = Join-Path $WorkDir "venv\Scripts\pythonw.exe"
$Script   = Join-Path $WorkDir "main.py"

if (-not (Test-Path $PythonW)) {
    throw "pythonw.exe not found at $PythonW"
}
if (-not (Test-Path $Script)) {
    throw "main.py not found at $Script"
}

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

$Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$Script`"" -WorkingDirectory $WorkDir

# Delay 45s after user logon so proxy/network settle
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$Trigger.Delay = "PT45S"

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 2)

$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "KunResearch local Windows research and AI news assistant (silent pythonw.exe)" | Out-Null

$UninstallPath = Join-Path $WorkDir "uninstall_autostart.ps1"
Write-Host "[OK] Registered scheduled task '$TaskName' (logon delay 45s, pythonw.exe silent mode)."
Write-Host "Tip: Start immediately with: Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Tip: Stop and remove with:  powershell -ExecutionPolicy Bypass -File `"$UninstallPath`""
