"""Write the key table in docs/reference/release-signatures.mdx from the
newest keys file in steerholm/keys/. A test checks the two are the same.

    python3 scripts/key_table.py
"""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# steerholm/signatures.py without running steerholm/__init__.py (as check_keys.py).
_package = types.ModuleType("steerholm")
_package.__path__ = [str(ROOT / "steerholm")]
sys.modules["steerholm"] = _package
from steerholm import signatures  # noqa: E402

DOCS = ROOT / "docs" / "reference" / "release-signatures.mdx"
START, END = "{/* release-keys", "{/* /release-keys */}"


def table(keys) -> str:
    rows = ["| Role | Kind | Key ID | Public key |", "| --- | --- | --- | --- |"]
    for role in ("Main", "Rotation"):
        for kind, name in ((signatures.ED25519, "Ed25519"), (signatures.SLH_DSA, "SLH-DSA")):
            role_keys = (keys.main[kind],) if role == "Main" else keys.rotation[kind]
            rows += [f"| {role} | {name} | `{signatures.key_id(k, kind)}` | `{k}` |" for k in role_keys]
    return "\n".join(rows)


def main() -> int:
    keys = signatures.built_in()
    if keys is None:
        print("There are no keys files in steerholm/keys/.", file=sys.stderr)
        return 1
    text = DOCS.read_text(encoding="utf-8")
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        print(f"{DOCS.name} needs one '{START} ... */}}' line and, after it, one '{END}'.", file=sys.stderr)
        return 1
    head, rest = text.split(START, 1)
    opening, rest = rest.split("\n", 1)
    if not opening.rstrip().endswith("*/}"):
        print(f"The '{START}' comment in {DOCS.name} must be on one line.", file=sys.stderr)
        return 1
    _, tail = rest.split(END, 1)
    DOCS.write_text(f"{head}{START}{opening}\n\n{table(keys)}\n\n{END}{tail}", encoding="utf-8")
    print(f"Wrote the key table from keys file {keys.number}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
