"""Release signatures, in minisign's format (https://jedisct1.github.io/minisign/).

Every release signs its checksums.txt with the main keys, one file per key:
`checksums.txt.<KEY ID>.minisig` (Ed25519) and `checksums.txt.<KEY ID>.minisig2`
(SLH-DSA, post-quantum). Which keys are the main keys is said by the keys files,
`keys.<n>.txt`, which every release carries from 1 to the newest: each lists the
main key and three rotation keys of each kind, and is signed by 2 of the
rotation keys of the file before it and 2 of its own. The binary carries them
(steerholm/keys/) and starts from the newest; `holm update` walks the files that
follow it in the release it installs, so a copy of any age trusts today's keys.

`holm update` checks the Ed25519 signatures; the SLH-DSA ones are checked by the
release workflow (scripts/check_keys.py). Anyone can check either by hand with
minisign.
"""
import base64
import binascii
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

# The keys files, carried in the package and in the binary (build.yml).
KEYS_DIR = Path(__file__).parent / "keys"
_KEYS_NAME = re.compile(r"keys\.([1-9][0-9]*)\.txt")


def keys_files(folder: Path = KEYS_DIR) -> list:
    """The keys files in `folder`, oldest first."""
    found = [(int(m.group(1)), p) for p in folder.glob("keys.*.txt") if (m := _KEYS_NAME.fullmatch(p.name))]
    return [p for _, p in sorted(found)]


def _newest_keys(folder: Path = KEYS_DIR) -> str:
    files = keys_files(folder)
    return files[-1].read_text(encoding="utf-8") if files else ""


# The newest keys file: the keys this binary trusts to start from.
KEYS = _newest_keys()

ED25519, SLH_DSA = "ed25519", "slh-dsa"
_PREFIX = {ED25519: b"Ed", SLH_DSA: b"SL"}
_NAME = {ED25519: "Ed25519", SLH_DSA: "SLH-DSA"}
SUFFIX = {ED25519: ".minisig", SLH_DSA: ".minisig2"}
# Of a keys file's rotation keys of a kind, how many must sign the next one.
THRESHOLD = 2
ROTATION_KEYS = 3
_TRUSTED = "trusted comment: "


class SignatureError(Exception):
    pass


def _b64(text: str, what: str) -> bytes:
    try:
        return base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError) as e:
        raise SignatureError(f"The {what} is not valid base64.") from e


def _public_key(public_key: str, kind: str = ED25519) -> tuple[bytes, bytes]:
    """A minisign public key of `kind`: its key id and its 32 bytes."""
    raw = _b64(public_key, "public key")
    if len(raw) != 42 or raw[:2] != _PREFIX[kind]:
        raise SignatureError(f"Not a minisign {_NAME[kind]} public key.")
    return raw[2:10], raw[10:]


def key_id(public_key: str, kind: str = ED25519) -> str:
    """The key id as minisign prints it: 16 hex digits."""
    return f"{int.from_bytes(_public_key(public_key, kind)[0], 'little'):016X}"


def signature_name(file_name: str, public_key: str, kind: str = ED25519) -> str:
    return f"{file_name}.{key_id(public_key, kind)}{SUFFIX[kind]}"


def verify(message: bytes, signature_file: str, public_key: str) -> str:
    """Check a minisign Ed25519 signature of `message`; return its trusted
    comment, which the signature covers too. Raises SignatureError."""
    lines = signature_file.splitlines()
    if len(lines) < 4 or not lines[2].startswith(_TRUSTED):
        raise SignatureError("Not a minisign signature file.")
    signed = _b64(lines[1], "signature")
    # "ED": the file's BLAKE2b-512 is signed, minisign's only form since 0.11.
    # The older "Ed" (the file itself) is never made by the release workflow.
    if len(signed) != 74 or signed[:2] != b"ED":
        raise SignatureError("Not a minisign Ed25519 signature.")
    expected_id, raw_key = _public_key(public_key)
    if signed[2:10] != expected_id:
        raise SignatureError("The signature is from another key.")
    signature = signed[10:]
    trusted_comment = lines[2][len(_TRUSTED):]
    global_signature = _b64(lines[3], "trusted comment's signature")
    # Loaded here, not with the module: only `holm update` needs it.
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = Ed25519PublicKey.from_public_bytes(raw_key)
    try:
        key.verify(signature, hashlib.blake2b(message).digest())
        key.verify(global_signature, signature + trusted_comment.encode("utf-8"))
    except InvalidSignature as e:
        raise SignatureError("The signature does not match.") from e
    return trusted_comment


# A verifier: (message, signature file, public key) -> its trusted comment, or
# SignatureError. `verify` for Ed25519; scripts/check_keys.py passes minisign.
Verifier = Callable[[bytes, str, str], str]
# A release's file by name: its text, or None when the release has none.
Fetch = Callable[[str], Optional[str]]


