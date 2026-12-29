#!/usr/bin/env bash
# A person's per-user install of a released version, in use, upgraded to this
# build the way they would do it — then checked: their servers, agents, owners
# and grants are in the system install, their old daemon and binary are gone,
# and an agent key from 0.1.2 still works (older ones were in their keyring).
#
# The release they upgrade to is served by a stand-in for GitHub
# (github_standin.py): every released updater is pinned to github.com, and the
# scripts and later updaters go through steerholm.ai and releases.steerholm.ai.
#
# Env: VERSION (0.1.0 | 0.1.1 | 0.1.2), ROUTE (update: their `holm update`;
#      script: the documented `curl … | sudo bash`), ARCHIVE (this build),
#      OSNAME (Linux | macOS), PLATFORM. Needs passwordless sudo.
set -uo pipefail

AR="allure-results"
mkdir -p "$AR"
REPO=steerholm/steerholm
TAG=v9.9.9
OLD="$HOME/.local/bin/holm"
NEW=/usr/local/bin/holm
PY="$(command -v python3)"
NAME="from $VERSION via $ROUTE ($PLATFORM)"
ok=1

emit() { python3 tests/smoke/scenario.py emit --alluredir "$AR" --allure-os "$OSNAME" \
  --allure-suite Upgrade --allure-name "$1 $NAME" --status "$2" || true; }
