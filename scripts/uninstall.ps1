# Removes Steerholm's system install: its services, its binaries and their
# entry on the system PATH. Keeps the data (the store, the environment file and
# the logs) and the steerholm group, unless -Purge. Run as an administrator.
param([switch]$Purge)
$ErrorActionPreference = "Stop"

$installDir = Join-Path $env:ProgramFiles "Steerholm"
$systemFolder = Join-Path $env:ProgramData "Steerholm"

function Info($msg) { Write-Host "[+] $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "[!] $msg" -ForegroundColor Yellow }
function Fail($msg) { Write-Host "[x] $msg" -ForegroundColor Red; exit 1 }

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "[x] Run it in PowerShell as an administrator." -ForegroundColor Red
    exit 1
}

# ── 1. The services: the daemon first, as it depends on the spawner ──
foreach ($name in 'Steerholm', 'SteerholmSpawner') {
    $service = Get-CimInstance Win32_Service -Filter "Name='$name'" -ErrorAction SilentlyContinue
    if (-not $service) { continue }
    if ($service.State -ne 'Stopped') { Stop-Service -Name $name -Force }
    # Stopped, and its process gone: until then it holds holmd.exe.
    if ($service.ProcessId) {
        Wait-Process -Id $service.ProcessId -Timeout 30 -ErrorAction SilentlyContinue
    }
    sc.exe delete $name | Out-Null
    Info "Removed the $name service."
}
# Anything else still running from it (a single-file build's second
# process, a holm still open) holds its files.
$running = { Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith("$installDir\", 'OrdinalIgnoreCase') } }
for ($i = 0; $i -lt 30 -and (& $running); $i++) { Start-Sleep -Seconds 1 }
foreach ($p in & $running) { Warn "Still running from ${installDir}: $($p.Name) ($($p.Id))" }

# ── 2. The binaries and their PATH entry ───────────────────────────
if (Test-Path $installDir) {
    Remove-Item $installDir -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path $installDir) {
        Warn "Some files in $installDir are in use: remove it once they are closed."
    } else {
        Info "Removed $installDir."
    }
}
$machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
$kept = ($machinePath -split ';') | Where-Object { $_ -and $_ -ne $installDir }
if (($kept -join ';') -ne $machinePath) {
    [Environment]::SetEnvironmentVariable("Path", ($kept -join ';'), "Machine")
    Info "Removed $installDir from the system PATH."
}

# ── 3. The data and the group: kept unless -Purge ──────────────────
if ($Purge) {
    if (Test-Path $systemFolder) {
        # rmdir removes a junction or link in it, the daemon's to make in its
        # folders, without following it: Windows PowerShell's Remove-Item
        # may empty what it points to.
        cmd /c rmdir /s /q "$systemFolder"
        if (Test-Path $systemFolder) { Fail "$systemFolder was not removed." }
        Info "Removed $systemFolder."
    }
    if (Get-LocalGroup -Name steerholm -ErrorAction SilentlyContinue) {
        Remove-LocalGroup -Name steerholm
        Info "Removed the steerholm group."
    }
} elseif (Test-Path $systemFolder) {
    Info "Kept the data in $systemFolder and the steerholm group. Remove them with: uninstall.ps1 -Purge"
}

Info "Uninstall complete."