def trusted_comment_for(tag: str) -> str:
    """What the release workflow signs with each checksums.txt: the release it
    belongs to, so one release's files cannot pass for another's."""
    return f"steerholm {tag} checksums.txt"


# ─── Keys files ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Keys:
    """A keys file: its number, and per kind its main key and rotation keys."""
    number: int
    main: dict
    rotation: dict


def keys_file_name(number: int) -> str:
    return f"keys.{number}.txt"


def keys_comment(number: int) -> str:
    return f"steerholm keys {number}"


def parse_keys(text: str) -> Keys:
    """A keys file:

        steerholm keys <n>
        main ed25519 <key>
        main slh-dsa <key>
        rotation ed25519 <key>     (three of each kind)
        rotation slh-dsa <key>

    in any order after the first line. Raises SignatureError for anything else."""
    lines = text.splitlines()
    head = lines[0].split() if lines else []
    if not lines or not re.fullmatch(r"steerholm keys [1-9][0-9]*", lines[0]):
        raise SignatureError("Not a keys file.")
    main, rotation, seen = {}, {ED25519: [], SLH_DSA: []}, set()
    for line in lines[1:]:
        parts = line.split()
        if len(parts) != 3 or parts[0] not in ("main", "rotation") or parts[1] not in _PREFIX:
            raise SignatureError(f"Not a keys file line: {line!r}")
        role, kind, key = parts
        key_bytes = _public_key(key, kind)[0]
        if (kind, key_bytes) in seen:
            raise SignatureError("A key is listed twice in the keys file.")
        seen.add((kind, key_bytes))
        if role == "main":
            if kind in main:
                raise SignatureError(f"The keys file has two main {_NAME[kind]} keys.")
            main[kind] = key
        else:
            rotation[kind].append(key)
    if set(main) != set(_PREFIX) or any(len(keys) != ROTATION_KEYS for keys in rotation.values()):
        raise SignatureError(f"A keys file has one main key and {ROTATION_KEYS} rotation keys of each kind.")
    return Keys(int(head[2]), main, {kind: tuple(keys) for kind, keys in rotation.items()})


def built_in() -> Optional[Keys]:
    """The keys file this binary was built with; None in a build without one."""
    return parse_keys(KEYS) if KEYS.strip() else None


def hand_over(trusted: Optional[Keys], data: bytes, fetch: Fetch,
              kind: str = ED25519, check: Verifier = verify) -> Keys:
    """The keys file that follows `trusted`, once 2 of `trusted`'s rotation
    keys and 2 of its own have signed it, each key counted once (TUF's rule:
    the old keys hand over, the new ones show they work). `trusted` is None
    only for keys file 1, which only its own keys sign. Raises SignatureError."""
    try:
        keys = parse_keys(data.decode("utf-8"))
    except UnicodeDecodeError as e:
        raise SignatureError("Not a keys file.") from e
    expected = trusted.number + 1 if trusted else 1
    if keys.number != expected:
        raise SignatureError(f"Keys file {expected} says it is keys file {keys.number}.")
    name, comment = keys_file_name(keys.number), keys_comment(keys.number)
    old = trusted.rotation[kind] if trusted else ()
    good = set()
    for key in dict.fromkeys(old + keys.rotation[kind]):
        signature = fetch(signature_name(name, key, kind))
        if signature is None:
            continue
        try:
            if check(data, signature, key) == comment:
                good.add(key)
        except SignatureError:
            continue
    if trusted and len(good & set(old)) < THRESHOLD:
        raise SignatureError(f"Keys file {keys.number} is not signed by {THRESHOLD} of the "
                             f"rotation keys of keys file {trusted.number}.")
    if len(good & set(keys.rotation[kind])) < THRESHOLD:
        raise SignatureError(f"Keys file {keys.number} is not signed by {THRESHOLD} of its own rotation keys.")
    return keys


def check_release(keys: Keys, tag: str, checksums: bytes, fetch: Fetch,
                  kind: str = ED25519, check: Verifier = verify) -> None:
    """`tag`'s checksums.txt is signed for it by `keys`' main key. Raises
    SignatureError; "is not signed" when there is no signature by that key."""
    key = keys.main[kind]
    signature = fetch(signature_name("checksums.txt", key, kind))
    if signature is None:
        raise SignatureError(f"{tag} is not signed.")
    try:
        comment = check(checksums, signature, key)
    except SignatureError as e:
        raise SignatureError(f"The signature of {tag}'s checksums.txt does not verify: {e}") from e
    if comment != trusted_comment_for(tag):
        raise SignatureError(f"The signature of {tag}'s checksums.txt is for something else "
                             f"({comment!r}).")
