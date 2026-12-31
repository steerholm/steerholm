"""Check that a PyInstaller build of holm carries every keys file in
steerholm/keys/: without them, its `holm update` refuses every release.

    python scripts/check_bundle.py dist/holm
"""
import sys
from pathlib import Path

from PyInstaller.archive.readers import CArchiveReader

ROOT = Path(__file__).resolve().parents[1]


def main(binary: str) -> int:
    carried = {name.replace("\\", "/") for name in CArchiveReader(binary).toc}
    wanted = {f"steerholm/keys/{p.name}" for p in (ROOT / "steerholm" / "keys").glob("keys.*")}
    missing = sorted(wanted - carried)
    if missing:
        print(f"::error::{binary} does not carry {', '.join(missing)}.")
        return 1
    print(f"{binary} carries steerholm/keys/ ({len(wanted)} files).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
