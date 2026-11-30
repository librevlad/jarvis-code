# JARVIS Code autopilot: every 10 minutes and at logon (jarvis_code/autopilot.py, control.py).
# Run: powershell -NoProfile -ExecutionPolicy Bypass -File C:/work/local-ai/jarvis_code/install-autopilot.ps1
# Like the ICG duty: runs while the owner is logged in (S4U/Password principals need admin rights here).
# A run may take hours: no time limit; a new start is skipped while the previous one is still working.
$ErrorActionPreference = 'Stop'
$taskPath = '\local-ai\'
$name = 'jarvis-code-autopilot'
$pyw = 'C:\work\local-ai\swarm\.venv\Scripts\pythonw.exe'
$root = 'C:\work\local-ai'
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable `
    -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $pyw -Argument '-m jarvis_code.autopilot' -WorkingDirectory $root
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
if (Get-ScheduledTask -TaskPath $taskPath -TaskName $name -ErrorAction SilentlyContinue) {
    Set-ScheduledTask -TaskPath $taskPath -TaskName $name -Action $action -Trigger @($every, $logon) -Principal $principal -Settings $settings | Out-Null
} else {
    Register-ScheduledTask -TaskPath $taskPath -TaskName $name -Action $action -Trigger @($every, $logon) -Principal $principal -Settings $settings -Description 'JARVIS Code: autonomous queue, control loop and self-development' | Out-Null
}
Get-ScheduledTask -TaskPath $taskPath -TaskName $name | Select-Object TaskName, State | Format-Table -AutoSize
