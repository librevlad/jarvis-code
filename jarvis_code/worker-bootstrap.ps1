# JARVIS Network: the first step of the one-line invitation (network.invite -> oneliner). Runs elevated on a clean
# Windows: Tailscale, its login, the owner's shared computer, then the master's fresh installer (worker-setup.ps1),
# which sets up this computer's own JARVIS Code and its worker. JARVIS_INVITE is set by the line itself.
# Kept small: the whole line must fit one chat message.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
$inv = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:JARVIS_INVITE)) | ConvertFrom-Json
Write-Host "`n  JARVIS Code для «$($inv.name)»: установка`n" -ForegroundColor White
$ts = "$env:ProgramFiles\Tailscale\tailscale.exe"
if (-not (Test-Path $ts)) {
    Write-Host '  Ставлю Tailscale — защищённую сеть до компьютера владельца…' -ForegroundColor Cyan
    $msi = "$env:TEMP\tailscale-setup.msi"
    Invoke-WebRequest -UseBasicParsing 'https://pkgs.tailscale.com/stable/tailscale-setup-latest-amd64.msi' -OutFile $msi
    Start-Process msiexec.exe -ArgumentList "/i `"$msi`" /quiet /norestart" -Wait
}
# Windows PowerShell 5.1 turns a native command's stderr into a terminating error under 'Stop': not here
function TsState { $ErrorActionPreference = 'Continue'; try { & $ts status --json 2>$null | Out-String | ConvertFrom-Json } catch { $null } }
$st = TsState
if (-not $st -or $st.BackendState -ne 'Running') {
    Start-Process $ts -ArgumentList 'up', '--unattended' -WindowStyle Hidden
    $shown = $false
    for ($k = 0; $k -lt 450; $k++) {
        Start-Sleep -Seconds 2
        $st = TsState
        if ($st -and $st.BackendState -eq 'Running') { break }
        if ($st -and $st.AuthURL -and -not $shown) {
            Write-Host '  Откроется браузер: войдите в Tailscale (подойдёт Google-аккаунт).' -ForegroundColor Cyan
            Start-Process explorer.exe $st.AuthURL
            $shown = $true
        }
    }
}
if ($inv.share) {
    Write-Host '  В браузере примите доступ к компьютеру владельца (кнопка Accept).' -ForegroundColor Cyan
    Start-Process explorer.exe $inv.share
}
$h = @{ Authorization = "Bearer $($inv.token)" }
while ($true) {
    try { $r = Invoke-WebRequest -UseBasicParsing -Headers $h -Uri "$($inv.master)/v1/setup" -TimeoutSec 60; break }
    catch { Write-Host '  Жду связи с компьютером владельца (он должен быть включён)…'; Start-Sleep -Seconds 15 }
}
$c = $r.Content
if ($c -is [byte[]]) { $c = [Text.Encoding]::UTF8.GetString($c) }
$env:JARVIS_SETUP_FRESH = '1'
Invoke-Expression $c
