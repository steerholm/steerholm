"""Release signatures: minisign's format, checked against files minisign 2.0.1
itself made (tests/unit/data/minisign: `minisign -G -E -W`, then
`minisign -S -t "steerholm v9.9.9 checksums.txt"`)."""
import hashlib
from pathlib import Path

import pytest

from conftest import FakeRelease, KeySet, ReleaseKey
from steerholm import signatures
from steerholm import updater as _u

DATA = Path(__file__).parent / "data" / "minisign"
MESSAGE = (DATA / "checksums.txt").read_bytes()
SIGNATURE = (DATA / "checksums.txt.ed.minisig").read_text()
KEY = (DATA / "ed.pub").read_text().strip()
COMMENT = "steerholm v9.9.9 checksums.txt"


def test_a_signature_minisign_made_verifies():
    assert signatures.verify(MESSAGE, SIGNATURE, KEY) == COMMENT


def test_the_key_id_is_the_one_minisign_prints():
    # minisign -G printed "minisign public key 3719EB983C5826FD".
    assert signatures.key_id(KEY) == "3719EB983C5826FD"
    assert signatures.signature_name("checksums.txt", KEY) == "checksums.txt.3719EB983C5826FD.minisig"


def test_a_changed_file_is_refused():
    with pytest.raises(signatures.SignatureError, match="does not match"):
        signatures.verify(MESSAGE.replace(b"abc", b"abd"), SIGNATURE, KEY)


def test_a_changed_trusted_comment_is_refused():
    lines = SIGNATURE.splitlines()
    lines[2] = lines[2].replace("v9.9.9", "v9.9.8")
    with pytest.raises(signatures.SignatureError, match="does not match"):
        signatures.verify(MESSAGE, "\n".join(lines), KEY)


def test_another_key_is_refused():
    with pytest.raises(signatures.SignatureError, match="another key"):
        signatures.verify(MESSAGE, SIGNATURE, (DATA / "other.pub").read_text().strip())


@pytest.mark.parametrize("text", ["", "not a signature", SIGNATURE.replace("trusted comment: ", "")])
def test_what_is_not_a_signature_is_refused(text):
    with pytest.raises(signatures.SignatureError):
        signatures.verify(MESSAGE, text, KEY)


def _with_signature_bytes(change):
    """SIGNATURE with its signature line's bytes changed by `change`."""
    import base64
    lines = SIGNATURE.splitlines()
    lines[1] = base64.b64encode(change(base64.b64decode(lines[1]))).decode()
    return "\n".join(lines)


@pytest.mark.parametrize("change", [
    lambda b: b[:-1],               # one byte short
    lambda b: b + b"\0",            # one byte over
    lambda b: b[:10],               # no signature at all
], ids=["short", "long", "empty"])
def test_a_signature_of_the_wrong_length_is_refused(change):
    with pytest.raises(signatures.SignatureError, match="Not a minisign Ed25519 signature"):
        signatures.verify(MESSAGE, _with_signature_bytes(change), KEY)


def test_the_legacy_form_is_refused():
    # "Ed" signs the file itself, not its hash; the release workflow never makes it.
    with pytest.raises(signatures.SignatureError, match="Not a minisign Ed25519 signature"):
        signatures.verify(MESSAGE, _with_signature_bytes(lambda b: b"Ed" + b[2:]), KEY)


def test_holm_starts_without_loading_cryptography():
    # Only `holm update` needs it: a problem with it must not break every command.
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[2]
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys, steerholm.main; print(any(m.startswith('cryptography') for m in sys.modules))"],
        cwd=root, capture_output=True, text=True, check=True,
        env={**__import__("os").environ, "PYTHONPATH": str(root)})
    assert out.stdout.strip() == "False"


def test_a_post_quantum_key_is_not_taken_for_an_ed25519_one():
    with pytest.raises(signatures.SignatureError, match="Ed25519 public key"):
        signatures.key_id((DATA / "slh.pub").read_text().strip())


def test_a_post_quantum_key_id_is_the_one_minisign_prints():
    key = (DATA / "slh.pub").read_text().strip()
    assert signatures.key_id(key, signatures.SLH_DSA) == "0654A6BEC90AF53F"
    assert signatures.signature_name("checksums.txt", key, signatures.SLH_DSA) == \
        "checksums.txt.0654A6BEC90AF53F.minisig2"


