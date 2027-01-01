# The system install on Windows, end to end, as a person on a real machine:
# run the install script (the runner's account is an elevated administrator,
# so no UAC prompt), use Steerholm, its servers running as that person, stop
# and start it, update over the running daemon, uninstall keeping the state,
# then purge. The Windows counterpart of e2e_system.sh.
#
# Env: ARCHIVE (the release zip), OSNAME (Windows), PLATFORM.
$ErrorActionPreference = 'Continue'

$AR = 'allure-results'
New-Item -ItemType Directory -Force -Path $AR | Out-Null
$installDir = Join-Path $env:ProgramFiles 'Steerholm'
$BIN = Join-Path $installDir 'holm.exe'
$systemFolder = Join-Path $env:ProgramData 'Steerholm'
$STORE = Join-Path $systemFolder 'state'
$LOGS = Join-Path $systemFolder 'logs'
$SYSTEM = 'S-1-5-18'
$ADMINISTRATORS = 'S-1-5-32-544'
$DAEMON = ([Security.Principal.NTAccount]'NT SERVICE\Steerholm')
$script:ok = $true

function Emit($name, $suite, $status) {
    python tests/smoke/scenario.py emit --alluredir $AR `
        --allure-os $env:OSNAME --allure-suite $suite --allure-name "$name ($env:PLATFORM)" --status $status
}
function Check($name, $suite, [scriptblock]$condition) {
    $passed = $false
    try { $passed = [bool](& $condition) } catch { Write-Host "  $($_.Exception.Message)" }
    if ($passed) { Emit $name $suite passed; Write-Host "  [PASS] $name" }
    else { Emit $name $suite failed; Write-Host "FAILED: $name"; $script:ok = $false }
    return $passed
}
function DaemonUp {
    for ($i = 0; $i -lt 30; $i++) {
        try {
            if ((Invoke-RestMethod -Uri 'http://127.0.0.1:4767/healthz' -TimeoutSec 1).service -eq 'steerholm') { return $true }
        } catch {}
        Start-Sleep -Seconds 1
    }
    return $false
}
function ServicesRun {
    foreach ($name in 'Steerholm', 'SteerholmSpawner') {
        if ((Get-Service -Name $name -ErrorAction SilentlyContinue).Status -ne 'Running') { return $false }
    }
    return $true
}
# The SIDs of its entries, its owner's, and whether nothing is inherited.
function Grants($path) {
    $acl = Get-Acl -LiteralPath $path
    $sids = $acl.Access | ForEach-Object {
        $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
    } | Sort-Object -Unique
    return @{ Protected = $acl.AreAccessRulesProtected; Sids = @($sids)
              Owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value }
}
function GrantsAre($path, $expected) {
    $g = Grants $path
    $want = @($expected | Sort-Object -Unique)
    if (-not $g.Protected) { Write-Host "  $path inherits"; return $false }
    if ($g.Owner -ne $ADMINISTRATORS) { Write-Host "  $path is owned by $($g.Owner)"; return $false }
    if (Compare-Object $g.Sids $want) { Write-Host "  $path grants: $($g.Sids -join ', ')"; return $false }
    return $true
}
# A server the system spawner started (its parent, holmd.exe), running as
# this person: polled, as the spawner starts it when the daemon reconciles.
function SpawnedAsPerson {
    for ($i = 0; $i -lt 30; $i++) {
        foreach ($p in Get-CimInstance Win32_Process -Filter "Name='python.exe'") {
            if ($p.CommandLine -notlike '*downstream_server.py*') { continue }
            $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)"
            $owner = Invoke-CimMethod -InputObject $p -MethodName GetOwner
            if ($parent.Name -eq 'holmd.exe' -and $owner.User -eq $env:USERNAME) { return $true }
        }
        Start-Sleep -Seconds 1
    }
    return $false
}
function Diagnose {
    Get-Service Steerholm, SteerholmSpawner -ErrorAction SilentlyContinue | Format-Table -AutoSize | Out-String | Write-Host
    foreach ($log in "$LOGS\daemon\daemon.log", "$LOGS\spawner\spawner.log") {
        if (Test-Path $log) { Write-Host "── $log"; Get-Content $log -Tail 40 }
    }
    Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'Service Control Manager' } -MaxEvents 10 `
        -ErrorAction SilentlyContinue | Format-List TimeCreated, Message | Out-String | Write-Host
}

# ── The built binary runs ────────────────────────────────────────────
$built = Join-Path $env:RUNNER_TEMP 'holm-built'
Remove-Item $built -Recurse -Force -ErrorAction SilentlyContinue
Expand-Archive -Path $env:ARCHIVE -DestinationPath $built -Force
& (Join-Path $built 'holm.exe') version *> $null
Check 'built binary runs' Build { $LASTEXITCODE -eq 0 } | Out-Null

