# JARVIS Network: installs this computer as a worker of the owner's JARVIS (network.py, worker.py).
# Not run by hand: `jarvis-code network invite <name>` puts this script and the invitation into one .cmd file.
# Windows PowerShell 5.1 compatible. Idempotent: running it again repairs and updates the install.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
function Say($text) { Write-Host "  $text" -ForegroundColor Cyan }
function Done($text) { Write-Host "  $text" -ForegroundColor Green }

$inv = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:JARVIS_INVITE)) | ConvertFrom-Json
$root = 'C:\JARVIS\worker'
Write-Host ''
Write-Host "  JARVIS Network — подключение компьютера «$($inv.name)»" -ForegroundColor White
Write-Host ''

# Windows PowerShell 5.1 writes a BOM with -Encoding UTF8: it breaks the first line of a .cmd and json.load
function Write-NoBom($path, $text) { [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding $false)) }
function Refresh-Path {
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}
function Need($id, $exe) {
    if (Get-Command $exe -ErrorAction SilentlyContinue) { return }
    Say "Ставлю $id…"
    winget install --id $id -e --silent --scope machine --accept-package-agreements --accept-source-agreements | Out-Null
    Refresh-Path
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { throw "Не удалось поставить $id (winget). Поставьте его вручную и запустите установщик ещё раз." }
}

# 1. What the stack needs: Git (and its bash for OpenCode), Python, Node.js (OpenCode), Tailscale (the network).
if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { throw 'Нет winget («Установщик приложений» из Microsoft Store). Поставьте его и запустите установщик ещё раз.' }
Need 'Git.Git' 'git'
Need 'OpenJS.NodeJS.LTS' 'npm'
Need 'Tailscale.Tailscale' 'tailscale'
$py = $null
foreach ($cand in @("$env:ProgramFiles\Python313\pythonw.exe", "$env:LOCALAPPDATA\Programs\Python\Python313\pythonw.exe")) { if (Test-Path $cand) { $py = $cand } }
if (-not $py) {
    Say 'Ставлю Python 3.13…'
    winget install --id Python.Python.3.13 -e --silent --scope machine --accept-package-agreements --accept-source-agreements | Out-Null
    foreach ($cand in @("$env:ProgramFiles\Python313\pythonw.exe", "$env:LOCALAPPDATA\Programs\Python\Python313\pythonw.exe")) { if (Test-Path $cand) { $py = $cand } }
    if (-not $py) { throw 'Python 3.13 не нашёлся после установки.' }
}
Done 'Git, Node.js, Python и Tailscale на месте.'

