#!/usr/bin/env bash
# A person's per-user install of a released version, in use, upgraded to this
# build the way they would do it — then checked: their servers, agents, owners
# and grants are in the system install, their old daemon and binary are gone,
# and an agent key from 0.1.2 still works (older ones were in their keyring).
#
# The release they upgrade to is served by a stand-in for GitHub
# (github_standin.py): every released updater is pinned to github.com.
#
# Env: VERSION (0.1.0 | 0.1.1 | 0.1.2), ROUTE (update: their `holm update`;
#      script: the documented `curl … | sudo bash`), ARCHIVE (this build),
#      OSNAME, PLATFORM. Needs passwordless sudo and systemd.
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
  if "$@"; then emit "$name" passed; else emit "$name" failed; echo "FAILED: $name"; ok=0; fi
}
contains() { grep -q -- "$2" <<<"$1"; }
as_member() { sg steerholm -c "$*"; }

# 0.1.0 and 0.1.1 cannot add an agent without a desktop keyring.
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq gnome-keyring dbus-x11 >/dev/null

# ── Their per-user install of $VERSION, with its user service running ──
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
sudo loginctl enable-linger "$USER"
for _ in $(seq 1 20); do [ -S "$XDG_RUNTIME_DIR/systemd/private" ] && break; sleep 0.5; done
curl -fsSL "https://github.com/$REPO/releases/download/v$VERSION/install.sh" \
  | STEERHOLM_VERSION="v$VERSION" bash
systemctl --user is-active --quiet steerholm || { echo "the $VERSION daemon is not running"; exit 1; }

# Used as they would: a server, an agent with access. Before 0.1.2 agent keys
# went into the desktop keyring.
SERVER="$PY $PWD/tests/smoke/downstream_server.py"
dbus-run-session -- bash -c '
  set -e
  echo pw | gnome-keyring-daemon --unlock --components=secrets >/dev/null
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
(cd "$STANDIN/release" && sha256sum ./* | sed 's| \./| |' > checksums.txt)
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=Stand-in CA" \
  -keyout "$STANDIN/ca.key" -out "$STANDIN/ca.crt" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=github.com" \
  -keyout "$STANDIN/site.key" -out "$STANDIN/site.csr" 2>/dev/null
printf 'subjectAltName=DNS:github.com,DNS:api.github.com\n' > "$STANDIN/san.ext"
openssl x509 -req -in "$STANDIN/site.csr" -CA "$STANDIN/ca.crt" -CAkey "$STANDIN/ca.key" \
  -CAcreateserial -days 1 -extfile "$STANDIN/san.ext" -out "$STANDIN/site.crt" 2>/dev/null
sudo cp "$STANDIN/ca.crt" /usr/local/share/ca-certificates/steerholm-standin.crt
sudo update-ca-certificates >/dev/null
echo "127.0.0.1 github.com api.github.com" | sudo tee -a /etc/hosts >/dev/null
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
  out="$(curl -fsSL "https://github.com/$REPO/releases/latest/download/install.sh" | sudo bash 2>&1)"; rc=$?
  check "the install succeeds" test "$rc" = 0
fi
echo "$out"

# ── What they have now ───────────────────────────────────────────────
check "the system services run" systemctl is-active --quiet steerholm steerholm-spawner
check "their per-user service is gone" test ! -e "$HOME/.config/systemd/user/steerholm.service"
check "their per-user binary is gone" test ! -e "$OLD"
check "holm is the system one" test -x "$NEW"
check "their old folder is kept" test -d "$HOME/.steerholm.imported"
servers="$(as_member "$NEW list servers")"
check "their server is theirs" contains "$servers" "$USER"
check "their grant is kept" contains "$(as_member "$NEW show agent coder")" echo
sleep 2
check "their server runs as them" \
  test "$(ps -o user= -p "$(pgrep -f downstream_server.py | head -1)")" = "$USER"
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