def test_the_test_signer_signs_as_minisign_does():
    key = ReleaseKey()
    assert signatures.verify(MESSAGE, key.sign(MESSAGE, COMMENT), key.public) == COMMENT


# ─── Keys files ───────────────────────────────────────────────────────


def _fetch(files):
    return lambda name: files[name].decode() if name in files else None


def test_a_keys_file_reads_back():
    keys = KeySet(number=3)
    parsed = signatures.parse_keys(keys.text())
    assert parsed.number == 3
    assert parsed.main[signatures.ED25519] == keys.main.public
    assert parsed.rotation[signatures.ED25519] == tuple(k.public for k in keys.rotation)
    assert parsed.rotation[signatures.SLH_DSA] == tuple(keys.slh_dsa[1:])


def _without(text, n):
    lines = text.splitlines()
    return "\n".join(lines[:n] + lines[n + 1:])


@pytest.mark.parametrize("change", [
    lambda t: "",
    lambda t: t.replace("steerholm keys 1", "steerholm keys 0"),
    lambda t: t.replace("steerholm keys 1", "steerholm keys one"),
    lambda t: t.replace("steerholm keys 1", "steerholm keys \u00b2"),   # a digit, not ASCII
    lambda t: t.replace("steerholm keys 1", "steerholm keys 01"),
    lambda t: _without(t, 3),                          # two rotation keys of a kind
    lambda t: _without(t, 1),                          # no main Ed25519 key
    lambda t: t + t.splitlines()[3] + "\n",            # a fourth rotation key
    lambda t: t.replace("main slh-dsa", "main ed25519"),
    lambda t: t.replace("rotation ed25519", "rotation rsa", 1),
    lambda t: t + "a comment\n",
], ids=["empty", "number 0", "not a number", "superscript 2", "leading zero", "two rotation keys", "no main key",
        "four rotation keys", "a key of the wrong kind", "an unknown kind", "a stray line"])
def test_what_is_not_a_keys_file_is_refused(change):
    with pytest.raises(signatures.SignatureError):
        signatures.parse_keys(change(KeySet().text()))


def test_a_key_listed_twice_is_refused():
    one = ReleaseKey()
    keys = KeySet(main=one, rotation=[one, ReleaseKey(), ReleaseKey()])
    with pytest.raises(signatures.SignatureError, match="twice"):
        signatures.parse_keys(keys.text())


def test_keys_file_1_is_signed_by_two_of_its_own_rotation_keys():
    keys = KeySet()
    files = keys.signed(*keys.rotation[:2])
    assert signatures.hand_over(None, files[keys.name], _fetch(files)).number == 1
    files = keys.signed(keys.rotation[0], keys.main)
    with pytest.raises(signatures.SignatureError, match="2 of its own"):
        signatures.hand_over(None, files[keys.name], _fetch(files))


@pytest.mark.parametrize("old_signers, new_signers, refused", [
    ([0, 1], [0, 1], None),
    ([0, 2], [1, 2], None),
    ([0], [0, 1], "rotation keys of keys file 1"),
    ([0, 1], [0], "2 of its own"),
    ([], [0, 1, 2], "rotation keys of keys file 1"),
])
def test_a_keys_file_is_handed_over_by_2_old_and_2_new_rotation_keys(old_signers, new_signers, refused):
    old = KeySet()
    new = old.successor()
    files = new.signed(*[old.rotation[i] for i in old_signers], *[new.rotation[i] for i in new_signers])
    trusted = signatures.parse_keys(old.text())
    if refused:
        with pytest.raises(signatures.SignatureError, match=refused):
            signatures.hand_over(trusted, files[new.name], _fetch(files))
    else:
        assert signatures.hand_over(trusted, files[new.name], _fetch(files)).number == 2


def test_a_key_kept_from_the_old_file_counts_once_on_each_side():
    # Two rotation keys kept, one replaced: the two kept sign for both files.
    old = KeySet()
    new = old.successor(rotation=[old.rotation[0], old.rotation[1], ReleaseKey()])
    files = new.signed(old.rotation[0], old.rotation[1])
    assert signatures.hand_over(signatures.parse_keys(old.text()), files[new.name], _fetch(files))