# ── Install ──────────────────────────────────────────────────────────
$env:STEERHOLM_LOCAL_ARCHIVE = $env:ARCHIVE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
$rc = $LASTEXITCODE
Check 'install script succeeds' Install { $rc -eq 0 } | Out-Null
Check 'holm.exe and holmd.exe in Program Files' Install {
    (Test-Path $BIN) -and (Test-Path (Join-Path $installDir 'holmd.exe')) } | Out-Null
Check 'their folder is on the system PATH' Install {
    ([Environment]::GetEnvironmentVariable('Path', 'Machine') -split ';') -contains $installDir } | Out-Null
if (-not (Check 'services running' Install { ServicesRun })) { Diagnose }
Check 'the daemon runs as its virtual account' Install {
    (Get-CimInstance Win32_Service -Filter "Name='Steerholm'").StartName -eq 'NT SERVICE\Steerholm' } | Out-Null
Check 'the spawner runs as SYSTEM' Install {
    (Get-CimInstance Win32_Service -Filter "Name='SteerholmSpawner'").StartName -eq 'LocalSystem' } | Out-Null
Check 'the daemon starts after the spawner' Install {
    (Get-Service Steerholm).ServicesDependedOn.Name -contains 'SteerholmSpawner' } | Out-Null
$daemonSid = $DAEMON.Translate([Security.Principal.SecurityIdentifier]).Value
$groupSid = (Get-LocalGroup -Name steerholm).SID.Value
Check 'the system folder is the administrators''' Install {
    GrantsAre $systemFolder @($SYSTEM, $ADMINISTRATORS, $daemonSid) } | Out-Null
Check 'the store is the daemon''s and the administrators'' alone' Install {
    GrantsAre $STORE @($SYSTEM, $ADMINISTRATORS, $daemonSid) } | Out-Null
Check 'the spawner''s log folder is the administrators'' alone' Install {
    GrantsAre "$LOGS\spawner" @($SYSTEM, $ADMINISTRATORS) } | Out-Null
Check 'the daemon''s log folder is the daemon''s, read by the group' Install {
    GrantsAre "$LOGS\daemon" @($SYSTEM, $ADMINISTRATORS, $daemonSid, $groupSid) } | Out-Null