check() {
  local name="$1"; shift
  if "$@"; then emit "$name" passed; else emit "$name" failed; echo "FAILED: $name"; ok=0; return 1; fi
}
contains() { grep -q -- "$2" <<<"$1"; }
old_daemon_up() {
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

if [ "$OSNAME" = Linux ]; then
  PER_USER_SERVICE="$HOME/.config/systemd/user/steerholm.service"
  ACCOUNT=steerholm
  # By its load state: a manager it cannot reach fails, not reads as gone.
  per_user_daemon_loaded() {
    local state
    state=$(systemctl --user show -p LoadState --value steerholm) || exit 1
    [ "$state" != not-found ]
  }
  port_holders() { sudo ss -ltnpH 'sport = :4767' | grep -o 'pid=[0-9]*' | cut -d= -f2; }
  as_member() { sg steerholm -c "$*"; }
  # Each on its own: with several units, is-active succeeds if any one is.
  services_run() {
    for unit in steerholm steerholm-spawner; do systemctl is-active --quiet "$unit" || return 1; done
  }
  # 0.1.0 and 0.1.1 cannot add an agent without a desktop keyring.
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq gnome-keyring dbus-x11 >/dev/null
  export XDG_RUNTIME_DIR="/run/user/$(id -u)"
  sudo loginctl enable-linger "$USER"
  for _ in $(seq 1 20); do [ -S "$XDG_RUNTIME_DIR/systemd/private" ] && break; sleep 0.5; done
  with_keyring() {
    dbus-run-session -- bash -c 'echo pw | gnome-keyring-daemon --unlock --components=secrets >/dev/null; "$@"' _ "$@"
  }
  sha256() { sha256sum "$@"; }
  diagnose() {
    systemctl status steerholm steerholm-spawner --no-pager -l 2>&1 | tail -30 || true
    sudo journalctl -u steerholm -u steerholm-spawner --no-pager -n 60 2>&1 || true
  }
  trust_ca() {
    sudo cp "$1" /usr/local/share/ca-certificates/steerholm-standin.crt
    sudo update-ca-certificates >/dev/null
  }
else
  PER_USER_SERVICE="$HOME/Library/LaunchAgents/dev.steerholm.daemon.plist"
  ACCOUNT=_steerholm
  # Either domain, as setup retires it from both.
  per_user_daemon_loaded() {
    local domain
    for domain in gui user; do
      launchctl print "$domain/$(id -u)/dev.steerholm.daemon" >/dev/null 2>&1 && return 0
    done
    return 1
  }
  port_holders() { sudo lsof -nP -iTCP:4767 -sTCP:LISTEN -t; }
  as_member() { bash -c "$*"; }
  services_run() {
    local shown
    for label in dev.steerholm.daemon dev.steerholm.spawner; do
      # Captured first: grep -q ending the pipe early fails it under pipefail.
      shown="$(sudo launchctl print "system/$label" 2>/dev/null)" || return 1
      grep -q "state = running" <<<"$shown" || return 1
    done
  }
  # A headless runner's keychain prompts: 0.1.0 / 0.1.1 keep agent keys in a
  # file keyring instead, their daemon too (launchd's environment).
  export PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring
  launchctl setenv PYTHON_KEYRING_BACKEND "$PYTHON_KEYRING_BACKEND"
  with_keyring() { "$@"; }
  sha256() { shasum -a 256 "$@"; }
  diagnose() {
    for label in dev.steerholm.spawner dev.steerholm.daemon; do
      sudo launchctl print "system/$label" 2>&1 | head -40 || true
    done
    sudo tail -n 60 /Library/Logs/Steerholm/spawner/spawner.log /Library/Logs/Steerholm/spawner/spawner.err \
      /Library/Logs/Steerholm/daemon.err /Library/Logs/Steerholm/daemon/daemon.log 2>&1 || true
    echo "── holding 4767:"; sudo lsof -nP -iTCP:4767 -sTCP:LISTEN || true
    echo "── holm processes:"; ps -axo pid,ppid,uid,args | grep -i '[h]olm' || true
    echo "── sockets on 4767:"; netstat -anp tcp | grep -F '.4767 ' || true
  }
  trust_ca() {
    sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain "$1"
    sudo tee -a /etc/ssl/cert.pem <"$1" >/dev/null
    # The released updaters' own bundle otherwise (PyInstaller's certifi hook).
    export SSL_CERT_FILE=/etc/ssl/cert.pem
  }
fi

# ── Their per-user install of $VERSION, with its service running ──────
curl -fsSL "https://github.com/$REPO/releases/download/v$VERSION/install.sh" \
  | STEERHOLM_VERSION="v$VERSION" bash
old_daemon_up || { echo "the $VERSION daemon is not running"; exit 1; }
# What "their per-user service is gone" checks was there.
test -e "$PER_USER_SERVICE" || { echo "no per-user service at $PER_USER_SERVICE"; exit 1; }
# What "their per-user daemon is not loaded" checks was so: else it proves nothing.
per_user_daemon_loaded || { echo "the per-user daemon is not loaded"; exit 1; }

# Used as they would: a server, an agent with access. Before 0.1.2 agent keys
# went into the keyring.
SERVER="$PY $PWD/tests/smoke/downstream_server.py"
with_keyring bash -c '
  set -e
  vars=()
  [[ "$("$0" add server --help)" == *--env* ]] && vars=(--env MODE=test)
  "$0" add server smoke --command "$1" "${vars[@]}"
  "$0" add agent coder | sed -n "s/^Access key: //p" > "$HOME/old-key"
  "$0" grant coder smoke --tool echo
' "$OLD" "$SERVER" >/dev/null
KEY="$(cat "$HOME/old-key")"

# ── The stand-in for GitHub, serving this build as $TAG ──────────────
STANDIN="$(mktemp -d)"
mkdir "$STANDIN/release"
cp "$ARCHIVE" "$STANDIN/release/steerholm-$PLATFORM.tar.gz"
cp scripts/install.sh scripts/uninstall.sh "$STANDIN/release/"
(cd "$STANDIN/release" && sha256 ./* | sed 's| \./| |' > checksums.txt)
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=Stand-in CA" \
  -keyout "$STANDIN/ca.key" -out "$STANDIN/ca.crt" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=github.com" \
  -keyout "$STANDIN/site.key" -out "$STANDIN/site.csr" 2>/dev/null
# serverAuth: Apple's trust evaluation requires it of a TLS server's certificate.
printf 'subjectAltName=DNS:github.com,DNS:api.github.com,DNS:steerholm.ai,DNS:releases.steerholm.ai,DNS:release-assets.githubusercontent.com\nextendedKeyUsage=serverAuth\n' > "$STANDIN/san.ext"
openssl x509 -req -in "$STANDIN/site.csr" -CA "$STANDIN/ca.crt" -CAkey "$STANDIN/ca.key" \
  -CAcreateserial -days 1 -extfile "$STANDIN/san.ext" -out "$STANDIN/site.crt" 2>/dev/null
trust_ca "$STANDIN/ca.crt"
echo "127.0.0.1 github.com api.github.com steerholm.ai releases.steerholm.ai release-assets.githubusercontent.com" | sudo tee -a /etc/hosts >/dev/null
if [ "$OSNAME" = macOS ]; then sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder; fi
sudo "$PY" tests/ci/github_standin.py --dir "$STANDIN/release" --tag "$TAG" \
  --cert "$STANDIN/site.crt" --key "$STANDIN/site.key" &
for _ in $(seq 1 20); do curl -fsS "https://api.github.com/repos/$REPO/releases/latest" >/dev/null 2>&1 && break; sleep 0.5; done

# ── The upgrade ──────────────────────────────────────────────────────
if [ "$ROUTE" = update ]; then
  out="$("$OLD" update --yes 2>&1)"; rc=$?
  # 0.1.0 / 0.1.1: the installer ends the old updater once it is done (143).
  case "$VERSION" in 0.1.0|0.1.1) want=143 ;; *) want=0 ;; esac
  check "the update ends as it should (rc $rc)" test "$rc" = "$want"
else
  out="$(curl -fsSL "https://steerholm.ai/install.sh" | sudo bash 2>&1)"; rc=$?
  check "the install succeeds" test "$rc" = 0
fi
echo "$out"

# ── What they have now ───────────────────────────────────────────────
check "the system services run" services_run || diagnose
check "their per-user service is gone" test ! -e "$PER_USER_SERVICE"
per_user_daemon_gone() { ! per_user_daemon_loaded; }
check "their per-user daemon is not loaded" per_user_daemon_gone
# The port is the system daemon's: else the old daemon answers the checks below.
# Polled: setup returns once the daemon answers on its socket, before its port.
port_is_the_accounts() {
  local pids pid uid held
  uid="$(id -u "$ACCOUNT")"
  for _ in $(seq 1 30); do
    pids="$(port_holders)"; held=0
    # By uid: ps can shorten a long account name.
    for pid in $pids; do
      [ "$(ps -o uid= -p "$pid" | tr -d ' ')" = "$uid" ] && held=1 || { held=0; break; }
    done
    [ "$held" = 1 ] && return 0
    sleep 1
  done
  return 1
}
check "the port is the system daemon's" port_is_the_accounts
check "their per-user binary is gone" test ! -e "$OLD"
check "holm is the system one" test -x "$NEW"
# The new build's own lookup, through releases.steerholm.ai's redirects to
# the stand-in.
check "the new holm finds the latest release" contains "$("$NEW" update --check 2>&1)" "-> $TAG"
check "their old folder is kept" test -d "$HOME/.steerholm.imported"
# The Owner line itself: $USER is also in the server's command path.
check "their server is theirs" \
  grep -qE "^Owner: $USER( |\$)" <<<"$(as_member "$NEW show server smoke")"
check "their grant is kept" contains "$(as_member "$NEW show agent coder")" echo
check "their server runs as them" spawned_as_person
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:4767/mcp \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"ci","version":"1"}}}')"
if [ "$VERSION" = 0.1.2 ]; then
  check "their agent key still works" test "$code" = 200
else
  check "a key from their keyring is reported to reissue" contains "$out" "holm rotate agent"
fi

[ "$ok" = 1 ]