def test_one_key_signing_twice_is_not_two():
    # old.rotation[0] is in both files: with old.rotation[1], the old file has
    # its 2, but the new file has only that one key of its own.
    old = KeySet()
    new = old.successor(rotation=[old.rotation[0], ReleaseKey(), ReleaseKey()])
    files = new.signed(old.rotation[0], old.rotation[1])
    with pytest.raises(signatures.SignatureError, match="2 of its own"):
        signatures.hand_over(signatures.parse_keys(old.text()), files[new.name], _fetch(files))


def test_the_main_keys_cannot_hand_over():
    # A leaked main key cannot name a successor.
    old = KeySet()
    new = old.successor()
    files = new.signed(old.main, new.main, new.rotation[0], new.rotation[1])
    with pytest.raises(signatures.SignatureError, match="rotation keys of keys file 1"):
        signatures.hand_over(signatures.parse_keys(old.text()), files[new.name], _fetch(files))


def test_a_keys_file_with_the_wrong_number_or_comment_is_refused():
    old = KeySet()
    skipped = KeySet(number=3, rotation=old.rotation)
    files = skipped.signed(*old.rotation)
    with pytest.raises(signatures.SignatureError, match="says it is keys file 3"):
        signatures.hand_over(signatures.parse_keys(old.text()), files[skipped.name], _fetch(files))
    new = old.successor()
    data = new.text().encode()
    files = {signatures.signature_name(new.name, k.public): k.sign(data, "steerholm keys 9").encode()
             for k in old.rotation + new.rotation}
    with pytest.raises(signatures.SignatureError, match="not signed by 2 of the rotation keys of keys file 1"):
        signatures.hand_over(signatures.parse_keys(old.text()), data, _fetch(files))


def test_a_chain_minisign_made_is_walked():
    # tests/unit/data/minisign/chain: keys files 1 and 2 made and signed with
    # minisign 2.0.1 by scripts/sign-keys.sh (2 changes the main key and one
    # rotation key), and a checksums.txt signed by the release workflow's step
    # with keys file 2's main key.
    chain = DATA / "chain"

    def fetch(name):
        path = chain / name
        return path.read_text() if path.exists() else None
    first = signatures.hand_over(None, (chain / "keys.1.txt").read_bytes(), fetch)
    second = signatures.hand_over(first, (chain / "keys.2.txt").read_bytes(), fetch)
    signatures.check_release(second, "v9.9.9", (chain / "checksums.txt").read_bytes(), fetch)
    with pytest.raises(signatures.SignatureError, match="not signed"):
        signatures.check_release(first, "v9.9.9", (chain / "checksums.txt").read_bytes(), fetch)


# ─── `holm update` checks the signature before anything runs ─────────


def test_a_signed_release_is_installed(tmp_path, monkeypatch, release_key):
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    downloaded = _u.download_release("v0.9.0", tmp_path, system="Linux")
    assert downloaded.installer.read_bytes() == release.installer
    assert downloaded.archive.read_bytes() == release.archive


