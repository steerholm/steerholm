#!/usr/bin/env bash
set -euo pipefail

# Run by `holm update` from 0.1.0 or 0.1.1, this script inherits that frozen
# binary's environment. Later releases start it with these undone already.
#
# Which file that updater reads its Python modules from, kept before the unset
# below — see end_old_updater.
OLD_UPDATER_ARCHIVE="${_PYI_ARCHIVE_FILE:-}"
#
# PyInstaller's bookkeeping: with it, a NEW `holm` started from here would take
# itself for a child of the old `holm update` and load the old build's unpacked
# libraries instead of its own.
unset _PYI_ARCHIVE_FILE _PYI_APPLICATION_HOME_DIR _PYI_PARENT_PROCESS_LEVEL \
      _PYI_LINUX_PROCESS_NAME _PYI_SPLASH_IPC
# Its bundled libraries come first on LD_LIBRARY_PATH, so curl and systemctl
# below would load ITS OpenSSL — and fail to load at all where the system's is
# newer (Ubuntu 26.04). Put back what the user had.
case ":${LD_LIBRARY_PATH:-}:" in
    *"/_MEI"*)
        if [ -n "${LD_LIBRARY_PATH_ORIG+x}" ]; then
            export LD_LIBRARY_PATH="$LD_LIBRARY_PATH_ORIG"
        else
            unset LD_LIBRARY_PATH
        fi
        unset LD_LIBRARY_PATH_ORIG
        ;;
esac

REPO="steerholm/steerholm"
PLIST_FILE="${HOME}/Library/LaunchAgents/dev.steerholm.daemon.plist"
INSTALL_DIR="${HOME}/.local/bin"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

info()  { echo -e "${GREEN}[+]${NC} $1"; }
warn()  { echo -e "${YELLOW}[!]${NC} $1"; }
error() { echo -e "${RED}[x]${NC} $1"; exit 1; }

end_old_updater() {
    # Frozen first: from here it cannot run a single instruction.
    kill -STOP "$OLD_UPDATER" 2>/dev/null || return 0
    if [ "$1" -eq 0 ]; then
        # LATEST is the run that downloaded's; under sudo, the one that ran it.
        echo "Updated Steerholm to ${LATEST:-${STEERHOLM_VERSION:-the new version}}."
    fi
    # Its temporary directory, which it would have removed; it holds this script.
    case "$(dirname "$0")" in
        */steerholm-update-*) rm -rf "$(dirname "$0")" ;;
    esac
    # SIGTERM while frozen, then continue: the signal is delivered before it runs
    # anything, and 0.1.0 / 0.1.1 install no handler for it. A process ended by
    # a signal cannot report success, so the shell shows "Terminated" (exit 143)
    # — making it exit 0 would need ptrace, which Ubuntu and macOS forbid
    # against a parent.
    kill -TERM "$OLD_UPDATER" 2>/dev/null || true
    kill -CONT "$OLD_UPDATER" 2>/dev/null || true
}

# ── 1. Detect platform ────────────────────────────────────────────

OS=$(uname -s)
ARCH=$(uname -m)

case "${OS}-${ARCH}" in
    Linux-x86_64)  PLATFORM="linux-x64" ;;
    Darwin-arm64)  PLATFORM="darwin-arm64" ;;
    Darwin-x86_64) PLATFORM="darwin-arm64" ;; # x86_64 Python on Apple Silicon; native Intel Macs unsupported
    *) error "Unsupported platform: ${OS}-${ARCH}" ;;
esac

info "Detected platform: ${PLATFORM}"

# On Linux Steerholm is a system install: this runs as root. Run without it —
# by `holm update`, or by hand — it runs itself again through sudo, with the
# variables it reads (sudo passes on no others).
if [ "$OS" = "Linux" ] && [ "$(id -u)" != 0 ]; then
    [ -f "$0" ] || error "Run it as root: curl -fsSL https://steerholm.ai/install.sh | sudo bash"
    info "Installing for the whole machine: asking for sudo."
    # An update started from 0.1.0 or 0.1.1: see end_old_updater.
    OLD_UPDATER=""
    if [ -n "$OLD_UPDATER_ARCHIVE" ] && [ "$OLD_UPDATER_ARCHIVE" -ef "${INSTALL_DIR}/holm" ]; then
        OLD_UPDATER="$PPID"
    fi
    rc=0
    sudo env ${STEERHOLM_LOCAL_ARCHIVE:+STEERHOLM_LOCAL_ARCHIVE="$STEERHOLM_LOCAL_ARCHIVE"} \
        ${STEERHOLM_VERSION:+STEERHOLM_VERSION="$STEERHOLM_VERSION"} \
        ${STEERHOLM_NO_SERVICE:+STEERHOLM_NO_SERVICE="$STEERHOLM_NO_SERVICE"} \
        bash "$0" || rc=$?
    if [ -n "$OLD_UPDATER" ]; then
        end_old_updater "$rc"
    fi
    exit "$rc"