# 2. The owner's network (Tailscale). With a key in the invitation — without any login; otherwise the browser asks.
$ts = $null
try { $ts = (tailscale status --json 2>$null | Out-String | ConvertFrom-Json) } catch { }
if (-not $ts -or $ts.BackendState -ne 'Running') {
    if ($inv.tailscale_key) {
        Say 'Подключаю к сети владельца (Tailscale)…'
        tailscale up --authkey $inv.tailscale_key --unattended --hostname ($env:COMPUTERNAME.ToLower()) | Out-Null
    } else {
        Say 'Откроется окно входа Tailscale: войдите учётной записью, которую пригласил владелец.'
        tailscale up --unattended | Out-Null
    }
}
$headers = @{ Authorization = "Bearer $($inv.token)" }
$ok = $false
for ($i = 0; $i -lt 30 -and -not $ok; $i++) {
    try { Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/opencode" -TimeoutSec 10 | Out-Null; $ok = $true }
    catch { Start-Sleep -Seconds 4 }
}
if (-not $ok) { throw "Мастер JARVIS $($inv.master) не отвечает. Проверьте, что ноутбук владельца включён и в сети Tailscale, и запустите установщик ещё раз." }
Done 'Мастер JARVIS отвечает.'

# 3. The worker's code from the master (git archive of jarvis_code) and OpenCode for it.
New-Item -ItemType Directory -Force -Path "$root\kit", "$root\agent", "$root\logs", "$root\work" | Out-Null
$zip = "$root\kit\download.zip"
$r = Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/code" -OutFile $zip -PassThru
$ver = [string]$r.Headers['X-JC-Version']
if (-not $ver) { $ver = 'first' }
if (Test-Path "$root\kit\$ver") { Remove-Item -Recurse -Force "$root\kit\$ver" }
Expand-Archive -Path $zip -DestinationPath "$root\kit\$ver" -Force
Remove-Item $zip
Set-Content -Path "$root\kit\current.txt" -Value $ver -NoNewline -Encoding ASCII
Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/opencode" -OutFile "$root\opencode-jarvis-code.json"
if (Test-Path "$root\kit\$ver\opencode-glm.AGENTS.md") { Copy-Item "$root\kit\$ver\opencode-glm.AGENTS.md" "$root\opencode-glm.AGENTS.md" -Force }
Copy-Item "$root\kit\$ver\agent\package.json" "$root\agent\package.json" -Force
Say 'Ставлю OpenCode…'
Push-Location "$root\agent"
& npm install --no-audit --no-fund --loglevel=error | Out-Null
Pop-Location
if (-not (Test-Path "$root\agent\node_modules\@opencode\cli-windows-x64\bin\opencode.exe")) { throw 'OpenCode не поставился (npm install в C:\JARVIS\worker\agent).' }
Done "Код воркера $($ver.Substring(0, [Math]::Min(8, $ver.Length))) и OpenCode на месте."

# 4. The worker's settings and its launcher (hidden window, below-normal priority for its executors).
$cfg = @{ name = $inv.name; masters = @(@{ url = $inv.master; token = $inv.token; worker = $inv.worker }) }
Write-NoBom "$root\worker.json" ($cfg | ConvertTo-Json -Depth 5)
@"
@echo off
set /p V=<"$root\kit\current.txt"
set "PYTHONPATH=$root\kit\%V%"
set "JC_HOME=$root"
set "JC_LOW_PRIORITY=1"
set "PYTHONIOENCODING=utf-8"
"$py" -m jarvis_code.worker
"@ | Set-Content -Path "$root\worker-run.cmd" -Encoding ASCII
"CreateObject(""WScript.Shell"").Run """"""$root\worker-run.cmd"""""", 0, False" | Set-Content -Path "$root\worker-run.vbs" -Encoding ASCII
$me = "$env:USERDOMAIN\$env:USERNAME"
icacls $root /grant "${me}:(OI)(CI)M" /T /Q | Out-Null

# 5. Start at logon and every 10 minutes (one instance); after a reboot it comes back by itself.
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "`"$root\worker-run.vbs`""
$logon = New-ScheduledTaskTrigger -AtLogOn -User $me
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
if (Get-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker' -ErrorAction SilentlyContinue) {
    Set-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker' -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal | Out-Null
} else {
    Register-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker' -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal -Description 'JARVIS Network worker' | Out-Null
}

# 6. One click to pause and to resume: a shortcut on the desktop.
Write-NoBom "$root\pause-toggle.cmd" @"
@echo off
chcp 65001 >nul
if exist "$root\PAUSE" (
  del "$root\PAUSE"
  echo JARVIS: работа продолжается.
) else (
  type nul > "$root\PAUSE"
  echo JARVIS: пауза. Новые задачи этот компьютер не берёт.
)
timeout /t 3 >nul
"@
$desk = [Environment]::GetFolderPath('Desktop')
$lnk = (New-Object -ComObject WScript.Shell).CreateShortcut("$desk\JARVIS — пауза или работа.lnk")
$lnk.TargetPath = "$root\pause-toggle.cmd"
$lnk.WorkingDirectory = $root
$lnk.Save()

Start-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker'
Write-Host ''
Done "Готово: этот компьютер в сети JARVIS как «$($inv.worker)» и уже ждёт задачи."
Done 'Пауза и продолжение — ярлык «JARVIS — пауза или работа» на рабочем столе.'
Write-Host ''
