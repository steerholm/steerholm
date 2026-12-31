# Releasing Steerholm

This page is for the maintainer: how a release is made and signed, and how the
signing keys are set up and changed.

## The signing keys

Every release signs `checksums.txt` with minisign
(`docs/reference/release-signatures.mdx` lists the public keys). Each key is a pair of an Ed25519 key, which `holm update` checks, and an
SLH-DSA key, the post-quantum signature:

- **The main keys** sign every release. They exist only as secrets of the
  GitHub environment `release`, with no copy anywhere else: a copy is one more
  place to leak from. Lost or leaked, they are replaced with a new keys file.
- **The three rotation keys** are never on GitHub, and sign only keys files.
  Each is kept apart from the others (for example Bitwarden, a second password
  manager, an encrypted USB key), as a passphrase-encrypted minisign key file
  with a passphrase of its own (6 random words), memorised and written nowhere.
  Any 2 of them can sign: one lost or leaked is replaced in the next keys file.
  2 leaked can name any keys; 2 lost leave no way to change keys without
  everyone reinstalling.
- **The keys files**, `keys/keys.<n>.txt`, say which keys are which: each lists
  the main key and the three rotation keys of each kind. Keys file n is signed
  by 2 of the rotation keys of keys file n-1 and 2 of its own (a key in both
  signs once). Every release carries all of them, and `holm update` follows
  them from the one it was built with, so a copy of any age updates directly.
  `steerholm/release_keys.py` is a copy of the newest; a test keeps the two,
  and the docs' key table, the same.

Use minisign 2, from https://github.com/jedisct1/minisign/releases, checked
against the minisign public key in its README. `-E` makes an Ed25519 key;
without it, minisign 2 makes an SLH-DSA key. The steps below run from the
repository's root and call it as `$MINISIGN`, which `scripts/sign-keys.sh` also
uses: a distribution's minisign may be older (Ubuntu's 0.11 has no SLH-DSA).

The key files go in a folder held in memory, so the main keys, which have no
passphrase, are never written to a disk where a deleted file can be recovered.
On Linux:

```bash
export MINISIGN=/path/to/minisign-2/minisign   # `$MINISIGN -v` says 2.x
K="$(mktemp -d -p /dev/shm)"
```

### Setting them up

1. Create the environment `release` (Settings → Environments). Under
   "Deployment branches and tags" allow only tags matching `v*`, and add
   yourself as a required reviewer, so every release waits for your approval.
   Then add a tag ruleset (Settings → Rules → Rulesets → New tag ruleset)
   targeting `v*` that restricts creations, updates and deletions, with only
   yourself in the bypass list: no one else can push a tag that starts a
   release.
2. Make the main keys without a passphrase (`-W`): the secret store protects
   them.

   ```bash
   "$MINISIGN" -G -E -W -p "$K/main-ed25519.pub" -s "$K/main-ed25519.key"
   "$MINISIGN" -G -W -p "$K/main-slh-dsa.pub" -s "$K/main-slh-dsa.key"
   gh secret set MINISIGN_ED25519_KEY --env release --repo steerholm/steerholm < "$K/main-ed25519.key"
   gh secret set MINISIGN_SLH_DSA_KEY --env release --repo steerholm/steerholm < "$K/main-slh-dsa.key"
   shred -u "$K/main-ed25519.key" "$K/main-slh-dsa.key"
   ```

3. Make the three rotation keys, each with its own passphrase (the same one
   for its two halves):

   ```bash
   for r in 1 2 3; do
     "$MINISIGN" -G -E -p "$K/rotation-$r-ed25519.pub" -s "$K/rotation-$r-ed25519.key"
     "$MINISIGN" -G -p "$K/rotation-$r-slh-dsa.pub" -s "$K/rotation-$r-slh-dsa.key"
   done
   ```

   Put each one's two `.key` files in its own place, then
   `shred -u "$K"/rotation-*.key`.
4. Write `keys/keys.1.txt` from the public keys (the second line of each
   `.pub` in `$K`):

   ```
   steerholm keys 1
   main ed25519 <key>
   main slh-dsa <key>
   rotation ed25519 <rotation 1's key>
   rotation ed25519 <rotation 2's key>
   rotation ed25519 <rotation 3's key>
   rotation slh-dsa <rotation 1's key>
   rotation slh-dsa <rotation 2's key>
   rotation slh-dsa <rotation 3's key>
   ```