fi

# ── 2. Obtain release archive (download, or use a local one) ───────

ASSET="steerholm-${PLATFORM}.tar.gz"
TMP_DIR=$(mktemp -d)
# Removed on any exit until step 3 installs the full cleanup, which also has
# daemon state to restore — a failed download or checksum would otherwise leave
# the archive behind.
trap 'rm -rf "${TMP_DIR}"' EXIT

if [ -n "${STEERHOLM_LOCAL_ARCHIVE:-}" ]; then
    # Local-file mode (used for testing): install from a provided archive,
    # no download and no checksum lookup.
    [ -f "$STEERHOLM_LOCAL_ARCHIVE" ] || error "Local archive not found: ${STEERHOLM_LOCAL_ARCHIVE}"
    info "Installing from local archive: ${STEERHOLM_LOCAL_ARCHIVE}"
    cp "$STEERHOLM_LOCAL_ARCHIVE" "${TMP_DIR}/release.tar.gz"
else
    if [ -n "${STEERHOLM_VERSION:-}" ]; then
        LATEST="${STEERHOLM_VERSION}"
    else
        # Not `curl -f`: on a refusal the reason is in the body, which -f
        # discards — the user saw only "curl: (22) ... error: 403".
        API_STATUS=$(curl -sSL -o "${TMP_DIR}/release.json" -w '%{http_code}' \
            "https://api.github.com/repos/${REPO}/releases/latest") \
            || error "Could not reach the release server to find the latest release. Check your connection and try again."
        if [ "$API_STATUS" != "200" ]; then
            # The server's own explanation, up to any parenthetical aside.
            REASON=$(sed -n 's/.*"message"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "${TMP_DIR}/release.json" | head -n 1)
            REASON="${REASON%% (*}"
            REASON="${REASON%.}"
            error "The release server answered ${API_STATUS}${REASON:+: ${REASON}}. Try again later."
        fi
        LATEST=$(grep '"tag_name"' "${TMP_DIR}/release.json" | head -n 1 | sed -E 's/.*"([^"]+)".*/\1/' || true)
    fi
    if [ -z "$LATEST" ]; then
        error "Could not determine latest release."
    fi

    info "Downloading ${LATEST}..."

    DOWNLOAD_URL="https://github.com/${REPO}/releases/download/${LATEST}/${ASSET}"
    CHECKSUM_URL="https://github.com/${REPO}/releases/download/${LATEST}/checksums.txt"

    curl -fsSL "$DOWNLOAD_URL" -o "${TMP_DIR}/release.tar.gz" || error "Download failed. Check https://github.com/${REPO}/releases"

    # ── 2b. Verify checksum ────────────────────────────────────────
    # Every release publishes checksums.txt, so a missing one means its download
    # failed or was blocked — exactly when nothing should be installed unverified.
    # Nothing has been stopped or replaced yet.
    curl -fsSL "$CHECKSUM_URL" -o "${TMP_DIR}/checksums.txt" \
        || error "Could not download checksums.txt for ${LATEST}, so the download cannot be verified. Nothing was installed; try again."
    EXPECTED=$(grep -F "$ASSET" "${TMP_DIR}/checksums.txt" | awk '{print $1}')
    [ -n "$EXPECTED" ] || error "checksums.txt has no entry for ${ASSET}"

    if command -v sha256sum >/dev/null 2>&1; then
        ACTUAL=$(sha256sum "${TMP_DIR}/release.tar.gz" | awk '{print $1}')
    else
        ACTUAL=$(shasum -a 256 "${TMP_DIR}/release.tar.gz" | awk '{print $1}')
    fi

    [ "$EXPECTED" = "$ACTUAL" ] || error "Checksum verification failed for ${ASSET}"
    info "Checksum verified"
fi

tar -xzf "${TMP_DIR}/release.tar.gz" -C "$TMP_DIR"

# ── Linux: the system install ─────────────────────────────────────

if [ "$OS" = "Linux" ]; then
    SYSTEM_BIN="/usr/local/bin/holm"
    # Atomic replace, as below: the running daemon keeps the old file.
    cp "${TMP_DIR}/holm" "${SYSTEM_BIN}.new"
    chmod 755 "${SYSTEM_BIN}.new"
    mv -f "${SYSTEM_BIN}.new" "$SYSTEM_BIN"
    info "Installed holm at ${SYSTEM_BIN}"
    if [ -n "${STEERHOLM_NO_SERVICE:-}" ]; then
        info "Skipping the services (STEERHOLM_NO_SERVICE set). Run the daemon with: holm serve"
        exit 0
    fi
    # The machine: account, group, store, services — then the daemon's status.
    "$SYSTEM_BIN" setup
    exit $?
fi

# ── macOS: a per-user install ─────────────────────────────────────

# ── 3. Stop the daemon ────────────────────────────────────────────

# Stop before swapping the binary, not after. The unit is Restart=on-failure
# with RestartSec=5, so a daemon that exits any time between the swap and the
# restart below comes back up running the NEW binary against state the installer
# has not finished preparing. Windows already had to do this (it cannot replace
# a running executable); Linux and macOS get the same ordering here.

# Is a Steerholm daemon answering? Checks the service signature, not just "some
# 2xx on 4767" — /healthz reports `"service":"steerholm"` precisely so a
# different process holding the port is not a false positive. Bounded: a daemon
# wedged mid-shutdown can accept the connection and never reply, and an un-timed
# probe would hang the installer here with the daemon stopped and the binary
# not yet swapped.
steerholm_up() {
    curl -fsS --connect-timeout 1 --max-time 2 \
        "http://127.0.0.1:4767/healthz" 2>/dev/null | grep -q '"service":"steerholm"'
}

# Wait for it to go away. `launchctl unload` returns before the job's processes
# exit, so this is what makes the stop actually synchronous on macOS.
drain_daemon() {
    if ! command -v curl >/dev/null 2>&1; then
        warn "curl not available; cannot confirm the daemon stopped."
        return 0
    fi
    i=0
    while [ "$i" -lt 20 ]; do
        steerholm_up || return 0
        sleep 0.5 2>/dev/null || sleep 1   # fractional sleep is not universal
        i=$((i + 1))
    done
    return 1
}

# `systemctl restart` and `launchctl load` both return before the daemon has
# bound the port, and can return 0 on a unit that immediately fails. Step 3 took
# the daemon down deliberately, so claiming it is back without looking would end
# the install with no daemon and a message saying otherwise.
confirm_daemon_started() {
    i=0
    while [ "$i" -lt 20 ]; do
        if steerholm_up; then
            info "Daemon started on 127.0.0.1:4767"
            return 0
        fi
        sleep 0.5 2>/dev/null || sleep 1
        i=$((i + 1))
    done
    warn "Daemon did not answer on 127.0.0.1:4767 within 10s."
    # It upgrades the stored data before it opens its port, and says in its log
    # if that failed. Show the end of it rather than make the user go looking.
    if [ -f "${HOME}/.steerholm/daemon.log" ]; then
        tail -n 10 "${HOME}/.steerholm/daemon.log" 2>/dev/null || true
    fi
    warn "Check it with: holm status"
}

start_daemon() {
    if [ -f "$PLIST_FILE" ]; then
        launchctl load "$PLIST_FILE" 2>/dev/null || true
    fi
}

# Deliberately NOT gated on STEERHOLM_NO_SERVICE: that flag means "do not
# register a service", not "nothing is running". A daemon from an earlier
# install would otherwise have its binary swapped underneath it and never be
# restarted. install.ps1 orders it the same way, for the same reason.
stop_daemon() {
    # The service manager directly, not the installed `holm stop`: that is the
    # OLD binary, which re-applies its bundled libraries before calling
    # systemctl — the failure the top of this script undoes for itself.
    if [ -f "$PLIST_FILE" ]; then
        launchctl unload "$PLIST_FILE" 2>/dev/null || true
    fi
    DAEMON_STOPPED=1
    if ! drain_daemon; then
        warn "A Steerholm daemon is still answering on 127.0.0.1:4767."
        warn "Stop it (\`holm stop\`, or kill the process) and re-run this installer."
        exit 1
    fi
}

DAEMON_STOPPED=0
INSTALL_DONE=0
BINARY_SWAPPED=0

# `holm update` from 0.1.0 or 0.1.1 is a frozen binary that reads each Python
# module from its own file, by path, the first time it imports it. Once this
# script swaps that file, the updater's next import — printing its last line,
# or reporting an error — reads the NEW build at the old one's offsets and dies
# with zlib.error. So that nothing of the old binary runs once the new one is in
# place, this script reports for it and ends it as its own last act.
#
# 0.1.2 and later strip PyInstaller's variables before running the installer and
# exit cleanly on their own, so this only ever matches an update started from
# 0.1.0 or 0.1.1. Kept for as long as anyone may update from those.
OLD_UPDATER=""
if [ -n "$OLD_UPDATER_ARCHIVE" ] && [ "$OLD_UPDATER_ARCHIVE" -ef "${INSTALL_DIR}/holm" ]; then
    OLD_UPDATER="$PPID"
fi

# The daemon is deliberately down from here until step 5 starts it again. Any
# abort in between — disk full, read-only HOME, Ctrl-C — would otherwise leave
# the machine with no daemon and no message saying so.
cleanup() {
    rc=$?
    rm -rf "${TMP_DIR}"
    if [ "$rc" -ne 0 ] && [ "$DAEMON_STOPPED" = 1 ] && [ "$INSTALL_DONE" = 0 ]; then
        warn "Install did not complete; restarting the daemon it stopped."
        start_daemon
    fi
    if [ -n "$OLD_UPDATER" ] && [ "$BINARY_SWAPPED" = 1 ]; then
        end_old_updater "$rc"
    fi
}
trap cleanup EXIT

stop_daemon


# ── 4. Install binaries ───────────────────────────────────────────

mkdir -p "$INSTALL_DIR"
# Atomic replace: write to a temp name in the same dir, then rename over the
# target. An in-place `cp` fails with "text file busy" on Linux (and can crash
# the running process on macOS) when the binary is already executing — which it
# is during `holm update`, where both the daemon and the updater run this file.
# A rename swaps the directory entry; running processes keep the old inode for
# their code — but not for the Python modules a frozen build reopens BY PATH,
# which is what end_old_updater is for.
cp "${TMP_DIR}/holm" "${INSTALL_DIR}/holm.new"
chmod +x "${INSTALL_DIR}/holm.new"
mv -f "${INSTALL_DIR}/holm.new" "${INSTALL_DIR}/holm"
BINARY_SWAPPED=1

# Check PATH
if ! echo "$PATH" | grep -q "$INSTALL_DIR"; then
    warn "${INSTALL_DIR} is not in your PATH. Add it:"
    echo "  export PATH=\"${INSTALL_DIR}:\$PATH\""
fi

HOLM_BIN="${INSTALL_DIR}/holm"
info "Installed holm at ${HOLM_BIN}"

# ── 5. Register service ───────────────────────────────────────────

if [ -n "${STEERHOLM_NO_SERVICE:-}" ]; then
    info "Skipping service registration (STEERHOLM_NO_SERVICE set)."
    info "Run the daemon manually with: holm serve"
    echo ""
    info "Installation complete."
    INSTALL_DONE=1
    exit 0
fi

if [ "$OS" = "Darwin" ]; then
    PLIST_DIR=$(dirname "$PLIST_FILE")

    mkdir -p "$PLIST_DIR"

    LOG_DIR="${HOME}/.steerholm"
    mkdir -p "$LOG_DIR"

    cat > "$PLIST_FILE" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>dev.steerholm.daemon</string>
    <key>ProgramArguments</key>
    <array>
        <string>${HOLM_BIN}</string>
        <string>serve</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/daemon.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/daemon.log</string>
</dict>
</plist>
EOF

    # Unload again: the plist was just rewritten and launchd caches the old
    # definition. This is a second teardown, so drain again — `launchctl unload`
    # returns before the job's processes exit, and loading while the old one
    # still holds 4767 makes the new agent fail to bind and launchd throttle it.
    launchctl unload "$PLIST_FILE" 2>/dev/null || true
    drain_daemon || warn "Old daemon still answering; the reload may fail to bind."
    launchctl load "$PLIST_FILE"

    info "Registered launchd agent"
    confirm_daemon_started
fi

echo ""
info "Manage with:"
echo "  holm status"
echo "  holm stop"
echo "  holm start"
echo ""
info "Installation complete."

INSTALL_DONE=1
