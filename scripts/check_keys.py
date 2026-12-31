"""Check the keys files in steerholm/keys/ for both kinds of key, with
minisign: each is handed over by the one before it (2 of its rotation keys and
2 of its own, as `holm update` checks).

    python3 scripts/check_keys.py <path to minisign 2>
    python3 scripts/check_keys.py --main-keys   # "<kind> <key>" of the newest

Run by the release workflow before it signs. `holm update` checks the Ed25519
half with its own code; this checks both halves with minisign.
"""
import subprocess
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# steerholm/signatures.py without running steerholm/__init__.py, whose imports
# (truststore) the release runner's Python doesn't have.
_package = types.ModuleType("steerholm")
_package.__path__ = [str(ROOT / "steerholm")]
sys.modules["steerholm"] = _package
from steerholm import signatures  # noqa: E402


def minisign_check(minisign: str):
    def check(message: bytes, signature: str, public_key: str) -> str:
        with tempfile.TemporaryDirectory() as folder:
            file, sig = Path(folder, "file"), Path(folder, "file.sig")
            file.write_bytes(message)
            sig.write_text(signature, encoding="utf-8")
            result = subprocess.run([minisign, "-VQ", "-P", public_key, "-m", str(file), "-x", str(sig)],
                                    capture_output=True, text=True)
        if result.returncode != 0:
            raise signatures.SignatureError(result.stderr.strip() or "minisign refused it")
        return result.stdout.rstrip("\n")
    return check


def main(minisign: str) -> int:
    folder = signatures.KEYS_DIR
    files = signatures.keys_files(folder)
    numbers = [int(p.name.split(".")[1]) for p in files]
    if not files:
        print("::error::There are no keys files in steerholm/keys/: a release cannot be signed.")
        return 1
    if numbers != list(range(1, len(files) + 1)):
        print(f"::error::The keys files are not numbered 1 to {len(files)}: {numbers}")
        return 1

    def fetch(name):
        path = folder / name
        return path.read_text(encoding="utf-8") if path.exists() else None
    check = minisign_check(minisign)
    for kind in (signatures.ED25519, signatures.SLH_DSA):
        trusted = None
        for path in files:
            try:
                trusted = signatures.hand_over(trusted, path.read_bytes(), fetch, kind, check)
            except signatures.SignatureError as e:
                print(f"::error::{path.name} ({kind}): {e}")
                return 1
    print(f"The keys files 1 to {len(files)} hand over.")
    return 0


def main_keys() -> int:
    keys = signatures.built_in()
    if keys is None:
        print("There are no keys files in steerholm/keys/.", file=sys.stderr)
        return 1
    for kind in (signatures.ED25519, signatures.SLH_DSA):
        print(kind, keys.main[kind])
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: check_keys.py <path to minisign 2> | --main-keys", file=sys.stderr)
        sys.exit(2)
    sys.exit(main_keys() if sys.argv[1] == "--main-keys" else main(sys.argv[1]))
