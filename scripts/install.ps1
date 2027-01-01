$ErrorActionPreference = "Stop"

# Run by `holm update` from a frozen 0.1.x build, this script inherits
# PyInstaller's bookkeeping from it. With it, the new `holm` started from here
# would take itself for a child of that build and load its unpacked libraries
# instead of its own.
Get-ChildItem Env: | Where-Object { $_.Name -like '_PYI_*' } |
    ForEach-Object { Remove-Item "Env:$($_.Name)" }
# Started from a holm run in PowerShell 7, Windows PowerShell inherits 7's
# module paths and cannot load its own (Get-FileHash, Expand-Archive). Its
# defaults, as PowerShell 7 itself sets them when it starts Windows PowerShell
# (only then: other software's module paths are kept).
if ($PSVersionTable.PSEdition -eq 'Desktop' -and $env:PSModulePath -match '\\PowerShell\\') {
    $env:PSModulePath = @(
        (Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'WindowsPowerShell\Modules'),
        (Join-Path $env:ProgramFiles 'WindowsPowerShell\Modules'),
        (Join-Path $PSHOME 'Modules')
    ) -join ';'
}

# Every lookup and download goes through releases.steerholm.ai, which
# redirects to the files.
$Releases = "https://releases.steerholm.ai"
$Platform = "windows-x64"
# A folder of the administrators': the spawner's service runs from it as SYSTEM.
$installDir = Join-Path $env:ProgramFiles "Steerholm"

