# A person's per-user install of a released version on Windows, in use,
# upgraded to this build the way they would do it — then checked: their
# servers, agents, owners and grants are in the system install, their old
# daemon, logon task and binaries are gone, and an agent key from 0.1.2 still
# works (older ones were in their keyring). The Windows counterpart of
# upgrade.sh; the release is served by the same stand-in for GitHub.
#
# Env: VERSION (0.1.0 | 0.1.1 | 0.1.2), ROUTE (update: their `holm update`;
#      script: the documented `irm … | iex`, in an administrator PowerShell),
#      ARCHIVE (this build), OSNAME (Windows), PLATFORM. The runner's account
#      is an elevated administrator.
$ErrorActionPreference = 'Continue'

$AR = 'allure-results'
New-Item -ItemType Directory -Force -Path $AR | Out-Null
$REPO = 'steerholm/steerholm'
$TAG = 'v9.9.9'
$perUserBin = Join-Path $env:LOCALAPPDATA 'steerholm\bin'
$OLD = Join-Path $perUserBin 'holm.exe'
$NEW = Join-Path $env:ProgramFiles 'Steerholm\holm.exe'
$NAME = "from $env:VERSION via $env:ROUTE ($env:PLATFORM)"
$script:ok = $true

function Emit($name, $status) {
    python tests/smoke/scenario.py emit --alluredir $AR --allure-os $env:OSNAME `
        --allure-suite Upgrade --allure-name "$name $NAME" --status $status
}
function Check($name, [scriptblock]$condition) {
    $passed = $false
    try { $passed = [bool](& $condition) } catch { Write-Host "  $($_.Exception.Message)" }
    if ($passed) { Emit $name passed; Write-Host "  [PASS] $name" }
    else { Emit $name failed; Write-Host "FAILED: $name"; $script:ok = $false }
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
function PerUserDaemons {
    Get-CimInstance Win32_Process -Filter "Name='holmd.exe'" | Where-Object {
        (Invoke-CimMethod -InputObject $_ -MethodName GetOwner).User -eq $env:USERNAME }
}
# The port's listener is the system daemon: its virtual account's.
function PortIsTheServices {
    for ($i = 0; $i -lt 30; $i++) {
        $owners = (Get-NetTCPConnection -LocalPort 4767 -State Listen -ErrorAction SilentlyContinue).OwningProcess |
            Sort-Object -Unique | ForEach-Object {
                $p = Get-CimInstance Win32_Process -Filter "ProcessId=$_"
                $o = Invoke-CimMethod -InputObject $p -MethodName GetOwner
                "$($o.Domain)\$($o.User)"
            }
        if ($owners -and -not ($owners | Where-Object { $_ -ne 'NT SERVICE\Steerholm' })) { return $true }
        Start-Sleep -Seconds 1
    }
    Write-Host "  4767 held by: $owners"
    return $false
}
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
    $logs = Join-Path $env:ProgramData 'Steerholm\logs'
    foreach ($log in "$logs\daemon\daemon.log", "$logs\spawner\spawner.log") {
        if (Test-Path $log) { Write-Host "── $log"; Get-Content $log -Tail 60 }
    }
}

# ── Their per-user install of $VERSION, with its daemon running ──────
# 0.1.0 / 0.1.1 keep agent keys in the keyring: a file one, as the runner's
# session has no usable Credential Manager; their daemon inherits it.
$env:PYTHON_KEYRING_BACKEND = 'keyrings.alt.file.PlaintextKeyring'
$env:STEERHOLM_VERSION = "v$env:VERSION"
# In a scope of its own: run by `iex` here, its variables would be this
# script's (PowerShell's names ignore case: its $tag is $TAG).
& ([scriptblock]::Create((Invoke-RestMethod "https://github.com/$REPO/releases/download/v$env:VERSION/install.ps1")))
Remove-Item Env:STEERHOLM_VERSION
# Its logon task does not fire on a runner, which has no interactive session:
# the daemon it runs, started as it would.
if (-not (DaemonUp)) { Start-Process (Join-Path $perUserBin 'holmd.exe') }
if (-not (DaemonUp)) { Write-Host "the $env:VERSION daemon is not running"; exit 1 }
# What "their logon task is gone" checks was there.
if (-not (Get-ScheduledTask -TaskName Steerholm -ErrorAction SilentlyContinue)) {
    Write-Host 'no per-user logon task'; exit 1
}

# Used as they would: a server, an agent with access.
$python = (Get-Command python).Source.Replace('\', '/')
$server = "$python $((Join-Path $PWD 'tests/smoke/downstream_server.py').Replace('\', '/'))"
& $OLD add server smoke --command $server | Out-Null
$key = ((& $OLD add agent coder) | Select-String '^Access key: (.+)$').Matches.Groups[1].Value
& $OLD grant coder smoke --tool echo | Out-Null
if (-not $key) { Write-Host 'no agent key'; exit 1 }

# ── The stand-in for GitHub, serving this build as $TAG ──────────────
$standin = Join-Path $env:RUNNER_TEMP 'standin'
$release = Join-Path $standin 'release'
New-Item -ItemType Directory -Force -Path $release | Out-Null
Copy-Item $env:ARCHIVE (Join-Path $release "steerholm-$env:PLATFORM.zip")
Copy-Item scripts/install.ps1, scripts/uninstall.ps1 $release
Get-ChildItem $release | ForEach-Object {
    "$((Get-FileHash -Algorithm SHA256 $_.FullName).Hash.ToLower())  $($_.Name)"
} | Set-Content (Join-Path $release 'checksums.txt')
$openssl = (Get-Command openssl -ErrorAction SilentlyContinue).Source
if (-not $openssl) { $openssl = 'C:\Program Files\Git\usr\bin\openssl.exe' }
Push-Location $standin
& $openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=Stand-in CA' -keyout ca.key -out ca.crt 2>$null
& $openssl req -newkey rsa:2048 -nodes -subj '/CN=github.com' -keyout site.key -out site.csr 2>$null
"subjectAltName=DNS:github.com,DNS:api.github.com,DNS:steerholm.ai,DNS:releases.steerholm.ai,DNS:release-assets.githubusercontent.com`nextendedKeyUsage=serverAuth" | Set-Content san.ext -Encoding ascii
& $openssl x509 -req -in site.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 1 -extfile san.ext -out site.crt 2>$null
Pop-Location
Import-Certificate -FilePath (Join-Path $standin 'ca.crt') -CertStoreLocation Cert:\LocalMachine\Root | Out-Null
Add-Content -Path "$env:SystemRoot\System32\drivers\etc\hosts" -Value "`r`n127.0.0.1 github.com api.github.com steerholm.ai releases.steerholm.ai release-assets.githubusercontent.com"
Clear-DnsClientCache
$standinLog = Join-Path $standin 'requests.log'
Start-Process python -ArgumentList 'tests/ci/github_standin.py', '--dir', $release, '--tag', $TAG,
    '--cert', (Join-Path $standin 'site.crt'), '--key', (Join-Path $standin 'site.key') -WindowStyle Hidden `
    -RedirectStandardError $standinLog
for ($i = 0; $i -lt 20; $i++) {
    try { Invoke-RestMethod "https://api.github.com/repos/$REPO/releases/latest" | Out-Null; break } catch { Start-Sleep -Milliseconds 500 }
}

# ── The upgrade ──────────────────────────────────────────────────────
if ($env:ROUTE -eq 'update') {
    Write-Host '── what their updater sees'
    & $OLD update --check 2>&1 | Out-String | Write-Host
    python -c "import json,urllib.request as u; print(json.load(u.urlopen('https://api.github.com/repos/$REPO/releases/latest'))['tag_name'])" 2>&1 | Write-Host
    $out = & $OLD update --yes 2>&1 | Out-String
    $rc = $LASTEXITCODE
    Check "the update succeeds (rc $rc)" { $rc -eq 0 } | Out-Null
} else {
    $out = powershell -NoProfile -Command "irm https://steerholm.ai/install.ps1 | iex; exit `$LASTEXITCODE" 2>&1 | Out-String
    $rc = $LASTEXITCODE
    Check "the install succeeds (rc $rc)" { $rc -eq 0 } | Out-Null
}
Write-Host $out
if (Test-Path $standinLog) { Write-Host '── the stand-in served'; Get-Content $standinLog | Write-Host }

