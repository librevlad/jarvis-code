# JARVIS Code: installation on Windows with one command (README.md):
#   irm https://raw.githubusercontent.com/librevlad/jarvis-code/main/install.ps1 | iex
# Asks once for administrator rights (Git and Python are installed for the whole computer), then runs the installer
# jarvis_code/worker-setup.ps1 from the same branch without an invitation: the code from GitHub, free models of
# OpenCode Zen, the `jarvis-code` command and the «JARVIS Code» shortcut. Running it again updates the install.
$repo = 'librevlad/jarvis-code'
$self = "https://raw.githubusercontent.com/$repo/main/install.ps1"
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    Write-Host '  JARVIS Code: сейчас Windows спросит разрешение — нажмите «Да». Установка продолжится в новом окне.' -ForegroundColor Cyan
    Start-Process powershell -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -NoExit -Command `"irm '$self' | iex`""
} else {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
    $env:JARVIS_STANDALONE = $repo
    Invoke-Expression (Invoke-RestMethod -UseBasicParsing "https://raw.githubusercontent.com/$repo/main/jarvis_code/worker-setup.ps1")
}
