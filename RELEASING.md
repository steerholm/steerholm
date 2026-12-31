# Releasing Steerholm

For the maintainer: making and signing a release, and setting up and changing
the signing keys.

## The signing keys

Every release signs `checksums.txt` with minisign; the public keys are listed
in `docs/reference/release-signatures.mdx`. Each key is a pair: Ed25519, which
`holm update` checks, and SLH-DSA, the post-quantum signature.

- **Main keys** sign every release. They exist only as secrets of the GitHub
  environment `release`, with no other copy (each copy is one more place to
  leak from). If lost or leaked, a new keys file replaces them.
- **Three rotation keys** sign only keys files and are never on GitHub. Each is
  a passphrase-encrypted key file kept apart from the others (for example
  Bitwarden, a second password manager, an encrypted USB key), with its own
  passphrase of 6 random words, memorised and written nowhere. Any 2 can sign,
  so one lost or leaked is replaced in the next keys file. 2 leaked can name
  any keys; 2 lost means keys can't change without everyone reinstalling.
- **Keys files**, `steerholm/keys/keys.<n>.txt`, list the main key and the
  three rotation keys of each kind. File n is signed by 2 rotation keys of
  file n-1 and 2 of its own (a key in both signs once). Every release carries
  all of them, and `holm update` follows them from the one it was built with,
  so a copy of any age updates directly. The binary carries them and starts
  from the newest; a test checks the docs' key table against it.

### On a fresh machine

Skip what you already have. Get the repository:

```bash
git clone https://github.com/steerholm/steerholm.git && cd steerholm
```

