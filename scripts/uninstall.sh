#!/usr/bin/env bash
set -euo pipefail

# Removes the services and the binary. The state, the environment file, and the
# account and group that own them are kept, so a later install finds
# everything as it was; --purge removes them too.

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

info()  { echo -e "${GREEN}[+]${NC} $1"; }
error() { echo -e "${RED}[x]${NC} $1" >&2; exit 1; }

OS=$(uname -s)
PURGE=""
[ "${1:-}" = "--purge" ] && PURGE=1
case "$OS" in
    Linux)
        STORE=/var/lib/steerholm; SERVICE=/etc/systemd/system/steerholm.service
        PER_USER="systemctl --user disable --now steerholm; rm ~/.config/systemd/user/steerholm.service ~/.local/bin/holm" ;;
    Darwin)
        STORE="/Library/Application Support/Steerholm"; SERVICE=/Library/LaunchDaemons/dev.steerholm.daemon.plist
        PER_USER="launchctl bootout gui/\$(id -u) ~/Library/LaunchAgents/dev.steerholm.daemon.plist; rm ~/Library/LaunchAgents/dev.steerholm.daemon.plist ~/.local/bin/holm" ;;
    *) error "Unsupported platform: ${OS}" ;;
esac
BIN=/usr/local/steerholm/holm
LINK=/usr/local/bin/holm
# A per-user install (0.1.x) is not this script's: the install retires it.
if [ ! -e "$SERVICE" ] && [ ! -e "$BIN" ] && [ ! -e "$LINK" ] && [ ! -e "$STORE" ]; then
    error "No system install of Steerholm here. A per-user install (0.1.x) is removed, as you, with:
    ${PER_USER}
Its state stays in ~/.steerholm."
fi
if [ "$(id -u)" != 0 ]; then
    [ -f "$0" ] || error "Run it as root: curl -fsSL https://releases.steerholm.ai/download/latest/uninstall.sh | sudo bash"
    exec sudo bash "$0" "$@"
fi

case "$OS" in
    Linux)
        systemctl disable --now steerholm.service steerholm-spawner.service 2>/dev/null || true
        rm -f /etc/systemd/system/steerholm.service /etc/systemd/system/steerholm-spawner.service
        rm -f /etc/tmpfiles.d/steerholm.conf
        systemctl daemon-reload
        rm -rf /run/steerholm
        ;;
    Darwin)
        for job in "dev.steerholm.daemon serve" "dev.steerholm.spawner spawner"; do
            read -r label command <<<"$job"
            launchctl bootout "system/$label" 2>/dev/null || true
            # launchd drops the job before its process has ended: wait for it.
            for _ in $(seq 300); do
                pgrep -f "^${BIN} ${command}( |\$)" >/dev/null || break
                sleep 0.1
            done
            rm -f "/Library/LaunchDaemons/$label.plist"
        done
        rm -rf /var/run/steerholm
        ;;
esac
rm -f "$LINK" "${LINK}.new"
rm -rf "$(dirname "$BIN")"
info "Removed the services and the binary."

if [ -n "$PURGE" ]; then
    rm -rf "$STORE" /etc/steerholm
    if [ "$OS" = Linux ]; then
        userdel steerholm 2>/dev/null || true
        groupdel steerholm 2>/dev/null || true
        removed="the state, the environment file, and the steerholm account and group. The daemon's lines in the system journal stay"
    else
        rm -rf /Library/Logs/Steerholm
        dscl . -delete /Users/_steerholm 2>/dev/null || true
        dseditgroup -o delete steerholm 2>/dev/null || true
        dscacheutil -flushcache
        removed="the state, the logs, the environment file, and the steerholm account and group"
    fi
    info "Removed ${removed}."
else
    info "Kept the state at ${STORE}. Remove it with: uninstall.sh --purge"
fi
info "Uninstall complete."