Check 'the environment file is made' Install { Test-Path "$systemFolder\environment" } | Out-Null
Check 'the person is in the steerholm group' Install {
    (Get-LocalGroupMember -Group steerholm | ForEach-Object { $_.Name.Split('\')[-1] }) -contains $env:USERNAME } | Out-Null
if (-not (Check 'daemon answers' Install { DaemonUp })) { Diagnose }
Check 'the daemon logs to its file' Install { (Get-Item "$LOGS\daemon\daemon.log").Length -gt 0 } | Out-Null

# ── Use it: servers run as the person ────────────────────────────────
$out = python tests/smoke/scenario.py configure --holm $BIN
$token = ($out | Select-String -Pattern '^TOKEN=(.+)$').Matches.Groups[1].Value
Check 'configured' Usage { [bool]$token } | Out-Null
python tests/smoke/scenario.py check --url http://127.0.0.1:4767/mcp --token $token `
    --alluredir $AR --allure-os $env:OSNAME --allure-suite Usage --allure-name "live usage ($env:PLATFORM)"
$rc = $LASTEXITCODE
Check 'live usage' Usage { $rc -eq 0 } | Out-Null
if (-not (Check 'the server runs as its owner' Usage { SpawnedAsPerson })) { Diagnose }
Check 'the owner is recorded' Usage {
    (& $BIN show server smoke) -match "^Owner: .*\\$([regex]::Escape($env:USERNAME))( |$)" } | Out-Null

# A local account outside the group, signed in on its own.
$password = 'Os-' + [guid]::NewGuid().ToString('N').Substring(0, 9) + '!a'
net user outsider $password /add | Out-Null
$credential = [pscredential]::new("$env:COMPUTERNAME\outsider", (ConvertTo-SecureString $password -AsPlainText -Force))
$said = Join-Path $env:RUNNER_TEMP 'outsider.txt'
Start-Process -FilePath $BIN -ArgumentList 'list', 'servers' -Credential $credential -Wait `
    -WorkingDirectory $env:SystemRoot -RedirectStandardOutput $said -RedirectStandardError "$said.err"
Check 'a non-member is refused' Usage {
    ((Get-Content $said, "$said.err" -Raw -ErrorAction SilentlyContinue) -join ' ') -match 'Only members of the steerholm group' } | Out-Null

# ── Stop and start ───────────────────────────────────────────────────
& $BIN stop
$rc = $LASTEXITCODE
Check 'holm stop succeeds' Service { $rc -eq 0 } | Out-Null
Check 'holm stop stops both services' Service {
    (Get-Service Steerholm, SteerholmSpawner | Where-Object Status -ne 'Stopped').Count -eq 0 } | Out-Null
$said = & $BIN status 2>&1
$rc = $LASTEXITCODE
Check 'holm status says so' Service { "$rc/$said" -eq '3/Daemon is not running.' } | Out-Null
& $BIN start
$rc = $LASTEXITCODE
Check 'holm start succeeds' Service { $rc -eq 0 } | Out-Null
if (-not (Check 'holm start starts it' Service { DaemonUp })) { Diagnose }
$said = & $BIN status 2>&1
$rc = $LASTEXITCODE
Check 'holm status says it runs' Service { "$rc/$said" -eq '0/Daemon is running.' } | Out-Null

# ── Another version by hand: refused, nothing touched ────────────────
# A real older release, as someone going back by hand would ask for (this
# build is <release>+dev): changing versions is holm update's, and it never
# goes back.
function DaemonPid { (Get-CimInstance Win32_Service -Filter "Name='Steerholm'").ProcessId }
$written = (Get-Item $BIN).LastWriteTimeUtc
$pidBefore = DaemonPid
Check 'the daemon''s process is known' Reinstall { [bool]$pidBefore } | Out-Null
$archive = $env:STEERHOLM_LOCAL_ARCHIVE
Remove-Item Env:STEERHOLM_LOCAL_ARCHIVE
$env:STEERHOLM_VERSION = 'v0.1.2'
$said = powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1 2>&1 | Out-String
$rc = $LASTEXITCODE
Remove-Item Env:STEERHOLM_VERSION
$env:STEERHOLM_LOCAL_ARCHIVE = $archive
Write-Host $said
Check 'another version is refused' Reinstall { $rc -ne 0 } | Out-Null
Check 'it says to use holm update' Reinstall { $said -match 'use the holm update command' } | Out-Null
# An install moves the running binaries aside (the update below checks it).
Check 'the binaries are untouched' Reinstall {
    (Get-Item $BIN).LastWriteTimeUtc -eq $written -and -not (Test-Path (Join-Path $installDir 'holmd.exe.old'))
} | Out-Null
Check 'the daemon was not restarted' Reinstall { (DaemonPid) -eq $pidBefore } | Out-Null

# ── An archive by hand: installs again ───────────────────────────────
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
$rc = $LASTEXITCODE
Check 'an archive by hand installs again' Reinstall { $rc -eq 0 } | Out-Null
if (-not (Check 'the daemon is back' Reinstall { DaemonUp })) { Diagnose }
Check 'state kept' Reinstall { (& $BIN list servers) -match 'smoke' } | Out-Null

# ── Update over the running daemon, as holm update runs the installer ─
$env:STEERHOLM_UPDATE = '1'
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
$rc = $LASTEXITCODE
Remove-Item Env:STEERHOLM_UPDATE
Check 'update succeeds' Update { $rc -eq 0 } | Out-Null
Check 'the running binaries were moved aside' Update { Test-Path (Join-Path $installDir 'holmd.exe.old') } | Out-Null
if (-not (Check 'daemon back after update' Update { DaemonUp })) { Diagnose }
Check 'state kept' Update { (& $BIN list servers) -match 'smoke' } | Out-Null

# ── Uninstall keeps the state; -Purge removes it ─────────────────────
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/uninstall.ps1
Check 'binaries and services removed' Uninstall {
    -not (Test-Path $installDir) -and -not (Get-Service Steerholm, SteerholmSpawner -ErrorAction SilentlyContinue) } | Out-Null
Check 'nothing answers' Uninstall {
    try { Invoke-RestMethod -Uri 'http://127.0.0.1:4767/healthz' -TimeoutSec 2 | Out-Null; $false } catch { $true } } | Out-Null
Check 'state kept' Uninstall { Test-Path "$STORE\config.json" } | Out-Null
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/uninstall.ps1 -Purge
Check 'purge removes the group' Uninstall { -not (Get-LocalGroup -Name steerholm -ErrorAction SilentlyContinue) } | Out-Null
Check 'purge removes the state, the environment file and the logs' Uninstall { -not (Test-Path $systemFolder) } | Out-Null

if ($script:ok) { exit 0 } else { exit 1 }
