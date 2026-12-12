#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="steerholm"
INSTALL_DIR="${HOME}/.local/bin"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

info()  { echo -e "${GREEN}[+]${NC} $1"; }

OS=$(uname -s)

# ── Linux: the system install ─────────────────────────────────────
# Removes the services and the binary. The state (/var/lib/steerholm), the
# environment file, and the account and group that own them are kept, so a
# later install finds everything as it was; --purge removes them too.

if [ "$OS" = "Linux" ]; then
    PURGE=""
    [ "${1:-}" = "--purge" ] && PURGE=1
    if [ "$(id -u)" != 0 ]; then
        [ -f "$0" ] || { echo "Run it as root: curl -fsSL https://steerholm.ai/uninstall.sh | sudo bash" >&2; exit 1; }
        exec sudo bash "$0" "$@"
    fi
    systemctl disable --now steerholm.service steerholm-spawner.service 2>/dev/null || true
    rm -f /etc/systemd/system/steerholm.service /etc/systemd/system/steerholm-spawner.service
    systemctl daemon-reload
    rm -f /etc/tmpfiles.d/steerholm.conf
    rm -rf /run/steerholm
    rm -f /usr/local/bin/holm
    info "Removed the services and the binary."
    if [ -n "$PURGE" ]; then
        rm -rf /var/lib/steerholm /etc/steerholm
        userdel steerholm 2>/dev/null || true
        groupdel steerholm 2>/dev/null || true
        info "Removed the state, the environment file, and the steerholm account and group."
    else
        info "Kept the state at /var/lib/steerholm. Remove it with: uninstall.sh --purge"
    fi
    info "Uninstall complete."
    exit 0
fi

# ── macOS: a per-user install ─────────────────────────────────────

if [ "$OS" = "Darwin" ]; then
    PLIST_FILE="${HOME}/Library/LaunchAgents/dev.steerholm.daemon.plist"
    if [ -f "$PLIST_FILE" ]; then
        launchctl unload "$PLIST_FILE" 2>/dev/null || true
        rm -f "$PLIST_FILE"
        info "Removed launchd agent."
    fi
fi

# ── 2. Remove binaries ────────────────────────────────────────────

rm -f "${INSTALL_DIR}/holm"
info "Removed binaries."

info "Uninstall complete."
info "Config files remain at ~/.steerholm — delete manually if desired."
