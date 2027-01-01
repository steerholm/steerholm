#!/usr/bin/env bash
# The system install, end to end, as a person on a real machine (Linux or
# macOS): run the install script unelevated (it asks for sudo itself), use
# Steerholm as a member of the steerholm group, its servers running as that
# person, update over the running daemon, uninstall keeping the state, then
# purge.
#
# Env: ARCHIVE (the release tarball), OSNAME (Linux | macOS), PLATFORM.
set -uo pipefail

AR="allure-results"
mkdir -p "$AR"
BIN=/usr/local/bin/holm                 # a link to the file in root's folder
REAL=/usr/local/steerholm/holm
PY="$(command -v python)"
ok=1

if [ "$OSNAME" = Linux ]; then
  STORE=/var/lib/steerholm
  RUNTIME=/run/steerholm
  ACCOUNT=steerholm
  SERVICE_FILES=(/etc/systemd/system/steerholm.service /etc/systemd/system/steerholm-spawner.service)
  PURGED=(/etc/steerholm)
  # Each on its own: with several units, is-active succeeds if any one is.
  services_run() {
    for unit in steerholm steerholm-spawner; do systemctl is-active --quiet "$unit" || return 1; done
  }
  owner_and_mode() { sudo stat -c '%U %a' "$1"; }
  inode() { stat -c %i "$1"; }
  daemon_pid() { systemctl show -p MainPID --value steerholm; }
  is_member() { local g; g="$(getent group steerholm)" && grep -qw "$USER" <<<"$g"; }
  group_exists() { getent group steerholm >/dev/null; }
  # As this person with the steerholm group, which a new sign-in would give them.
  as_member() { sg steerholm -c "$*"; }
  add_outsider() { sudo useradd --create-home outsider 2>/dev/null; id outsider >/dev/null || echo "could not create the outsider account"; }
  diagnose() {
    systemctl status steerholm steerholm-spawner --no-pager -l 2>&1 | tail -30 || true
    sudo journalctl -u steerholm -u steerholm-spawner --no-pager -n 40 2>&1 || true
  }
else
  STORE="/Library/Application Support/Steerholm"
  RUNTIME=/var/run/steerholm
  ACCOUNT=_steerholm
  SERVICE_FILES=(/Library/LaunchDaemons/dev.steerholm.daemon.plist /Library/LaunchDaemons/dev.steerholm.spawner.plist)
  PURGED=(/etc/steerholm /Library/Logs/Steerholm)
  services_run() {
    local shown
    for label in dev.steerholm.daemon dev.steerholm.spawner; do
      # Captured first: grep -q ending the pipe early fails it under pipefail.
      shown="$(sudo launchctl print "system/$label" 2>/dev/null)" || return 1
      contains "$shown" "state = running" || return 1
    done
  }
  owner_and_mode() { sudo stat -f '%Su %Lp' "$1"; }
  inode() { stat -f %i "$1"; }
  daemon_pid() {
    local shown
    shown="$(sudo launchctl print system/dev.steerholm.daemon 2>/dev/null)" || return 0
    awk '$1 == "pid" { print $3; exit }' <<<"$shown"
  }
  is_member() { dseditgroup -o checkmember -m "$USER" steerholm >/dev/null; }
  group_exists() { dscl . -read /Groups/steerholm >/dev/null 2>&1; }
  # macOS resolves group membership as it is used: no new sign-in needed.
  as_member() { bash -c "$*"; }
  add_outsider() {
    sudo sysadminctl -addUser outsider -password 'Outs1der-pw' >/dev/null 2>&1
    id outsider >/dev/null || echo "could not create the outsider account"
  }
  diagnose() {
    for label in dev.steerholm.spawner dev.steerholm.daemon; do
      sudo launchctl print "system/$label" 2>&1 | head -30 || true
    done
    sudo tail -n 40 /Library/Logs/Steerholm/spawner/spawner.log /Library/Logs/Steerholm/spawner/spawner.err /Library/Logs/Steerholm/daemon.err /Library/Logs/Steerholm/daemon/daemon.log 2>&1 || true
  }
fi

