#!/usr/bin/env bash
# Sign a keys file with one rotation key pair, on the maintainer's machine:
#
#   scripts/sign-keys.sh steerholm/keys/keys.<n>.txt <rotation Ed25519 key file> <rotation SLH-DSA key file>
#
# Run it once per rotation key pair: keys file n needs 2 of the rotation keys
# of keys file n-1 and 2 of its own (a pair in both signs once). minisign asks
# for the key's passphrase. RELEASING.md says when and how.
set -euo pipefail

[ $# -eq 3 ] || { echo "usage: $0 steerholm/keys/keys.<n>.txt <Ed25519 key file> <SLH-DSA key file>" >&2; exit 2; }
file=$1
minisign=${MINISIGN:-minisign}
name=$(basename "$file")
n=${name#keys.}; n=${n%.txt}
case "$n" in ''|*[!0-9]*) echo "Not a keys file: $file" >&2; exit 2 ;; esac
lists=("$file")
previous="$(dirname "$file")/keys.$((n - 1)).txt"
[ -f "$previous" ] && lists+=("$previous")
comment="steerholm keys $n"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

sign() {  # <kind> <secret key file> <extension>
    "$minisign" -S -s "$2" -m "$file" -x "$tmp/sig" -t "$comment"
    # Named by the key id of the rotation key it verifies against, in this
    # keys file or the one before.
    while read -r role kind key; do
        [ "$role" = rotation ] && [ "$kind" = "$1" ] || continue
        if "$minisign" -Vq -P "$key" -m "$file" -x "$tmp/sig" 2>/dev/null; then
            id=$(python3 -c 'import base64,sys; print("%016X" % int.from_bytes(base64.b64decode(sys.argv[1])[2:10], "little"))' "$key")
            mv "$tmp/sig" "$file.$id.$3"
            echo "Signed $name with $1 rotation key $id."
            return
        fi
    done < <(cat "${lists[@]}")
    echo "$2 is not a $1 rotation key of $name or of the keys file before it." >&2
    exit 1
}

sign ed25519 "$2" minisig
sign slh-dsa "$3" minisig2
