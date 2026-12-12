#!/usr/bin/env bash
# Write the state each released per-user install leaves behind, with the
# published binaries run as a person would run them, into
# tests/fixtures/per_user/<version>/. The tests move these into the system
# store (steerholm/migrations/per_user_install.py).
#
# Each version runs in an Ubuntu container as an ordinary account, `ana`.
# Before 0.1.2 agent keys went into the OS keyring, so those versions get a
# desktop one: GNOME Keyring over a D-Bus session, as on an Ubuntu desktop.
# The keyring is not kept — the tests run as another account, which cannot
# read it, as the move does.
#
# Usage: scripts/make_per_user_fixtures.sh [version ...]   (needs docker)
set -euo pipefail

versions=("$@")
[ ${#versions[@]} -gt 0 ] || versions=(0.1.0 0.1.1 0.1.2)
out="$(cd "$(dirname "$0")/.." && pwd)/tests/fixtures/per_user"

for v in "${versions[@]}"; do
  rm -rf "${out:?}/$v"
  mkdir -p "$out/$v"
  docker run --rm -i -v "$out/$v:/out" -e V="$v" -e HOST="$(id -u):$(id -g)" ubuntu:24.04 bash -s <<'EOF'
set -euo pipefail
apt-get update -qq >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates gnome-keyring dbus-x11 >/dev/null
curl -fsSL "https://github.com/steerholm/steerholm/releases/download/v$V/steerholm-linux-x64.tar.gz" \
  | tar -xz -C /usr/local/bin ./holm
useradd -m ana
su ana -s /bin/bash <<'AS_ANA'
set -euo pipefail
cd
export STEERHOLM_NO_UPDATE_CHECK=1
dbus-run-session -- bash -c '
  set -euo pipefail
  echo pw | gnome-keyring-daemon --unlock --components=secrets >/dev/null
  vars=()                                                     # --env: from 0.1.1
  [[ "$(holm add server --help)" == *--env* ]] && vars=(--env GIT_AUTHOR_NAME=ana)
  holm add server git --command "uvx mcp-server-git" "${vars[@]}"
  holm add server api --url http://127.0.0.1:9000/mcp
  for agent in coder reviewer; do
    holm add agent "$agent" | sed -n "s/^Access key: //p" > "key-$agent"
  done
  holm grant coder git --tool "git_*" --args "repo_path=/home/ana/**"
  holm grant reviewer api
' >/dev/null
AS_ANA
cp -r /home/ana/.steerholm /out/
for agent in coder reviewer; do echo "$agent $(cat /home/ana/key-$agent)"; done > /out/keys
chown -R "$HOST" /out
EOF
  echo "$v: $(cd "$out/$v" && find . -type f | sort | tr '\n' ' ')"
done
