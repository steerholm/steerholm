"""`holm install`: the machine's part of installing and upgrading.

Run elevated, on every install and upgrade, by every channel (the install
scripts, `holm update`). The state is not its business: the daemon upgrades it
when it starts (steerholm/migrations). This sets up what only an administrator
can, in three parts, and running it again changes nothing:

1. The machine's desired state: account, group, folders, services.
2. One-offs, each guarded on what it finds: the per-user move.
3. The installed version, recorded for one-offs keyed on "upgrading from < X".
"""
import os
from pathlib import Path
from typing import Union

from . import __version__
from .files import write_atomic
from .migrations import per_user_install

VERSION_FILE = "installed-version"


def is_elevated() -> bool:
    if os.name == "nt":
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def install(store: Path) -> Union[per_user_install.Moved, str, None]:
    """Set the machine up around the system store `store`. Returns what the
    per-user move did (per_user_install.run)."""
    moved = per_user_install.run(store)
    _record_version(store)
    return moved


def _record_version(store: Path) -> None:
    path = store / VERSION_FILE
    write_atomic(path, __version__ + "\n")
    if os.name != "nt":
        info = store.stat()
        os.chown(path, info.st_uid, info.st_gid)