emit() { # name suite status
  python tests/smoke/scenario.py emit --alluredir "$AR" \
    --allure-os "$OSNAME" --allure-suite "$2" --allure-name "$1" --status "$3" || true
}
check() { # name suite condition...
  local name="$1" suite="$2"; shift 2
  if "$@"; then emit "$name ($PLATFORM)" "$suite" passed
  else emit "$name ($PLATFORM)" "$suite" failed; echo "FAILED: $name"; ok=0; return 1; fi
}
contains() { grep -q -- "$2" <<<"$1"; }
# -L too: -e follows a link, and misses one left dangling.
none_exist() { for f; do sudo test -e "$f" -o -L "$f" && return 1; done; return 0; }
daemon_up() {
  local health
  for _ in $(seq 1 30); do
    health="$(curl -fsS http://127.0.0.1:4767/healthz 2>/dev/null)" &&
      contains "$health" '"service":"steerholm"' && return 0
    sleep 1
  done
  return 1
}
# A server the system spawner started (its parent), running as this person:
# polled, as the spawner starts it when the daemon reconciles.
spawned_as_person() {
  local pid parent
  for _ in $(seq 1 30); do
    for pid in $(pgrep -f downstream_server.py); do
      # With sudo: macOS shows another account's arguments to root alone.
      parent="$(sudo ps -o command= -p "$(ps -o ppid= -p "$pid" | tr -d ' ')")"
      contains "$parent" " spawner --daemon-account" &&
        [ "$(ps -o user= -p "$pid" | tr -d ' ')" = "$USER" ] && return 0
    done
    sleep 1
  done
  return 1
}

# ── The built binary runs ────────────────────────────────────────────
built="$(mktemp -d)"
tar -xzf "$ARCHIVE" -C "$built"
check "built binary runs" Build "$built/holm" version

# ── Install: unelevated, the script asks for sudo ────────────────────
STEERHOLM_LOCAL_ARCHIVE="$ARCHIVE" bash scripts/install.sh
check "install script succeeds" Install test $? = 0
check "holm in /usr/local/bin" Install test -x "$BIN"
check "it links to holm in root's folder" Install test "$(readlink "$BIN")" = "$REAL"
check "holm's folder is root's" Install test "$(owner_and_mode "$(dirname "$REAL")")" = "root 755"
check "services running" Install services_run || diagnose
check "store is the service account's alone" Install \
  test "$(owner_and_mode "$STORE")" = "$ACCOUNT 700"
check "the runtime folder is root's" Install \
  test "$(owner_and_mode "$RUNTIME")" = "root 750"
check "the daemon's socket folder is the service account's" Install \
  test "$(owner_and_mode "$RUNTIME/daemon")" = "$ACCOUNT 750"
check "the person is in the steerholm group" Install is_member
daemon_up; check "daemon answers" Install test $? = 0 || diagnose
check "the daemon's socket is in it" Install sudo test -S "$RUNTIME/daemon/admin.sock"
if [ "$OSNAME" = Linux ]; then
  # Added to the group by the install: this session does not have it yet.
  check "a session from before joining is told to sign in again" Install \
    contains "$("$BIN" list servers 2>&1 | tr -s ' \n' ' ')" "Sign out and back in"
else
  check "a session from before joining can use it at once" Install "$BIN" list servers
  check "the daemon logs to its file" Install sudo test -s /Library/Logs/Steerholm/daemon/daemon.log
fi

# ── Use it as a member: servers run as the person ────────────────────
TOKEN="$(as_member "'$PY' tests/smoke/scenario.py configure --holm '$BIN'" | sed -n 's/^TOKEN=//p')"
check "configured as a member" Usage test -n "$TOKEN"
python tests/smoke/scenario.py check --url http://127.0.0.1:4767/mcp --token "$TOKEN" \
  --alluredir "$AR" --allure-os "$OSNAME" --allure-suite Usage --allure-name "live usage ($PLATFORM)"
check "live usage" Usage test $? = 0
check "the server runs as its owner" Usage spawned_as_person
# The Owner line itself: $USER is also in the server's command path.
check "the owner is recorded" Usage \
  grep -qE "^Owner: $USER( |\$)" <<<"$(as_member "'$BIN' show server smoke")"

add_outsider
check "a non-member is refused" Usage \
  contains "$(sudo -u outsider "$BIN" list servers 2>&1 | tr -s ' \n' ' ')" "Only members of the steerholm group"

