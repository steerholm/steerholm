#!/usr/bin/env bash
# The Linux system install, end to end, as a person on a real machine: run the
# install script unelevated (it asks for sudo itself), use Steerholm as a member
# of the steerholm group, its servers running as that person, update over the
# running daemon, uninstall keeping the state, then purge.
#
# Env: ARCHIVE (the release tarball), OSNAME, PLATFORM.
set -uo pipefail

AR="allure-results"
mkdir -p "$AR"
BIN=/usr/local/bin/holm
STORE=/var/lib/steerholm
PY="$(command -v python)"
ok=1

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
# As this person with the steerholm group, which a new sign-in would give them.
as_member() { sg steerholm -c "$*"; }
daemon_up() {
  for _ in $(seq 1 30); do
    curl -fsS http://127.0.0.1:4767/healthz 2>/dev/null | grep -q '"service":"steerholm"' && return 0
    sleep 1
  done
  return 1
}
diagnose() {
  systemctl status steerholm steerholm-spawner --no-pager -l 2>&1 | tail -30 || true
  sudo journalctl -u steerholm -u steerholm-spawner --no-pager -n 40 2>&1 || true
}

# ── Install: unelevated, the script asks for sudo ────────────────────
STEERHOLM_LOCAL_ARCHIVE="$ARCHIVE" bash scripts/install.sh
check "install script succeeds" Install test $? = 0
check "holm in /usr/local/bin" Install test -x "$BIN"
check "services active" Install systemctl is-active --quiet steerholm steerholm-spawner
check "store is the service account's alone" Install \
  test "$(sudo stat -c '%U %a' "$STORE")" = "steerholm 700"
check "the person is in the steerholm group" Install \
  bash -c "getent group steerholm | grep -qw '$USER'"
daemon_up; check "daemon answers" Install test $? = 0 || diagnose
# Added to the group by the install: this session does not have it yet.
check "a session from before joining is told to sign in again" Install \
  contains "$("$BIN" list servers 2>&1 | tr -s ' \n' ' ')" "Sign out and back in"

# ── Use it as a member: servers run as the person ────────────────────
TOKEN="$(as_member "'$PY' tests/smoke/scenario.py configure --holm '$BIN'" | sed -n 's/^TOKEN=//p')"
check "configured as a member" Usage test -n "$TOKEN"
python tests/smoke/scenario.py check --url http://127.0.0.1:4767/mcp --token "$TOKEN" \
  --alluredir "$AR" --allure-os "$OSNAME" --allure-suite Usage --allure-name "live usage ($PLATFORM)"
check "live usage" Usage test $? = 0
check "the server runs as its owner" Usage \
  test "$(ps -o user= -p "$(pgrep -f downstream_server.py | head -1)")" = "$USER"
check "the owner is recorded" Usage contains "$(as_member "'$BIN' show server smoke")" "$USER"

sudo useradd --create-home outsider 2>/dev/null
check "a non-member is refused" Usage \
  contains "$(sudo -u outsider "$BIN" list servers 2>&1 | tr -s ' \n' ' ')" "Only members of the steerholm group"

# ── Update over the running daemon ───────────────────────────────────
ino_before="$(stat -c %i "$BIN")"
STEERHOLM_LOCAL_ARCHIVE="$ARCHIVE" bash scripts/install.sh
check "update succeeds" Update test $? = 0
check "binary replaced atomically" Update test "$ino_before" != "$(stat -c %i "$BIN")"
daemon_up; check "daemon back after update" Update test $? = 0 || diagnose
check "state kept" Update contains "$(as_member "'$BIN' list servers")" smoke

# ── Uninstall keeps the state; --purge removes it ────────────────────
bash scripts/uninstall.sh
check "binary and services removed" Uninstall \
  bash -c "! test -e '$BIN' && ! test -e /etc/systemd/system/steerholm.service"
check "state kept" Uninstall sudo test -f "$STORE/config.json"
bash scripts/uninstall.sh --purge
check "purge removes the state and the account" Uninstall \
  bash -c "! sudo test -e '$STORE' && ! getent passwd steerholm >/dev/null"

[ "$ok" = 1 ]