function Info($msg)  { Write-Host "[+] $msg" -ForegroundColor Green }
function Fail($msg)  { Write-Host "[x] $msg" -ForegroundColor Red; Exit-Installer 1 }
# Ends the install with `code` — by throwing, not `exit`: see the end of this file.
function Exit-Installer([int]$code) {
    $e = [System.Exception]::new("Steerholm installer exit $code")
    $e.Data["SteerholmExit"] = $code
    throw $e
}
function Test-Administrator {
    $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    return $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
# Into place beside a running one: Windows cannot overwrite a running .exe but
# can rename it, so the old one is moved aside (removed by the next install).
function Install-Binary($src, $name) {
    $dest = Join-Path $installDir $name
    if (Test-Path $dest) {
        Remove-Item "$dest.old" -Force -ErrorAction SilentlyContinue
        # An .old still in use (a holm left running from an earlier update)
        # stays: then the copy fails only if this one is in use too.
        try { Move-Item $dest "$dest.old" -Force -ErrorAction Stop } catch {}
    }
    Copy-Item $src $dest -Force
}

$exitCode = 0
try {
    if ($env:STEERHOLM_LOCAL_ARCHIVE -and -not (Test-Path $env:STEERHOLM_LOCAL_ARCHIVE)) {
        Fail "Local archive not found: $($env:STEERHOLM_LOCAL_ARCHIVE)"
    }

    # Steerholm is a system install: this runs as an administrator. Run as a
    # file without it — by `holm update`, or by hand — it runs itself again
    # elevated (a UAC prompt), with the variables it reads, and shows what that
    # run said.
    if (-not (Test-Administrator)) {
        if (-not $PSCommandPath) {
            Fail "Run it in PowerShell as an administrator: irm https://releases.steerholm.ai/download/latest/install.ps1 | iex"
        }
        Info "Installing for the whole machine: asking for an administrator."
        $said = Join-Path ([IO.Path]::GetTempPath()) "steerholm-install-$PID.log"
        $set = foreach ($name in 'STEERHOLM_VERSION', 'STEERHOLM_LOCAL_ARCHIVE', 'STEERHOLM_NO_SERVICE', 'STEERHOLM_UPDATE') {
            $value = [Environment]::GetEnvironmentVariable($name)
            if ($value) { "`$env:$name = '$($value -replace "'", "''")'; " }
        }
        $command = "$($set -join '')& '$($PSCommandPath -replace "'", "''")' *> '$($said -replace "'", "''")'; exit `$LASTEXITCODE"
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
        try {
            $run = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden `
                -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $encoded
        } catch {
            Fail "Not installed: it needs an administrator, and none was given."
        }
        if (Test-Path $said) {
            Get-Content $said | ForEach-Object { Write-Host $_ }
            Remove-Item $said -Force -ErrorAction SilentlyContinue
        }
        Exit-Installer $run.ExitCode
    }

    $tmpDir = Join-Path ([IO.Path]::GetTempPath()) "steerholm-install-$PID"
    if (Test-Path $tmpDir) { Remove-Item $tmpDir -Recurse -Force }
    New-Item -ItemType Directory -Path $tmpDir | Out-Null

    if ($env:STEERHOLM_LOCAL_ARCHIVE) {
        # An archive already checked: `holm update` checks it against the signed
        # checksums.txt first, and tests pass one. No download, no checksum lookup.
        Info "Installing from local archive: $($env:STEERHOLM_LOCAL_ARCHIVE)"
        Copy-Item $env:STEERHOLM_LOCAL_ARCHIVE "$tmpDir\release.zip"
    } else {
        if ($env:STEERHOLM_VERSION) {
            $tag = "v" + ($env:STEERHOLM_VERSION -replace '^v', '')
        } else {
            Info "Finding the latest release..."
            # releases.steerholm.ai/download/latest/checksums.txt redirects to
            # GitHub, which redirects to the same file under the latest
            # release's tag. Followed one hop at a time, with HEAD, until an
            # address names the tag: the file itself is not needed.
            # HttpWebRequest leaves redirects unfollowed the same way in
            # Windows PowerShell and PowerShell 7.
            $url = "$Releases/download/latest/checksums.txt"
            $tag = $null
            # At most 5 redirects, as holm's own lookup.
            for ($i = 0; $i -le 5; $i++) {
                if ($url -match '/releases/download/([^/]+)/checksums\.txt$') { $tag = $Matches[1]; break }
                $request = [System.Net.HttpWebRequest]::Create($url)
                $request.Method = 'HEAD'
                $request.AllowAutoRedirect = $false
                $request.UserAgent = 'steerholm'
                try {
                    $response = $request.GetResponse()
                } catch {
                    # PowerShell wraps the WebException; its Response is the
                    # server's answer, if one came.
                    $webError = $_.Exception
                    while ($webError -and -not ($webError -is [System.Net.WebException])) { $webError = $webError.InnerException }
                    $response = if ($webError) { $webError.Response }
                    if (-not $response) {
                        Fail "Could not reach $Releases to find the latest release ($($_.Exception.Message)). Check your connection and try again."
                    }
                }
                $location = $response.Headers['Location']
                $response.Close()
                if (-not $location) { break }
                $url = ([System.Uri]::new([System.Uri]$url, $location)).AbsoluteUri
            }
            if (-not $tag) { Fail "Could not determine the latest release." }
        }

        # An installed Steerholm is updated by `holm update` (which sets
        # STEERHOLM_UPDATE for the installer it runs, with the archive it
        # checked), and never goes back to an older version. Run again for the
        # installed version, this script finishes or repairs the install; an
        # installed one whose version can't be read is repaired. 0.1.x's
        # per-user install is not one: this script moves it to the system
        # install.
        # A 0.1.x per-user install to move is not stopped either: the system
        # install, which someone else on the machine may have made, is updated
        # along with the move.
        $installed = Join-Path $installDir "holm.exe"
        $perUser = Join-Path $env:LOCALAPPDATA "steerholm\bin\holm.exe"
        if ((Test-Path $installed) -and -not $env:STEERHOLM_UPDATE -and -not (Test-Path $perUser)) {
            # Read by its exit code: with "Stop", Windows PowerShell would take
            # any line it writes to stderr for a failure.
            $ErrorActionPreference = "Continue"
            try {
                $version = (& $installed version 2>$null | Out-String).Trim()
                $read = $LASTEXITCODE -eq 0
            } catch { $read = $false }   # one that doesn't start at all
            $ErrorActionPreference = "Stop"
            if ($read -and $version -and $version -ne ($tag -replace '^v', '')) {
                Fail "Steerholm is already installed with version $version. If you want to update it use the holm update command."
            }
        }

        $assetName = "steerholm-$Platform.zip"

        Info "Downloading $tag..."
        try {
            Invoke-WebRequest -Uri "$Releases/download/$tag/$assetName" -OutFile "$tmpDir\release.zip" -UseBasicParsing
        } catch {
            Fail "Could not download $assetName for $tag ($($_.Exception.Message)). Check the version and your connection, and try again."
        }

        # Every release publishes checksums.txt, so a missing one means its
        # download failed or was blocked — exactly when nothing should be
        # installed unverified. Nothing has been stopped or replaced yet.
        try {
            # For an octet-stream response, .Content is a byte[].
            $raw = (Invoke-WebRequest -Uri "$Releases/download/$tag/checksums.txt" -UseBasicParsing).Content
            $checksums = if ($raw -is [byte[]]) { [System.Text.Encoding]::UTF8.GetString($raw) } else { $raw }
        } catch {
            Fail "Could not download checksums.txt for $tag, so the download cannot be verified. Nothing was installed; try again."
        }
        $line = $checksums -split "`n" | Where-Object { $_ -match [regex]::Escape($assetName) } | Select-Object -First 1
        if (-not $line) { Fail "checksums.txt has no entry for $assetName" }
        $expected = (($line -split '\s+') | Where-Object { $_ })[0].ToLower()
        $actual = (Get-FileHash -Algorithm SHA256 "$tmpDir\release.zip").Hash.ToLower()
        if ($expected -ne $actual) { Fail "Checksum verification failed for $assetName" }
        Info "Checksum verified"
    }
    Expand-Archive -Path "$tmpDir\release.zip" -DestinationPath $tmpDir -Force

    # ── The system install ────────────────────────────────────────────
    if (-not (Test-Path $installDir)) { New-Item -ItemType Directory -Path $installDir | Out-Null }
    Remove-Item (Join-Path $installDir "*.old") -Force -ErrorAction SilentlyContinue
    Install-Binary "$tmpDir\holm.exe" "holm.exe"
    Install-Binary "$tmpDir\holmd.exe" "holmd.exe"
    Remove-Item $tmpDir -Recurse -Force

    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    if (($machinePath -split ';') -notcontains $installDir) {
        [Environment]::SetEnvironmentVariable("Path", "$machinePath;$installDir", "Machine")
    }
    if (($env:Path -split ';') -notcontains $installDir) { $env:Path = "$installDir;$env:Path" }
    Info "Installed holm.exe and holmd.exe in $installDir"

    if ($env:STEERHOLM_NO_SERVICE) {
        Info "Skipping the services (STEERHOLM_NO_SERVICE set). Run the daemon with: holm serve"
        Exit-Installer 0
    }
    # The machine: group, folders, services — then the daemon's status.
    $holm = Join-Path $installDir "holm.exe"
    # Without STEERHOLM_CONFIG_DIR, which setup refuses: it sets up the system
    # install, whatever folder a daemon of one's own uses. Put back after: run
    # with iex, this is the person's own session.
    $steerholmConfigDir = $env:STEERHOLM_CONFIG_DIR
    Remove-Item Env:STEERHOLM_CONFIG_DIR -ErrorAction SilentlyContinue
    try { & $holm setup } finally { if ($steerholmConfigDir) { $env:STEERHOLM_CONFIG_DIR = $steerholmConfigDir } }
    Exit-Installer $LASTEXITCODE
} catch {
    $failure = $_
    $signalled = $failure.Exception.Data["SteerholmExit"]
    if ($null -ne $signalled) {
        $exitCode = $signalled
    } else {
        $exitCode = 1
        Write-Host "[x] $($failure.Exception.Message) (install.ps1 line $($failure.InvocationInfo.ScriptLineNumber))" -ForegroundColor Red
    }
}

# Run as a file — `holm update`, `powershell -File` — the exit code is the
# result, and the updater reads it. Run as `irm ... | iex`, the script is part of
# the user's own session: `exit` would close their window, and the message
# explaining what went wrong with it.
if ($PSCommandPath) { exit $exitCode }
$global:LASTEXITCODE = $exitCode