# ── What they have now ───────────────────────────────────────────────
if (-not (Check 'the system services run' { ServicesRun })) { Diagnose }
Check 'their logon task is gone' { -not (Get-ScheduledTask -TaskName Steerholm -ErrorAction SilentlyContinue) } | Out-Null
Check 'their per-user daemon is gone' { -not (PerUserDaemons) } | Out-Null
Check 'the port is the system daemon''s' { PortIsTheServices } | Out-Null
# Their holm.exe may be the `holm update` that ran the upgrade: removed at the
# next restart. Their holmd.exe is gone now.
Check 'their per-user daemon binary is gone' { -not (Test-Path (Join-Path $perUserBin 'holmd.exe')) } | Out-Null
Check 'their per-user folder is off their PATH' {
    ([Environment]::GetEnvironmentVariable('Path', 'User') -split ';') -notcontains $perUserBin } | Out-Null
Check 'holm is the system one' { Test-Path $NEW } | Out-Null
# The new build's own lookup, through releases.steerholm.ai's redirects to
# the stand-in.
Check 'the new holm finds the latest release' { (& $NEW update --check 2>&1 | Out-String) -match [regex]::Escape("-> $TAG") } | Out-Null
Check 'their old folder is kept' { Test-Path (Join-Path $env:APPDATA 'steerholm.imported') } | Out-Null
Check 'their server is theirs' {
    (& $NEW show server smoke) -match "^Owner: .*\\$([regex]::Escape($env:USERNAME))( |$)" } | Out-Null
Check 'their grant is kept' { (& $NEW show agent coder | Out-String) -match 'echo' } | Out-Null
if (-not (Check 'their server runs as them' { SpawnedAsPerson })) { Diagnose }
$body = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"ci","version":"1"}}}'
try {
    $code = (Invoke-WebRequest -Uri 'http://127.0.0.1:4767/mcp' -Method Post -Body $body -UseBasicParsing `
        -Headers @{ Authorization = "Bearer $key"; Accept = 'application/json, text/event-stream' } `
        -ContentType 'application/json').StatusCode
} catch { $code = [int]$_.Exception.Response.StatusCode }
if ($env:VERSION -eq '0.1.2') {
    Check 'their agent key still works' { $code -eq 200 } | Out-Null
} else {
    Check 'a key from their keyring is reported to reissue' { $out -match 'holm rotate agent' } | Out-Null
}

if ($script:ok) { exit 0 } else { exit 1 }