Install minisign 2. Its releases are signed with minisign itself, which a fresh
machine can't yet check, so check it against the hash `release.yml` pins (its
comment says where the hash comes from); the archive is unpacked only if the
check passes (tar's warnings about `LIBARCHIVE.xattr` headers are harmless):

```bash
d="$HOME/.local/minisign" && mkdir -p "$d"
curl -fsSL -o "$d/m.tar.gz" https://github.com/jedisct1/minisign/releases/download/2.0.1/minisign-2.0.1-linux.tar.gz
echo "a6e6f0eb5affcd13b730fcd04acc0537c9260ef03eee0b510af2c35255c4273d  $d/m.tar.gz" | sha256sum -c \
  && tar -xzf "$d/m.tar.gz" -C "$d"
```

### Before each session

The steps run on Linux (on Windows, in WSL) from the repository's root, with
bash, `gh` (logged in) and minisign 2 (a distribution's may be older: Ubuntu's
0.11 has no SLH-DSA). `scripts/sign-keys.sh` and the steps call it as
`$MINISIGN`; `-E` makes an Ed25519 key, without it an SLH-DSA key. If your
minisign 2 is elsewhere, use its path; on an ARM machine, `aarch64` in place of
`x86_64`. Run every step in the same terminal, after:

```bash
export MINISIGN="$HOME/.local/minisign/minisign-linux/x86_64/minisign"   # `$MINISIGN -v` says 2.x
K="$(mktemp -d -p /dev/shm)"
```

`$K` is held in memory, so the main keys, which have no passphrase, never reach
a disk where a deleted file can be recovered.

### Setting them up

1. Create the environment (skip if done). Settings → Environments → New
   environment, named `release`:
   - **Deployment branches and tags:** "Selected branches and tags", then
     "Add deployment branch or tag rule", type **Tag**, pattern `v*`. Only a
     release tag can then use the secrets.
   - **Required reviewers:** check it and add yourself, so every release waits
     for your approval. Leave "Prevent self-review" unchecked: you push the
     tag, so with it checked no one could approve.
2. Create the tag ruleset (skip if done). Settings → Rules → Rulesets → New
   ruleset → New tag ruleset:
   - **Ruleset name:** `release tags`; **Enforcement status:** Active.
   - **Bypass list:** add the **Repository admin** role, and keep yourself the
     only repository admin and the only organization owner (owners are admins
     of every repository).
   - **Target tags:** "Add target" → "Include by pattern", `v*`.
   - **Rules:** check **Restrict creations**, **Restrict updates** and
     **Restrict deletions**.

   No one else can then create, move or delete a tag that starts a release.
3. Make the main keys without a passphrase (`-W`; the secret store protects
   them):

   ```bash
   "$MINISIGN" -G -E -W -p "$K/main-ed25519.pub" -s "$K/main-ed25519.key"
   "$MINISIGN" -G -W -p "$K/main-slh-dsa.pub" -s "$K/main-slh-dsa.key"
   gh secret set MINISIGN_ED25519_KEY --env release --repo steerholm/steerholm < "$K/main-ed25519.key" \
     && gh secret set MINISIGN_SLH_DSA_KEY --env release --repo steerholm/steerholm < "$K/main-slh-dsa.key" \
     && shred -u "$K/main-ed25519.key" "$K/main-slh-dsa.key"
   gh secret list --env release --repo steerholm/steerholm
   ```

   The keys are shredded only once both secrets are set; the last line must
   list both, updated just now.

4. Make the three rotation keys, each with its own passphrase (the same for its
   two halves). Keep the `.key` files in `$K` until step 7.

   ```bash
   for r in 1 2 3; do
     "$MINISIGN" -G -E -p "$K/rotation-$r-ed25519.pub" -s "$K/rotation-$r-ed25519.key"
     "$MINISIGN" -G -p "$K/rotation-$r-slh-dsa.pub" -s "$K/rotation-$r-slh-dsa.key"
   done
   ```

5. Write `steerholm/keys/keys.1.txt` from the `.pub` files in `$K` (each key is
   the second line of its `.pub`):

   ```bash
   k() { sed -n 2p "$K/$1.pub"; }
   mkdir -p steerholm/keys
   {
     echo "steerholm keys 1"
     echo "main ed25519 $(k main-ed25519)"
     echo "main slh-dsa $(k main-slh-dsa)"
     for r in 1 2 3; do echo "rotation ed25519 $(k rotation-$r-ed25519)"; done
     for r in 1 2 3; do echo "rotation slh-dsa $(k rotation-$r-slh-dsa)"; done
   } > steerholm/keys/keys.1.txt
   ```

6. Sign it with 2 rotation keys:

   ```bash
   scripts/sign-keys.sh steerholm/keys/keys.1.txt "$K/rotation-1-ed25519.key" "$K/rotation-1-slh-dsa.key"
   scripts/sign-keys.sh steerholm/keys/keys.1.txt "$K/rotation-2-ed25519.key" "$K/rotation-2-slh-dsa.key"
   python3 scripts/check_keys.py "$MINISIGN"
   ```

   The last line checks the signatures while the keys are still at hand.

7. Store the three rotation keys: copy each one's two `.key` files to its own
   place, and check each copy matches (`sha256sum` of the copy and of the file
   in `$K`). Only then remove them from `$K`:

   ```bash
   shred -u "$K"/rotation-*.key
   ```

8. Write the docs' key table from the keys file with
   `python3 scripts/key_table.py` (the tests check it). Commit and release as
   usual, then `rm -r "$K"`.

### Checking the rotation keys

Every year and before each release candidate, check that each rotation key's
passphrase still opens it and that it matches its public key. For each stored
rotation key (here rotation 1), copy its `.key` files into `$K`, then:

```bash
echo check > "$K/check.txt"
"$MINISIGN" -S -s "$K/rotation-1-ed25519.key" -m "$K/check.txt" -x "$K/check.minisig"
"$MINISIGN" -Vm "$K/check.txt" -x "$K/check.minisig" -P <rotation 1's Ed25519 key>
"$MINISIGN" -S -s "$K/rotation-1-slh-dsa.key" -m "$K/check.txt" -x "$K/check.minisig2"
"$MINISIGN" -Vm "$K/check.txt" -x "$K/check.minisig2" -P <rotation 1's SLH-DSA key>
shred -u "$K"/rotation-*.key
```

Likewise for the other two. Replace one that fails with a new keys file
(below) while the other two still work.

## Making a release

1. Check that every client can find releases; each line must print 200:

   ```bash
   for f in checksums.txt install.sh install.ps1 uninstall.sh uninstall.ps1; do
     curl -sSIL -o /dev/null -w "%{http_code} $f\n" "https://releases.steerholm.ai/download/latest/$f"
   done
   curl -sSIL -o /dev/null -w '%{http_code} by tag\n' \
     https://releases.steerholm.ai/download/<the latest tag>/checksums.txt
   ```

2. Add the version's section to CHANGELOG.md, then
   `git tag vX.Y.Z && git push origin vX.Y.Z`. A suffixed tag (`vX.Y.Z-rc.1`)
   is a pre-release.
3. Before approving the Release workflow's `release` job, check on the run's
   page that it is for your tag and your tagged commit. The job checks that
   each keys file is signed by the one before, signs `checksums.txt` with the
   main keys, and fails if a secret is not the newest keys file's main key or a
   signature's trusted comment is not the release's.
4. Check the published release by hand, as
   `docs/reference/release-signatures.mdx` describes.

## Changing keys

The same steps for any change: main keys lost, leaked or just replaced; a
rotation key lost, leaked or due. Start in a new session, after "Before each
session".

1. Make the new keys as in "Setting them up": main keys, only step 3's two
   `"$MINISIGN" -G` lines, keeping the `.key` files in `$K` until step 3 below;
   a rotation key, one round of step 4's loop under a number not used before
   (`r=4`, then `r=5`, ...).
2. Write `steerholm/keys/keys.<n>.txt`, `<n>` one higher than the newest: the
   newest keys file with the new number on its first line and the new keys in
   place of the old. Run it once: a second run makes the file after it. To redo
   it, delete the file and its signatures (`rm steerholm/keys/keys.<n>.txt*`)
   first. For new main keys:

   ```bash
   n=$(( $(ls steerholm/keys/keys.*.txt | wc -l) + 1 )); k() { sed -n 2p "$K/$1.pub"; }
   sed -e "1s/.*/steerholm keys $n/" \
       -e "s|^main ed25519 .*|main ed25519 $(k main-ed25519)|" \
       -e "s|^main slh-dsa .*|main slh-dsa $(k main-slh-dsa)|" \
       "steerholm/keys/keys.$((n - 1)).txt" > "steerholm/keys/keys.$n.txt"
   ```

   For a rotation key, in place of the two `main` lines:
   `-e "s|<old Ed25519 key>|$(k rotation-4-ed25519)|"` and the same for its
   SLH-DSA key. Then check that only the intended lines changed (a mistyped
   old key changes nothing):

   ```bash
   diff "steerholm/keys/keys.$((n - 1)).txt" "steerholm/keys/keys.$n.txt"
   ```

   It must show the first line and the replaced keys, nothing else.
3. Copy the signing rotation keys' `.key` files into `$K` and sign it with 2 of
   the old file's rotation keys and 2 of its own, using `scripts/sign-keys.sh`
   as in step 6 of "Setting them up", including its check. A key in both files
   counts for both, so with one rotation key replaced the two kept ones are
   enough. Store a new rotation key as in step 7 before removing the `.key`
   files from `$K`. If the main keys changed, set the two secrets to them now
   (step 3's `gh secret set`, `shred` and `gh secret list` lines), so they
   leave the machine before anything else.
4. Write the table as in step 8 of "Setting them up"; if keys leaked, say so
   in CHANGELOG.md. Commit and merge, then cherry-pick the commit (the keys
   file, its signatures and the key table) into every `release/X.Y` branch
   with release signing that you still patch: a patch release from such a
   branch without it fails at signing. Then release, and `rm -r "$K"`.

From that release on, every copy that updates follows the new keys file and
trusts only its keys. A leaked main key stays trusted by copies that haven't
updated yet: a cost a leak can't undo.
