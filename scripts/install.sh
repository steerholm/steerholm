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

# Every lookup and download goes through releases.steerholm.ai, which
# redirects to the files.
RELEASES="https://releases.steerholm.ai"
# Where the per-user install of 0.1.x put it: see end_old_updater.
INSTALL_DIR="${HOME}/.local/bin"
# A folder of root's own: the root spawner runs it, and /usr/local/bin can be
# a person's (Homebrew on Intel Macs). /usr/local/bin/holm links to it.
SYSTEM_BIN="/usr/local/steerholm/holm"
LINK="/usr/local/bin/holm"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

info()  { echo -e "${GREEN}[+]${NC} $1"; }
warn()  { echo -e "${YELLOW}[!]${NC} $1"; }
error() { echo -e "${RED}[x]${NC} $1"; exit 1; }

# Succeeds when version $1 is older than $2, ordered as holm orders them
# (updater._version_key): by X.Y.Z, then a pre-release (-label.N) before its
# release, then a build from main (+dev) just after what it is built from.
# Either one not like that: not older.
is_older() {
    local re='^v?([0-9]+)\.([0-9]+)\.([0-9]+)(-([a-z]+)\.([0-9]+))?(\+.*)?$' a b i
    [[ $1 =~ $re ]] || return 1
    a=("${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}" 1 "${BASH_REMATCH[5]}" "${BASH_REMATCH[6]:-0}" 0)
    [ -z "${BASH_REMATCH[4]}" ] || a[3]=0
    [ -z "${BASH_REMATCH[7]}" ] || a[6]=1
    [[ $2 =~ $re ]] || return 1
    b=("${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}" 1 "${BASH_REMATCH[5]}" "${BASH_REMATCH[6]:-0}" 0)
    [ -z "${BASH_REMATCH[4]}" ] || b[3]=0
    [ -z "${BASH_REMATCH[7]}" ] || b[6]=1
    for i in 0 1 2 3 4 5 6; do
        if [ "$i" = 4 ]; then           # the label, by name: alpha < beta < rc
            [[ ${a[4]} < ${b[4]} ]] && return 0
            [[ ${a[4]} > ${b[4]} ]] && return 1
        else
            (( 10#${a[i]} < 10#${b[i]} )) && return 0
            (( 10#${a[i]} > 10#${b[i]} )) && return 1
        fi
    done
    return 1
}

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

# Steerholm is a system install: this runs as root. Run without it — by `holm
# update`, or by hand — it runs itself again through sudo, with the variables
# it reads (sudo passes on no others).
if [ "$(id -u)" != 0 ]; then
    [ -f "$0" ] || error "Run it as root: curl -fsSL https://releases.steerholm.ai/download/latest/install.sh | sudo bash"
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
# Removed on any exit: a failed download or checksum would otherwise leave the
# archive behind.
# With what a failed run leaves beside the binary and the link (a stray
# holm.new on PATH).
trap 'rm -rf "${TMP_DIR}"; rm -f ${SYSTEM_BIN:+"${SYSTEM_BIN}.new"} ${LINK:+"${LINK}.new"} 2>/dev/null' EXIT

if [ -n "${STEERHOLM_LOCAL_ARCHIVE:-}" ]; then
    # An archive already checked: `holm update` checks it against the signed
    # checksums.txt first, and tests pass one. No download, no checksum lookup.
    [ -f "$STEERHOLM_LOCAL_ARCHIVE" ] || error "Local archive not found: ${STEERHOLM_LOCAL_ARCHIVE}"
    info "Installing from local archive: ${STEERHOLM_LOCAL_ARCHIVE}"
    cp "$STEERHOLM_LOCAL_ARCHIVE" "${TMP_DIR}/release.tar.gz"
else
    if [ -n "${STEERHOLM_VERSION:-}" ]; then
        LATEST="v${STEERHOLM_VERSION#v}"
    else
        # releases.steerholm.ai/download/latest/checksums.txt redirects to
        # GitHub, which redirects to the same file under the latest release's
        # tag. Followed one hop at a time, with HEAD, until an address names
        # the tag: the file itself is not needed.
        LATEST=""
        URL="${RELEASES}/download/latest/checksums.txt"
        # At most 5 redirects, as holm's own lookup.
        for _ in 1 2 3 4 5 6; do
            case "$URL" in
                */releases/download/*/checksums.txt)
                    LATEST="${URL%/checksums.txt}"; LATEST="${LATEST##*/}"; break ;;
            esac
            URL=$(curl -sSI -o /dev/null -w '%{redirect_url}' "$URL") \
                || error "Could not reach ${RELEASES} to find the latest release. Check your connection and try again."
            [ -n "$URL" ] || break
        done
    fi
    if [ -z "$LATEST" ]; then
        error "Could not determine the latest release."
    fi

    # Steerholm never goes back to an older version, as `holm update` does: its
    # stored data may already be in a newer format. The same version installs
    # again (finishing or repairing an install), and so does one whose version
    # can't be read.
    if [ -e "$SYSTEM_BIN" ]; then
        INSTALLED=$("$SYSTEM_BIN" version 2>/dev/null) || INSTALLED=""
        if is_older "$LATEST" "$INSTALLED"; then
            error "${LATEST} is older than the installed ${INSTALLED}, and Steerholm does not go back to an older version."
        fi
    fi

    info "Downloading ${LATEST}..."

    DOWNLOAD_URL="${RELEASES}/download/${LATEST}/${ASSET}"
    CHECKSUM_URL="${RELEASES}/download/${LATEST}/checksums.txt"

    curl -fsSL "$DOWNLOAD_URL" -o "${TMP_DIR}/release.tar.gz" || error "Could not download ${ASSET} for ${LATEST}. Check the version and your connection, and try again."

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

# ── The system install ────────────────────────────────────────────

# Atomic replace: the running daemon keeps the old file.
mkdir -p "$(dirname "$SYSTEM_BIN")" "$(dirname "$LINK")"
chown root "$(dirname "$SYSTEM_BIN")"
chmod 755 "$(dirname "$SYSTEM_BIN")"
cp "${TMP_DIR}/holm" "${SYSTEM_BIN}.new"
chmod 755 "${SYSTEM_BIN}.new"
mv -f "${SYSTEM_BIN}.new" "$SYSTEM_BIN"
# Made aside, then renamed over the old one: never a moment without holm.
# -T (GNU) / -h (BSD): replace the old link itself, not follow it.
ln -sfn "$SYSTEM_BIN" "${LINK}.new"
if [ "$OS" = Darwin ]; then mv -fh "${LINK}.new" "$LINK"; else mv -fT "${LINK}.new" "$LINK"; fi
info "Installed holm at ${SYSTEM_BIN}, linked from ${LINK}"
if [ -n "${STEERHOLM_NO_SERVICE:-}" ]; then
    info "Skipping the services (STEERHOLM_NO_SERVICE set). Run the daemon with: holm serve"
    exit 0
fi
# The machine: account, group, store, services — then the daemon's status.
# Without STEERHOLM_CONFIG_DIR, which setup refuses: it sets up the system
# install, whatever folder a daemon of one's own uses.
env -u STEERHOLM_CONFIG_DIR "$SYSTEM_BIN" setup