5. Sign it with 2 of the rotation keys, getting each one's key files from where
   it is kept, and removing them after:

   ```bash
   scripts/sign-keys.sh keys/keys.1.txt "$K/rotation-1-ed25519.key" "$K/rotation-1-slh-dsa.key"
   scripts/sign-keys.sh keys/keys.1.txt "$K/rotation-2-ed25519.key" "$K/rotation-2-slh-dsa.key"
   shred -u "$K"/rotation-*.key
   ```

6. Copy `keys/keys.1.txt` into `KEYS` in `steerholm/release_keys.py`, and its
   keys into the table in `docs/reference/release-signatures.mdx` with their
   key IDs: each `.pub`'s first line ends in its ID
   (`untrusted comment: minisign public key <ID>`). The tests check both.
   Commit and release as usual, then `rm -r "$K"`.

### Checking the rotation keys

Every year, and before each release candidate, check that each rotation key's
passphrase still opens it and that it matches its public key:

```bash
echo check > "$K/check.txt"
"$MINISIGN" -S -s "$K/rotation-1-ed25519.key" -m "$K/check.txt" -x "$K/check.minisig"
"$MINISIGN" -Vm "$K/check.txt" -x "$K/check.minisig" -P <rotation 1's Ed25519 key>
"$MINISIGN" -S -s "$K/rotation-1-slh-dsa.key" -m "$K/check.txt" -x "$K/check.minisig2"
"$MINISIGN" -Vm "$K/check.txt" -x "$K/check.minisig2" -P <rotation 1's SLH-DSA key>
shred -u "$K"/rotation-*.key
```

The same for rotation keys 2 and 3. One that fails is replaced with a new keys
file (below), while the other two still work.

## Making a release

1. Check that every client can find releases: each line must print 200.

   ```bash
   for f in checksums.txt install.sh install.ps1 uninstall.sh uninstall.ps1; do
     curl -sSIL -o /dev/null -w "%{http_code} $f\n" "https://releases.steerholm.ai/download/latest/$f"
   done
   curl -sSIL -o /dev/null -w '%{http_code} by tag\n' \
     https://releases.steerholm.ai/download/<the latest tag>/checksums.txt
   ```

2. Give the version its section in CHANGELOG.md, then tag and push:
   `git tag vX.Y.Z && git push origin vX.Y.Z`. A tag with a suffix
   (`vX.Y.Z-rc.1`) is a pre-release.
3. Before approving the Release workflow's `release` job, check that the run is
   for your tag and that its commit is the one you tagged (the run's page shows
   both). The job then checks that every keys file is signed by the one before
   it, signs `checksums.txt` with the main keys, and fails if a secret is not
   the newest keys file's main key or a signature's trusted comment is not the
   release's.
4. Check the published release by hand, as
   `docs/reference/release-signatures.mdx` describes.

## Changing keys

The same steps for every change: main keys that are lost or leaked, or that you
just want to replace; a rotation key that is lost, leaked or due.

1. Make the new keys as in "Setting them up": for main keys, only step 2's two
   `"$MINISIGN" -G` lines, keeping the `.key` files in `$K` until step 5; for a
   rotation key, step 3.
2. Write `keys/keys.<n+1>.txt`: the newest keys file with the new keys in
   place of the old, and its number one higher.
3. Sign it with 2 of the old file's rotation keys and 2 of its own, with
   `scripts/sign-keys.sh` as in step 5 of "Setting them up". A rotation key in
   both files counts for both, so with one rotation key replaced, the two
   kept ones are enough; the replaced one need not sign.
4. Copy it into `steerholm/release_keys.py` and the docs' key table; if keys
   leaked, also say so in CHANGELOG.md. Commit and merge.
   Cherry-pick that commit into every `release/X.Y` branch you still release
   patches from: it carries the keys file and its signatures, `release_keys.py`
   and the docs' key table, and a patch release from a branch without them fails
   at signing.
5. If the main keys changed, set the two secrets to the new main keys and shred
   them (the `gh secret set` and `shred` lines of step 2 of "Setting them up"),
   then release.

From that release on, every copy that updates follows the new keys file and
trusts only its keys. A leaked main key stays trusted by copies that have not
updated yet: that is the cost a leak cannot undo.
