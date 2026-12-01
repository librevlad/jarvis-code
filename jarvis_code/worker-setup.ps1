# JARVIS Code on this computer: its own JARVIS Code and, with an invitation, a worker of the owner's JARVIS Network
# (network.py, worker.py). Two ways in, one script:
# - without an invitation (install.ps1 from GitHub, JARVIS_STANDALONE = owner/repo): the code of the repository's
#   main branch, the OpenCode config from its template (worker.standalone_base); no Tailscale, no network;
# - with one: `jarvis-code network invite <name>` puts this script and the invitation into one .cmd file, and into
#   one PowerShell line (network.oneliner -> worker-bootstrap.ps1 -> the master's fresh copy of this script).
# Owner, 1.12.2026: «У [коллеги] должен появиться собственный полноценный JARVIS Code, а не только воркер моей сети…
# От [коллеги] требуется только запустить команду, пройти необходимые авторизации и подтвердить участие в сети.»
# Windows PowerShell 5.1 compatible, runs elevated. Idempotent: running it again repairs and updates the install.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
function Say($text) { Write-Host "  $text" -ForegroundColor Cyan }
function Done($text) { Write-Host "  $text" -ForegroundColor Green }

$repo = $env:JARVIS_STANDALONE
$standalone = [bool]$repo -and -not $env:JARVIS_INVITE
if ($standalone) { $inv = [pscustomobject]@{ name = $env:COMPUTERNAME } }
else { $inv = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:JARVIS_INVITE)) | ConvertFrom-Json }
# JARVIS_ROOT and JARVIS_TEST: a trial install next to a real one (no scheduler task, PATH, shortcuts, pip, logins)
$root = if ($env:JARVIS_ROOT) { $env:JARVIS_ROOT } else { 'C:\JARVIS\worker' }
$test = [bool]$env:JARVIS_TEST
$first = -not (Test-Path "$root\worker.json")
$networked = -not $standalone -or (Test-Path "$root\worker.json")   # an invited install keeps its worker
$interactive = [Environment]::UserInteractive -and -not $test -and -not $env:JARVIS_UNATTENDED
Write-Host ''
Write-Host "  JARVIS Code — установка на компьютер «$($inv.name)»" -ForegroundColor White
if ($standalone) { Write-Host '  Займёт 5–15 минут. Окно не закрывайте: в конце оно попросит войти в браузере.' }
Write-Host ''

# Windows PowerShell 5.1 writes a BOM with -Encoding UTF8: it breaks the first line of a .cmd and json.load
function Write-NoBom($path, $text) { [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding $false)) }
function Refresh-Path {
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}
# Windows PowerShell 5.1 turns a native command's stderr into a terminating error under 'Stop': not for these
function TsState { $ErrorActionPreference = 'Continue'; try { & $tsExe status --json 2>$null | Out-String | ConvertFrom-Json } catch { $null } }
$tmp = Join-Path $env:TEMP 'jarvis-setup'
New-Item -ItemType Directory -Force -Path $tmp | Out-Null