# ── Stop and start, as the person (holm asks for sudo) ───────────────
"$BIN" stop
check "holm stop succeeds" Service test $? = 0
check "holm stop stops it" Service bash -c "! curl -fsS http://127.0.0.1:4767/healthz"
said="$(as_member "'$BIN' status" 2>&1)"; rc=$?
check "holm status says so" Service test "$rc/$said" = "3/Daemon is not running."
as_member "'$BIN' start"
check "holm start succeeds" Service test $? = 0
daemon_up; check "holm start starts it" Service test $? = 0 || diagnose
if [ "$OSNAME" = Linux ]; then
  # Kept out by the OS: the service runs it, the daemon cannot be checked.
  said="$("$BIN" start 2>&1)"; rc=$?
  check "holm start in a session from before joining cannot check it" Service test "$rc" = 4
  check "holm start there is told to sign in again" Service \
    contains "$(tr -s ' \n' ' ' <<<"$said")" "Sign out and back in"
fi
said="$(as_member "'$BIN' status" 2>&1)"; rc=$?
check "holm status says it runs" Service test "$rc/$said" = "0/Daemon is running."
if [ "$OSNAME" = macOS ]; then
  # Started and not answering: the daemon restarted while the spawner is gone,
  # its start waiting for it. What launchd shows a member, read as them.
  sudo launchctl bootout system/dev.steerholm.spawner
  # bootout can return while the job is still ending: gone, and its socket.
  spawner_gone() {
    for _ in $(seq 300); do
      sudo launchctl print system/dev.steerholm.spawner >/dev/null 2>&1 ||
        sudo test -e "$RUNTIME/spawner.sock" || return 0
      sleep 0.1
    done
    return 1
  }
  check "the spawner stops" Service spawner_gone || diagnose
  sudo launchctl kickstart -k system/dev.steerholm.daemon
  not_answering() {
    local said rc
    for _ in $(seq 1 30); do
      said="$(as_member "'$BIN' status" 2>&1 | tr -s ' \n' ' ')"; rc=$?
      [ "$rc" = 1 ] && contains "$said" "Daemon is running but not answering." && return 0
      sleep 1
    done
    echo "$rc: $said"; return 1
  }
  check "holm status says it runs but does not answer" Service not_answering || diagnose
  "$BIN" start
  daemon_up; check "holm start brings it back" Service test $? = 0 || diagnose
fi

# ── Another version by hand: refused, nothing touched ────────────────
# A real older release, as someone going back by hand would ask for (this
# build is <release>+dev): changing versions is holm update's, and it never
# goes back.
ino_before="$(inode "$REAL")"; pid_before="$(daemon_pid)"
check "the daemon's process is known" Reinstall test -n "$pid_before"
rc=0; said="$(STEERHOLM_VERSION=v0.1.2 bash scripts/install.sh 2>&1)" || rc=$?
echo "$said"
check "another version is refused" Reinstall test "$rc" != 0
check "it says to use holm update" Reinstall contains "$said" "use the holm update command"
check "the binary is untouched" Reinstall test "$ino_before" = "$(inode "$REAL")"
check "the daemon was not restarted" Reinstall test "$pid_before" = "$(daemon_pid)"

# ── An archive by hand: installs again ───────────────────────────────
STEERHOLM_LOCAL_ARCHIVE="$ARCHIVE" bash scripts/install.sh
check "an archive by hand installs again" Reinstall test $? = 0
daemon_up; check "the daemon is back" Reinstall test $? = 0 || diagnose
check "state kept" Reinstall contains "$(as_member "'$BIN' list servers")" smoke

# ── Update over the running daemon, as holm update runs the installer ─
ino_before="$(inode "$REAL")"
STEERHOLM_LOCAL_ARCHIVE="$ARCHIVE" STEERHOLM_UPDATE=1 bash scripts/install.sh
check "update succeeds" Update test $? = 0
check "binary replaced atomically" Update test "$ino_before" != "$(inode "$REAL")"
daemon_up; check "daemon back after update" Update test $? = 0 || diagnose
check "state kept" Update contains "$(as_member "'$BIN' list servers")" smoke

# ── Uninstall keeps the state; --purge removes it ────────────────────
bash scripts/uninstall.sh
check "binary and services removed" Uninstall none_exist "$BIN" "$(dirname "$REAL")" "${SERVICE_FILES[@]}"
check "nothing answers" Uninstall bash -c "! curl -fsS http://127.0.0.1:4767/healthz"
check "state kept" Uninstall sudo test -f "$STORE/config.json"
bash scripts/uninstall.sh --purge
account_gone() { ! id "$ACCOUNT" >/dev/null 2>&1 && ! group_exists; }
check "purge removes the account and the group" Uninstall account_gone
check "purge removes the state, the environment file and the logs" Uninstall none_exist "$STORE" "${PURGED[@]}"

[ "$ok" = 1 ]
