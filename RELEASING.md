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
  && tar -xzf "$d/m.tar.gz" -C "$d" && rm "$d/m.tar.gz"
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
   two halves). Keep the `.key` files in `$K` until step 8.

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

7. Store the three rotation keys, each one's two `.key` files in its own place:
   no account, device or place holds two of them, and none holds a
   passphrase. For example:
   - **A password manager** (Bitwarden or similar; its password vault, not a
     secrets manager for machines): two secure notes, one per file, named for
     example `steerholm rotation 1 ed25519` and `steerholm rotation 1
     slh-dsa`. Print each file's text (2 lines), paste it into its note, and
     clear the clipboard and its history after (on Windows, Win+V → Clear
     all):

     ```bash
     cat "$K/rotation-1-ed25519.key"
     cat "$K/rotation-1-slh-dsa.key"
     ```

   - **A second, separate account** (another password manager, or a cloud
     drive on another account): two notes as above, or the two files.
   - **A USB key kept elsewhere:** the two files, copied with (your USB key's
     path in place of `/media/usb`):

     ```bash
     cp "$K/rotation-3-ed25519.key" "$K/rotation-3-slh-dsa.key" /media/usb/
     ```

8. Check each stored copy by restoring it from where it is stored and signing
   with it. Restore each of the six files as `$K/restored-<r>-ed25519.key` and
   `$K/restored-<r>-slh-dsa.key` (`<r>` the rotation key's number). For a copy
   stored as text, open the file in an editor, which shows what was pasted;
   paste the stored text (2 lines), save with Ctrl-O and Enter, quit with
   Ctrl-X, and clear the clipboard and its history after. For rotation 1, its Ed25519 file:

   ```bash
   nano "$K/restored-1-ed25519.key"
   ```

   And its SLH-DSA file:

   ```bash
   nano "$K/restored-1-slh-dsa.key"
   ```

   Likewise for rotations 2 and 3.

   For a copy stored as files, copy them back instead. For rotation 3's, from
   a USB key (its path in place of `/media/usb`):

   ```bash
   cp /media/usb/rotation-3-ed25519.key "$K/restored-3-ed25519.key"
   cp /media/usb/rotation-3-slh-dsa.key "$K/restored-3-slh-dsa.key"
   ```

   Then sign with each restored file and verify against its public key (it
   asks for each key's passphrase in turn):

   ```bash
   echo check > "$K/check.txt"; failed=
   for r in 1 2 3; do
     for t in ed25519 slh-dsa; do
       echo "== rotation $r $t"
       "$MINISIGN" -S -s "$K/restored-$r-$t.key" -m "$K/check.txt" -x "$K/check.sig" \
         && "$MINISIGN" -Vm "$K/check.txt" -x "$K/check.sig" -p "$K/rotation-$r-$t.pub" \
         || failed="$failed rotation-$r-$t"
     done
   done
   shred -u "$K"/restored-*.key
   if [ -z "$failed" ]; then echo "All verified."; else echo "FAILED:$failed"; fi
   ```

   It must end with "All verified."; otherwise fix the stored copies it names
   and run it again. To check only some keys (a new one), put their numbers in
   place of `1 2 3`. Only then remove the keys from `$K`,
   then `$K` itself (with what is left: public keys, the check files, and any
   restored file a stopped loop didn't shred):

   ```bash
   shred -u "$K"/rotation-*.key
   rm -r "$K"
   ```

9. Write the docs' key table from the keys file (the tests check it), then
   commit and release as usual:

   ```bash
   python3 scripts/key_table.py
   ```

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

Likewise for the other two, then remove `$K`:

```bash
rm -r "$K"
```

Replace one that fails with a new keys file (below) while the other two still
work.

### Changing a rotation key's passphrase

The key stays the same, so no keys file changes. Copy the rotation key's two
`.key` files into `$K`, then (here rotation 1; each asks for the old
passphrase, then the new one):

```bash
"$MINISIGN" -C -s "$K/rotation-1-ed25519.key"
"$MINISIGN" -C -s "$K/rotation-1-slh-dsa.key"
```

Replace its stored copy with the new files, then remove them from `$K`:

```bash
shred -u "$K"/rotation-*.key
```

Then check the stored copy as in "Checking the rotation keys", restoring it
from where it is now stored; that section ends by removing `$K`.

Copies kept by the storage itself (a backup, a file's version history, a
deleted file still recoverable from a USB key) still open with the old
passphrase. So if the old passphrase may have leaked, replace the key with a
new keys file instead.

## Making a release

1. Check that every client can find releases; each line must print 200:

   ```bash
   for f in checksums.txt install.sh install.ps1 uninstall.sh uninstall.ps1; do
     curl -sSIL -o /dev/null -w "%{http_code} $f\n" "https://releases.steerholm.ai/download/latest/$f"
   done
   curl -sSIL -o /dev/null -w '%{http_code} by tag\n' \
     https://releases.steerholm.ai/download/<the latest tag>/checksums.txt
   ```

2. Set `__version__` in `steerholm/__init__.py` to the version (`X.Y.Z`, or
   `X.Y.Z-rc.1` for a pre-release), add its section to CHANGELOG.md, commit,
   then tag that commit and push. The Release workflow stops, before asking
   for approval, if the tag is not `v` followed by that version.

   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

3. Before approving the Release workflow's `release` job, check on the run's
   page that it is for your tag and your tagged commit. The job checks that
   each keys file is signed by the one before, signs `checksums.txt` with the
   main keys, and fails if a secret is not the newest keys file's main key or a
   signature's trusted comment is not the release's. It then attests each file
   `checksums.txt` names (GitHub build provenance) and publishes the release.
4. Check the published release by hand, as
   `docs/reference/release-signatures.mdx` describes.
5. Set `__version__` to the version just released followed by `+dev`
   (`X.Y.Z+dev`, or `X.Y.Z-rc.1+dev` after a pre-release) and commit, so no
   build from main reports a released version.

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
   it, first delete the file and its signatures:

   ```bash
   rm steerholm/keys/keys.<n>.txt*
   ```

   For new main keys:

   ```bash
   n=$(( $(ls steerholm/keys/keys.*.txt | wc -l) + 1 )); k() { sed -n 2p "$K/$1.pub"; }
   sed -e "1s/.*/steerholm keys $n/" \
       -e "s|^main ed25519 .*|main ed25519 $(k main-ed25519)|" \
       -e "s|^main slh-dsa .*|main slh-dsa $(k main-slh-dsa)|" \
       "steerholm/keys/keys.$((n - 1)).txt" > "steerholm/keys/keys.$n.txt"
   ```

   For a rotation key (here rotation 4, in place of an old one; its keys are
   on the old one's lines of the newest keys file):

   ```bash
   n=$(( $(ls steerholm/keys/keys.*.txt | wc -l) + 1 )); k() { sed -n 2p "$K/$1.pub"; }
   sed -e "1s/.*/steerholm keys $n/" \
       -e "s|<old Ed25519 key>|$(k rotation-4-ed25519)|" \
       -e "s|<old SLH-DSA key>|$(k rotation-4-slh-dsa)|" \
       "steerholm/keys/keys.$((n - 1)).txt" > "steerholm/keys/keys.$n.txt"
   ```

   Then check that only the intended lines changed (a mistyped old key changes
   nothing):

   ```bash
   diff "steerholm/keys/keys.$((n - 1)).txt" "steerholm/keys/keys.$n.txt"
   ```

   It must show the first line and the replaced keys, nothing else.
3. Copy the signing rotation keys' `.key` files into `$K` and sign it with 2 of
   the old file's rotation keys and 2 of its own, using `scripts/sign-keys.sh`
   as in step 6 of "Setting them up", including its check. A key in both files
   counts for both, so with one rotation key replaced the two kept ones are
   enough. If the main keys changed, set the two secrets to them now (step 3's
   `gh secret set`, `shred` and `gh secret list` lines), so they leave the
   machine before anything else. Store a new rotation key as in step 7 and
   check it with step 8's loop, its number in place of `1 2 3`. Then remove
   the rotation keys from `$K`:

   ```bash
   shred -u "$K"/rotation-*.key
   ```

4. Write the table as in step 9 of "Setting them up"; if keys leaked, say so
   in CHANGELOG.md. Commit and merge, then cherry-pick the commit (the keys
   file, its signatures and the key table) into every `release/X.Y` branch
   with release signing that you still patch: a patch release from such a
   branch without it fails at signing. Then release, and remove `$K`:

   ```bash
   rm -r "$K"
   ```

From that release on, every copy that updates follows the new keys file and
trusts only its keys. A leaked main key stays trusted by copies that haven't
updated yet: a cost a leak can't undo.