# 1. What the stack needs — Git (its bash runs OpenCode's shell), Python 3.13 with pytest (JARVIS Code itself and the
#    tests of Python projects), Tailscale (the network) — each only when missing, straight from its makers: no winget
#    (Windows 10 LTSC has none, a fresh Windows 11 may not have it working yet). OpenCode is one ready binary (below).
if (-not (Test-Path "$env:ProgramFiles\Git\bin\bash.exe")) {
    Say 'Ставлю Git…'
    $rel = Invoke-RestMethod -UseBasicParsing 'https://api.github.com/repos/git-for-windows/git/releases/latest'
    $asset = $rel.assets | Where-Object { $_.name -match '^Git-[\d.]+-64-bit\.exe$' } | Select-Object -First 1
    Invoke-WebRequest -UseBasicParsing -Uri $asset.browser_download_url -OutFile "$tmp\git-setup.exe"
    Start-Process "$tmp\git-setup.exe" -ArgumentList '/VERYSILENT', '/NORESTART', '/NOCANCEL', '/SP-', '/SUPPRESSMSGBOXES' -Wait
    if (-not (Test-Path "$env:ProgramFiles\Git\bin\bash.exe")) { throw 'Git не поставился.' }
}
function Find-Py { foreach ($cand in @("$env:ProgramFiles\Python313\python.exe", "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe")) { if (Test-Path $cand) { return $cand } }; return $null }
$pyc = Find-Py
if (-not $pyc) {
    Say 'Ставлю Python 3.13…'
    Invoke-WebRequest -UseBasicParsing -Uri 'https://www.python.org/ftp/python/3.13.13/python-3.13.13-amd64.exe' -OutFile "$tmp\python-setup.exe"
    Start-Process "$tmp\python-setup.exe" -ArgumentList '/quiet', 'InstallAllUsers=1', 'PrependPath=1', 'Include_test=0' -Wait
    $pyc = Find-Py
    if (-not $pyc) { throw 'Python 3.13 не нашёлся после установки.' }
}
$py = Join-Path (Split-Path $pyc) 'pythonw.exe'
& $pyc -c "import importlib.util as u, sys; sys.exit(0 if u.find_spec('pytest') and u.find_spec('xdist') else 1)"
if ($LASTEXITCODE -ne 0 -and -not $test) {
    Say 'Ставлю pytest — проверки JARVIS Code…'
    & $pyc -m pip install --disable-pip-version-check -q pytest pytest-xdist
}
$tsExe = "$env:ProgramFiles\Tailscale\tailscale.exe"
if (-not $standalone -and -not (Test-Path $tsExe)) {
    Say 'Ставлю Tailscale…'
    Invoke-WebRequest -UseBasicParsing -Uri 'https://pkgs.tailscale.com/stable/tailscale-setup-latest-amd64.msi' -OutFile "$tmp\tailscale-setup.msi"
    Start-Process msiexec.exe -ArgumentList "/i `"$tmp\tailscale-setup.msi`" /quiet /norestart" -Wait
}
Refresh-Path
Done ($(if ($standalone) { 'Git и Python на месте.' } else { 'Git, Python и Tailscale на месте.' }))

# 2. The owner's computer through Tailscale: with a key in the invitation — no login; otherwise the person here logs
#    in with his own account (Google is fine) and, when he is outside the owner's tailnet, accepts the owner's shared
#    computer (the bootstrap of the one-line invitation does both before this script).
if (-not $standalone) {
$st = TsState
if (-not $st -or $st.BackendState -ne 'Running') {
    if ($inv.tailscale_key) {
        Say 'Подключаю к сети владельца (Tailscale)…'
        & $tsExe up --authkey $inv.tailscale_key --unattended --hostname ($env:COMPUTERNAME.ToLower()) | Out-Null
    } else {
        Start-Process $tsExe -ArgumentList 'up', '--unattended' -WindowStyle Hidden
        $shown = $false
        for ($k = 0; $k -lt 450; $k++) {
            Start-Sleep -Seconds 2
            $st = TsState
            if ($st -and $st.BackendState -eq 'Running') { break }
            if ($st -and $st.AuthURL -and -not $shown) {
                Say 'Откроется браузер: войдите в Tailscale (подойдёт Google-аккаунт).'
                Start-Process explorer.exe $st.AuthURL
                $shown = $true
            }
        }
    }
}
$headers = @{ Authorization = "Bearer $($inv.token)" }
$ok = $false
for ($i = 0; $i -lt 30 -and -not $ok; $i++) {
    try { Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/opencode" -TimeoutSec 10 | Out-Null; $ok = $true }
    catch { Start-Sleep -Seconds 4 }
}
if (-not $ok) { throw "Компьютер владельца $($inv.master) не отвечает. Проверьте, что он включён и доступен вам в Tailscale, и запустите установку ещё раз." }
Done 'Компьютер владельца отвечает.'

# The installer inside an invitation is the one of the day it was made; the master has the newest. Run that one
# (once: the variable stops a second hop); if it cannot be fetched, this one goes on.
if (-not $env:JARVIS_SETUP_FRESH) {
    try {
        $fresh = (Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/setup" -TimeoutSec 60).Content
        if ($fresh -is [byte[]]) { $fresh = [Text.Encoding]::UTF8.GetString($fresh) }
        if ($fresh -and $fresh.Length -gt 1000) {
            $env:JARVIS_SETUP_FRESH = '1'
            Say 'Беру свежую версию установщика у владельца…'
            Invoke-Expression $fresh
            return
        }
    } catch { Say 'Свежую версию установщика взять не вышло — продолжаю этой.' }
}
}

# 3. JARVIS Code — from the master (git archive of jarvis_code: no projects, memory or keys of the owner) or, without
#    an invitation, the repository's main branch from GitHub (JARVIS_KIT_ZIP: a local zip instead, for a trial) — and
#    OpenCode.
New-Item -ItemType Directory -Force -Path "$root\kit", "$root\agent", "$root\logs", "$root\work", "$root\bin" | Out-Null
$zip = "$root\kit\download.zip"
if ($standalone) {
    Say 'Скачиваю JARVIS Code…'
    $ver = ''
    try { $ver = [string](Invoke-RestMethod -UseBasicParsing "https://api.github.com/repos/$repo/commits/main").sha } catch { }
    if (-not $ver) { $ver = 'main-' + (Get-Date -Format 'yyyyMMddHHmm') }
    if ($env:JARVIS_KIT_ZIP) { Copy-Item $env:JARVIS_KIT_ZIP $zip -Force }
    else { Invoke-WebRequest -UseBasicParsing -Uri "https://codeload.github.com/$repo/zip/refs/heads/main" -OutFile $zip }
    $unz = "$root\kit\unzip"
    if (Test-Path $unz) { Remove-Item -Recurse -Force $unz }
    Expand-Archive -Path $zip -DestinationPath $unz -Force
    $top = Get-ChildItem $unz -Directory | Select-Object -First 1      # GitHub puts everything into <repo>-main\
    if (Test-Path "$root\kit\$ver") { Remove-Item -Recurse -Force "$root\kit\$ver" }
    Move-Item $top.FullName "$root\kit\$ver"
    Remove-Item -Recurse -Force $unz
} else {
    $r = Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/code" -OutFile $zip -PassThru
    $ver = [string]$r.Headers['X-JC-Version']
    if (-not $ver) { $ver = 'first' }
    if (Test-Path "$root\kit\$ver") { Remove-Item -Recurse -Force "$root\kit\$ver" }
    Expand-Archive -Path $zip -DestinationPath "$root\kit\$ver" -Force
    Invoke-WebRequest -UseBasicParsing -Headers $headers -Uri "$($inv.master)/v1/opencode" -OutFile "$root\opencode-master.json"
}
Remove-Item $zip
Set-Content -Path "$root\kit\current.txt" -Value $ver -NoNewline -Encoding ASCII
if (Test-Path "$root\kit\$ver\opencode-glm.AGENTS.md") { Copy-Item "$root\kit\$ver\opencode-glm.AGENTS.md" "$root\opencode-glm.AGENTS.md" -Force }
# OpenCode: the same version as the master's, its ready Windows binary straight from the npm registry (tar is part
# of Windows 10+). Kept at the path the code expects: agent\node_modules\@opencode\cli-windows-x64\bin.
if (Test-Path "$root\kit\$ver\agent\package.json") {
    $ocv = [string](Get-Content "$root\kit\$ver\agent\package.json" -Raw | ConvertFrom-Json).dependencies.'@opencode/cli'
} else { $ocv = (Get-Content "$root\kit\$ver\jarvis_code\opencode.version" -Raw).Trim() }
$bin = "$root\agent\node_modules\@opencode\cli-windows-x64\bin"
$oc = "$bin\opencode.exe"
$have = ''
if (Test-Path "$root\agent\opencode.version") { $have = (Get-Content "$root\agent\opencode.version" -Raw).Trim() }
if (-not (Test-Path $oc) -or $have -ne $ocv) {
    Say "Скачиваю OpenCode $ocv (около 100 МБ)…"
    $tgz = "$root\agent\opencode.tgz"
    Invoke-WebRequest -UseBasicParsing -Uri "https://registry.npmjs.org/@opencode/cli-windows-x64/-/cli-windows-x64-$ocv.tgz" -OutFile $tgz
    $unpack = "$root\agent\unpack"
    if (Test-Path $unpack) { Remove-Item -Recurse -Force $unpack }
    New-Item -ItemType Directory -Force -Path $unpack, $bin | Out-Null
    tar -xzf $tgz -C $unpack
    Copy-Item "$unpack\package\bin\opencode.exe" $oc -Force
    Remove-Item -Recurse -Force $unpack, $tgz
    Set-Content -Path "$root\agent\opencode.version" -Value $ocv -NoNewline -Encoding ASCII
}
if (-not (Test-Path $oc)) { throw 'OpenCode не поставился.' }

# 4. Launchers. jc-python.cmd — Python with this computer's JARVIS Code (the current kit, this folder as JC_HOME: its
#    own projects, journal and OpenCode login); the `jarvis-code` command, the window's MCP server and the worker
#    all go through the current kit, so an update reaches all of them.
Write-NoBom "$root\jc-python.cmd" @"
@echo off
set /p V=<"$root\kit\current.txt"
set "PYTHONPATH=$root\kit\%V%"
set "JC_HOME=$root"
set "PYTHONSAFEPATH=1"
set "PYTHONIOENCODING=utf-8"
"$pyc" %*
"@
Write-NoBom "$root\worker-run.cmd" @"
@echo off
set /p V=<"$root\kit\current.txt"
set "PYTHONPATH=$root\kit\%V%"
set "JC_HOME=$root"
set "JC_LOW_PRIORITY=1"
set "PYTHONSAFEPATH=1"
set "PYTHONIOENCODING=utf-8"
"$py" -m jarvis_code.worker
"@
Write-NoBom "$root\worker-run.vbs" "CreateObject(""WScript.Shell"").Run """"""$root\worker-run.cmd"""""", 0, False"
Write-NoBom "$root\bin\jarvis-code.cmd" "@echo off`r`ncall `"$root\jc-python.cmd`" -m jarvis_code %*`r`n"
$rootSh = $root.Replace('\', '/')
$pycSh = $pyc.Replace('\', '/')
Write-NoBom "$root\bin\jarvis-code" ("#!/bin/sh`n# jarvis-code for Git Bash: the same as jarvis-code.cmd`nV=`$(cat '$rootSh/kit/current.txt')`n" +
    "PYTHONPATH=`"$rootSh/kit/`$V`" JC_HOME='$rootSh' PYTHONSAFEPATH=1 PYTHONIOENCODING=utf-8 exec '$pycSh' -m jarvis_code `"`$@`"`n")
# the OpenCode config: the master's rules and agents (no key or MCP server of the owner) + this computer's own
# window agent and MCP server `jc` (worker.own_config — the same code the worker uses after every update)
if ($standalone) {
    & "$root\jc-python.cmd" -m jarvis_code.worker config --standalone | Out-Null
} else {
    & "$root\jc-python.cmd" -m jarvis_code.worker config "$root\opencode-master.json" | Out-Null
}
if ($LASTEXITCODE -ne 0) { throw 'Настройка OpenCode не собралась.' }
if (-not $standalone) {
    Remove-Item "$root\opencode-master.json"
    # this master goes after the ones this computer already serves (worker.join): one computer, several networks
    & "$root\jc-python.cmd" -m jarvis_code.worker join | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Приглашение не записалось.' }
}
# the real account from Windows itself: in an SSH session USERDOMAIN is WORKGROUP, a name that maps to nothing
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls $root /grant "${me}:(OI)(CI)M" /T /Q | Out-Null
& "$root\jc-python.cmd" -m jarvis_code --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'JARVIS Code не запускается.' }
Done "JARVIS Code $($ver.Substring(0, [Math]::Min(8, $ver.Length))) и OpenCode $ocv на месте."

# 5. Free models: OpenCode Zen with the account of the person here (Google is fine); his quota, his login, kept in
#    this folder's profile. Skipped — the anonymous free tier still works, only with a smaller limit.
$auth = "$root\agent-data\jarvis-code\data\opencode\auth.json"
if ($interactive -and -not ((Test-Path $auth) -and ((Get-Content $auth -Raw) -match '"opencode"'))) {
    Write-Host ''
    Say 'Вход в OpenCode Zen — бесплатные модели для вашего JARVIS Code.'
    Say 'Откроется браузер: войдите (подойдёт Google-аккаунт) и подтвердите код, который появится ниже.'
    $prof = "$root\agent-data\jarvis-code"
    $env:XDG_CONFIG_HOME = "$prof\config"; $env:XDG_DATA_HOME = "$prof\data"
    $env:XDG_CACHE_HOME = "$prof\cache"; $env:XDG_STATE_HOME = "$prof\state"
    $env:OPENCODE_CONFIG = "$root\opencode-jarvis-code.json"
    $opened = $false
    $ErrorActionPreference = 'Continue'
    & $oc auth login opencode --method device --standalone 2>&1 | ForEach-Object {
        $line = "$_"
        Write-Host "  $line"
        if (-not $opened -and $line -match '(https://\S+)') { Start-Process explorer.exe $Matches[1]; $opened = $true }
    }
    $ErrorActionPreference = 'Stop'
    if ((Test-Path $auth) -and ((Get-Content $auth -Raw) -match '"opencode"')) { Done 'Вход в OpenCode Zen сохранён.' }
    else { Say 'Вход не сохранился — модели работают и без него, с меньшим лимитом. Повторить: запустите установку ещё раз.' }
}

# 6. Taking part in the owner's network is the choice of the person here, asked once; the PAUSE file is "no".
if ($first -and $interactive -and -not $standalone) {
    Write-Host ''
    Say 'Сеть JARVIS: когда ваш компьютер свободен, он может делать задачи сети владельца вашими бесплатными моделями.'
    Say 'Ваши проекты всегда первые, ваши файлы, проекты и ключи в сеть не уходят; пауза — одним ярлыком.'
    $join = ''
    try { $join = Read-Host '  Участвовать в сети? Д — да, Н — нет' } catch { }
    if ($join -match '^\s*[нn]') { New-Item -ItemType File -Force -Path "$root\PAUSE" | Out-Null; Say 'Хорошо: в сети на паузе, задачи сети компьютер не берёт.' }
    else { Remove-Item "$root\PAUSE" -ErrorAction SilentlyContinue; Done 'Участие в сети включено.' }
}

if (-not $test) {
    # 7. Own memory: notes of this person's projects for JARVIS Code (context.VAULT); they never leave this computer.
    $vault = Join-Path $env:USERPROFILE 'Documents\JARVIS'
    if (-not (Test-Path $vault)) {
        New-Item -ItemType Directory -Force -Path "$vault\Проекты" | Out-Null
        Write-NoBom "$vault\README.md" "# Память JARVIS Code`n`nЗаметки ваших проектов: папка проекта в «Проекты» с HANDOFF.md, Решения.md и Состояние.md — JARVIS Code читает их, когда планирует работу. Эти заметки остаются на этом компьютере.`n"
    }
    # 8. The command `jarvis-code` in every new terminal.
    $userPath = [string][Environment]::GetEnvironmentVariable('Path', 'User')
    if (($userPath -split ';') -notcontains "$root\bin") {
        [Environment]::SetEnvironmentVariable('Path', (($userPath.TrimEnd(';') + ";$root\bin").TrimStart(';')), 'User')
    }
    # 9. The worker (an invited install): at logon and every 10 minutes; after a reboot or a lost network it comes back.
    if ($networked) {
    $action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "`"$root\worker-run.vbs`""
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $me
    $every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
    if (Get-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker' -ErrorAction SilentlyContinue) {
        Set-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker' -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal | Out-Null
    } else {
        Register-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker' -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal -Description 'JARVIS Code: worker of JARVIS Network, updates' | Out-Null
    }
    }
    # 10. Shortcuts: own JARVIS Code, and one click to pause and to resume the network.
    Write-NoBom "$root\pause-toggle.cmd" @"
@echo off
chcp 65001 >nul
if exist "$root\PAUSE" (
  del "$root\PAUSE"
  echo JARVIS: работа в сети продолжается.
) else (
  type nul > "$root\PAUSE"
  echo JARVIS: пауза. Новые задачи сети этот компьютер не берёт.
)
timeout /t 3 >nul
"@
    $desk = [Environment]::GetFolderPath('Desktop')
    $shell = New-Object -ComObject WScript.Shell
    if ($networked) {
        $lnk = $shell.CreateShortcut("$desk\JARVIS — пауза или работа.lnk")
        $lnk.TargetPath = "$root\pause-toggle.cmd"
        $lnk.WorkingDirectory = $root
        $lnk.Save()
    }
    $lnk = $shell.CreateShortcut("$desk\JARVIS Code.lnk")
    $lnk.TargetPath = "$root\bin\jarvis-code.cmd"
    $lnk.WorkingDirectory = $env:USERPROFILE
    $lnk.Save()
    if ($networked) { Start-ScheduledTask -TaskPath '\JARVIS\' -TaskName 'worker' }
}

Write-Host ''
Done "Готово. Ваш JARVIS Code: ярлык «JARVIS Code» на рабочем столе или команда jarvis-code в папке проекта (в новом окне терминала)."
if ($standalone) {
    Done 'Обновить JARVIS Code — та же команда установки ещё раз.'
} else {
    Done 'Он работает и без компьютера владельца; обновления приходят сами, когда тот на связи.'
    Done "В сети JARVIS этот компьютер — «$($inv.worker)»; пауза и продолжение — ярлык «JARVIS — пауза или работа»."
}
Write-Host ''
