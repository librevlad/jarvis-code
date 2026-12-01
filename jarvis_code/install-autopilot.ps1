# JARVIS Code autopilot: every 10 minutes and at logon (jarvis_code/autopilot.py, control.py).
# Run: powershell -NoProfile -ExecutionPolicy Bypass -File C:/work/jc-stable/jarvis_code/install-autopilot.ps1
# The single line of JARVIS Code is jc-self (owner, 1.12.2026); the autopilot runs from its stable copy
# ($stable, moved forward by the autopilot itself) with the environment of $homeDir (OpenCode, router, keys,
# the profile) — a hidden launcher sets both.
# Like the ICG duty: runs while the owner is logged in (S4U/Password principals need admin rights here).
# A tick may take long: no time limit; a new start is skipped while the previous one is still working.
$ErrorActionPreference = 'Stop'
$taskPath = '\local-ai\'
$name = 'jarvis-code-autopilot'
$stable = 'C:\work\jc-stable'
$homeDir = 'C:\work\local-ai'
$pyw = "$homeDir\swarm\.venv\Scripts\pythonw.exe"
$prof = "$homeDir\agent-data\jarvis-code"
$utf8 = New-Object Text.UTF8Encoding $false
[IO.File]::WriteAllText("$prof\autopilot-run.cmd", @"
@echo off
set "PYTHONPATH=$stable"
set "JC_HOME=$homeDir"
set "PYTHONIOENCODING=utf-8"
cd /d "$stable"
"$pyw" -m jarvis_code.autopilot
"@, $utf8)
[IO.File]::WriteAllText("$prof\autopilot-run.vbs", "CreateObject(""WScript.Shell"").Run """"""$prof\autopilot-run.cmd"""""", 0, True", $utf8)
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable `
    -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "`"$prof\autopilot-run.vbs`"" -WorkingDirectory $stable
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
if (Get-ScheduledTask -TaskPath $taskPath -TaskName $name -ErrorAction SilentlyContinue) {
    Set-ScheduledTask -TaskPath $taskPath -TaskName $name -Action $action -Trigger @($every, $logon) -Principal $principal -Settings $settings | Out-Null
} else {
    Register-ScheduledTask -TaskPath $taskPath -TaskName $name -Action $action -Trigger @($every, $logon) -Principal $principal -Settings $settings -Description 'JARVIS Code: autonomous queue, control loop and self-development' | Out-Null
}
Get-ScheduledTask -TaskPath $taskPath -TaskName $name | Select-Object TaskName, State | Format-Table -AutoSize
