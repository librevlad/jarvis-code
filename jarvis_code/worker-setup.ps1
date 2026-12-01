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
$winget = [bool](Get-Command winget -ErrorAction SilentlyContinue)
function Need($id, $exe, $link) {
    if (Get-Command $exe -ErrorAction SilentlyContinue) { return }
    # winget only for what is missing; Windows 10 LTSC has no winget at all (30.11: the owner's home PC)
    if (-not $winget) { throw "Нет $exe, а winget на этом Windows нет. Поставьте $id вручную ($link) и запустите установщик ещё раз." }
    Say "Ставлю $id…"
    winget install --id $id -e --silent --scope machine --accept-package-agreements --accept-source-agreements | Out-Null
    Refresh-Path
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { throw "Не удалось поставить $id (winget). Поставьте его вручную ($link) и запустите установщик ещё раз." }
}

# 1. What the stack needs: Git (its bash runs OpenCode's shell), Python, Tailscale (the network). OpenCode itself is
#    one ready binary (below): no Node.js.
Need 'Git.Git' 'git' 'https://git-scm.com/download/win'
Need 'Tailscale.Tailscale' 'tailscale' 'https://tailscale.com/download/windows'
function Find-Py { foreach ($cand in @("$env:ProgramFiles\Python313\pythonw.exe", "$env:LOCALAPPDATA\Programs\Python\Python313\pythonw.exe")) { if (Test-Path $cand) { return $cand } }; return $null }
$py = Find-Py
if (-not $py) {
    if (-not $winget) { throw 'Нет Python 3.13, а winget на этом Windows нет. Поставьте Python 3.13 (https://www.python.org/downloads/windows/) и запустите установщик ещё раз.' }
    Say 'Ставлю Python 3.13…'
    winget install --id Python.Python.3.13 -e --silent --scope machine --accept-package-agreements --accept-source-agreements | Out-Null
    $py = Find-Py
    if (-not $py) { throw 'Python 3.13 не нашёлся после установки.' }
}
Done 'Git, Python и Tailscale на месте.'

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

# The installer inside an invitation is the one of the day it was made; the master has the newest. Run that one
# (once: the variable stops a second hop); if it cannot be fetched, this one goes on.
if (-not $env:JARVIS_SETUP_FRESH) {
    try {
        $fresh = (Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/setup" -TimeoutSec 60).Content
        if ($fresh -is [byte[]]) { $fresh = [Text.Encoding]::UTF8.GetString($fresh) }
        if ($fresh -and $fresh.Length -gt 1000) {
            $env:JARVIS_SETUP_FRESH = '1'
            Say 'Беру свежую версию установщика у мастера…'
            Invoke-Expression $fresh
            return
        }
    } catch { Say 'Свежую версию установщика взять не вышло — продолжаю этой.' }
}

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
# OpenCode: the same version as the master's, its ready Windows binary straight from the npm registry (tar is part
# of Windows 10+). Kept at the path the master's code expects: agent\node_modules\@opencode\cli-windows-x64\bin.
$pkg = Get-Content "$root\kit\$ver\agent\package.json" -Raw | ConvertFrom-Json
$ocv = [string]$pkg.dependencies.'@opencode/cli'
$bin = "$root\agent\node_modules\@opencode\cli-windows-x64\bin"
$have = ''
if (Test-Path "$root\agent\opencode.version") { $have = (Get-Content "$root\agent\opencode.version" -Raw).Trim() }
if (-not (Test-Path "$bin\opencode.exe") -or $have -ne $ocv) {
    Say "Скачиваю OpenCode $ocv (около 100 МБ)…"
    $tgz = "$root\agent\opencode.tgz"
    Invoke-WebRequest -UseBasicParsing -Uri "https://registry.npmjs.org/@opencode/cli-windows-x64/-/cli-windows-x64-$ocv.tgz" -OutFile $tgz
    $unpack = "$root\agent\unpack"
    if (Test-Path $unpack) { Remove-Item -Recurse -Force $unpack }
    New-Item -ItemType Directory -Force -Path $unpack, $bin | Out-Null
    tar -xzf $tgz -C $unpack
    Copy-Item "$unpack\package\bin\opencode.exe" "$bin\opencode.exe" -Force
    Remove-Item -Recurse -Force $unpack, $tgz
    Set-Content -Path "$root\agent\opencode.version" -Value $ocv -NoNewline -Encoding ASCII
}
if (-not (Test-Path "$bin\opencode.exe")) { throw 'OpenCode не поставился.' }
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
# the real account from Windows itself: in an SSH session USERDOMAIN is WORKGROUP, a name that maps to nothing
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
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