def test_an_unsigned_release_is_refused_before_its_installer_is_downloaded(
        tmp_path, monkeypatch, release_key):
    release = FakeRelease(monkeypatch)
    with pytest.raises(_u.UpdateError, match="v0.9.0 is not signed.*Nothing was installed"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")
    assert release.installer_name not in release.asked
    assert release.archive_name not in release.asked


def test_a_build_without_keys_installs_nothing(tmp_path, monkeypatch):
    FakeRelease(monkeypatch)
    monkeypatch.setattr(signatures, "KEYS", "")
    with pytest.raises(_u.UpdateError, match="no release keys"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")


def test_a_release_signed_by_an_unknown_key_is_refused(tmp_path, monkeypatch, release_key):
    release = FakeRelease(monkeypatch)
    stranger = ReleaseKey()
    # Its signature where the built-in key's would be.
    release.files[signatures.signature_name("checksums.txt", release_key.public)] = \
        stranger.sign(release.checksums, signatures.trusted_comment_for("v0.9.0")).encode()
    with pytest.raises(_u.UpdateError, match="does not verify"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")


def test_tampered_checksums_are_refused(tmp_path, monkeypatch, release_key):
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    release.files["checksums.txt"] = release.checksums.replace(b"  ", b"0  ", 1)
    with pytest.raises(_u.UpdateError, match="does not verify"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")


def test_another_releases_signature_is_refused(tmp_path, monkeypatch, release_key):
    # Signed, but for v0.8.0: its files cannot pass for v0.9.0's.
    release = FakeRelease(monkeypatch)
    release.sign(release_key, comment=signatures.trusted_comment_for("v0.8.0"))
    with pytest.raises(_u.UpdateError, match="for something else"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")


def test_a_copy_of_any_age_follows_the_keys_files_to_todays_main_key(tmp_path, monkeypatch, release_keys):
    # Built with keys file 1; the release carries 1 to 3 and is signed with 3's
    # main key: the copy walks 2 and 3, then installs. Nothing to step through.
    release = FakeRelease(monkeypatch)
    second = release_keys.successor()
    third = second.successor()
    release.files.update(release_keys.signed(*release_keys.rotation[:2]))
    release.files.update(second.signed(*release_keys.rotation[1:], *second.rotation[:2]))
    release.files.update(third.signed(second.rotation[0], second.rotation[2], *third.rotation[1:]))
    release.sign(third.main)
    assert _u.download_release("v0.9.0", tmp_path, system="Linux").archive.exists()
    assert "keys.4.txt" in release.asked          # walked until there was no next one
    assert "keys.1.txt" not in release.asked      # never before the one built in


def test_the_old_main_key_stops_counting_once_handed_over(tmp_path, monkeypatch, release_keys):
    release = FakeRelease(monkeypatch)
    second = release_keys.successor()
    release.files.update(second.signed(*release_keys.rotation[:2], *second.rotation[:2]))
    release.sign(release_keys.main)
    with pytest.raises(_u.UpdateError, match="v0.9.0 is not signed"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")


def test_a_keys_file_not_handed_over_stops_the_update(tmp_path, monkeypatch, release_keys):
    # A keys file signed only by its own keys (an attacker's) is refused, and
    # nothing signed with its main key is installed.
    release = FakeRelease(monkeypatch)
    forged = release_keys.successor()
    release.files.update(forged.signed(*forged.rotation))
    release.sign(forged.main)
    with pytest.raises(_u.UpdateError, match="do not follow from the ones this build trusts"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")
    assert release.archive_name not in release.asked


def test_a_signature_that_cannot_be_downloaded_stops_the_update(tmp_path, monkeypatch, release_key):
    # Only a 404 means "not signed with this key"; any other failure is not a pass.
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    fetch = release._bytes

    def failing(url, missing_ok=False):
        if url.endswith(".minisig"):
            raise _u.UpdateError("503 for the signature")
        return fetch(url, missing_ok)
    monkeypatch.setattr(_u, "download_bytes", failing)
    with pytest.raises(_u.UpdateError, match="503"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")
    assert release.installer_name not in release.asked


@pytest.mark.parametrize("bad", ["installer", "archive"])
def test_a_bad_installer_or_archive_is_still_refused(tmp_path, monkeypatch, release_key, bad):
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    release.files[release.installer_name if bad == "installer" else release.archive_name] = b"else"
    with pytest.raises(_u.UpdateError, match="Checksum verification failed"):
        _u.download_release("v0.9.0", tmp_path, system="Linux")


def test_the_installer_is_given_the_archive_holm_checked(monkeypatch, release_key):
    # The installer would otherwise download its own, unsigned checksums.txt
    # and archive: a host could serve a forged pair to it alone.
    release = FakeRelease(monkeypatch)
    release.sign(release_key)
    seen = {}

    def run(command, check, env):
        seen["archive"] = Path(env["STEERHOLM_LOCAL_ARCHIVE"]).read_bytes()
        seen["version"] = env["STEERHOLM_VERSION"]
    monkeypatch.setattr(_u.subprocess, "run", run)
    _u.run_update_installer("v0.9.0", system="Linux")
    assert seen == {"archive": release.archive, "version": "v0.9.0"}


# ─── The keys in the repo ─────────────────────────────────────────────

ROOT = Path(__file__).resolve().parents[2]


def test_the_binary_starts_from_the_highest_numbered_keys_file(tmp_path):
    for name, text in (("keys.2.txt", "two"), ("keys.10.txt", "ten"), ("keys.9.txt", "nine"),
                       ("keys.10.txt.0123456789ABCDEF.minisig", "a signature"),
                       ("keys.01.txt", "leading zero"), ("keys.x.txt", "not a number")):
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert [p.name for p in signatures.keys_files(tmp_path)] == ["keys.2.txt", "keys.9.txt", "keys.10.txt"]
    assert signatures._newest_keys(tmp_path) == "ten"
    assert signatures._newest_keys(tmp_path / "missing") == ""


def _repo_keys_files():
    files = signatures.keys_files()
    assert [int(p.name.split(".")[1]) for p in files] == list(range(1, len(files) + 1))
    return files


def test_the_keys_files_in_the_repo_chain():
    # The same checks `holm update` makes (Ed25519; scripts/check_keys.py adds
    # SLH-DSA in the release workflow), from keys file 1.
    files = _repo_keys_files()
    if not files:
        assert signatures.KEYS == ""
        return

    def fetch(name):
        path = signatures.KEYS_DIR / name
        return path.read_text(encoding="utf-8") if path.exists() else None
    trusted = None
    for path in files:
        trusted = signatures.hand_over(trusted, path.read_bytes(), fetch)


def test_the_docs_list_the_current_keys():
    import re
    text = (ROOT / "docs" / "reference" / "release-signatures.mdx").read_text(encoding="utf-8")
    table = text.split("{/* release-keys")[1].split("{/* /release-keys */}")[0]
    listed = set(re.findall(r"^\| (Main|Rotation) \| (Ed25519|SLH-DSA) \| `([0-9A-F]{16})` \| `([A-Za-z0-9+/=]+)` \|$",
                            table, re.MULTILINE))
    keys = signatures.built_in()
    expected = set()
    if keys:
        for kind, name in ((signatures.ED25519, "Ed25519"), (signatures.SLH_DSA, "SLH-DSA")):
            for role, role_keys in (("Main", (keys.main[kind],)), ("Rotation", keys.rotation[kind])):
                expected |= {(role, name, signatures.key_id(k, kind), k) for k in role_keys}
    assert listed == expected


def test_the_key_table_script_writes_what_the_docs_check_reads(tmp_path, monkeypatch, release_keys):
    import importlib.util
    import re
    import sys
    # The script swaps in its own `steerholm` package; put ours back after.
    monkeypatch.setitem(sys.modules, "steerholm", sys.modules["steerholm"])
    spec = importlib.util.spec_from_file_location("key_table", ROOT / "scripts" / "key_table.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    docs = tmp_path / "release-signatures.mdx"
    docs.write_text((ROOT / "docs" / "reference" / "release-signatures.mdx").read_text(encoding="utf-8"),
                    encoding="utf-8")
    monkeypatch.setattr(script, "DOCS", docs)
    assert script.main() == 0
    assert script.main() == 0  # a second run leaves it the same
    text = docs.read_text(encoding="utf-8")
    table = text.split("{/* release-keys")[1].split("{/* /release-keys */}")[0]
    rows = re.findall(r"^\| (Main|Rotation) \| (Ed25519|SLH-DSA) \| `([0-9A-F]{16})` \| `([A-Za-z0-9+/=]+)` \|$",
                      table, re.MULTILINE)
    assert len(rows) == 8
    assert {k for *_, k in rows} == set(release_keys.text().split()[5::3])
    original = (ROOT / "docs" / "reference" / "release-signatures.mdx").read_text(encoding="utf-8")
    assert text.split("{/* release-keys")[0] == original.split("{/* release-keys")[0]
    assert text.split("{/* /release-keys */}")[1] == original.split("{/* /release-keys */}")[1]


@pytest.mark.parametrize("broken", [
    "no markers",
    "{/* release-keys: one */}\n{/* /release-keys */}\n{/* /release-keys */}\n",
    "{/* /release-keys */}\n{/* release-keys: after its end */}\n",
    "{/* release-keys: split\nover lines */}\n\n{/* /release-keys */}\n",
])
def test_the_key_table_script_refuses_broken_markers(tmp_path, monkeypatch, release_keys, broken):
    import importlib.util
    import sys
    monkeypatch.setitem(sys.modules, "steerholm", sys.modules["steerholm"])
    spec = importlib.util.spec_from_file_location("key_table", ROOT / "scripts" / "key_table.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    docs = tmp_path / "release-signatures.mdx"
    docs.write_text(broken, encoding="utf-8")
    monkeypatch.setattr(script, "DOCS", docs)
    assert script.main() == 1
    assert docs.read_text(encoding="utf-8") == broken
