"""`holm setup`: the machine's part of installing and upgrading.

Run elevated, on every install and upgrade, by every channel (the install
scripts, `holm update`). The state is not its business: the daemon upgrades it
when it starts (steerholm/migrations). This sets up what only an administrator
can, with the services stopped, and running it again changes nothing:

1. The machine's desired state: account, group, folders, services.
2. One-offs, each guarded on what it finds: a per-user install made the
   system install.
3. The installed version, recorded for one-offs keyed on "upgrading from < X".

Then the services are started.
"""
import os
import sys
from pathlib import Path
from typing import Tuple, Union

from . import __version__
from .files import write_atomic
from .migrations import per_user_install

VERSION_FILE = "installed-version"


def is_elevated() -> bool:
    if os.name == "nt":
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def setup(store: Path) -> Tuple[Union[per_user_install.Moved, str, None], bool]:
    """Set the machine up around the system store `store`. Returns what the
    per-user move did (per_user_install.run), and whether the person who ran
    it was just added to the group.

    A failure leaves the services as they were, running if they were
    installed, and running it again finishes the job: it stops them first,
    each part of the desired state is brought to what it should be, and the
    move resumes from what it claimed (per_user_install)."""
    own = services()
    was_installed = bool(own) and own.installed()
    joined = False
    if own:
        own.stop()
    try:
        if own:
            joined = own.apply(_person_name())
        moved = per_user_install.run(store)
        _record_version(store)
    except BaseException:
        if was_installed:
            try:
                own.start()
            except Exception:
                pass                        # the original failure is the one to report
        raise
    if own:
        own.start()
    return moved, joined


def services():
    """The OS's own part, where there is one."""
    if sys.platform.startswith("linux"):
        from . import machine_linux
        return machine_linux
    return None


def _person_name():
    person = per_user_install.invoking_person()
    if person is None or os.name == "nt":
        return None
    import pwd
    return pwd.getpwuid(int(person[0][4:])).pw_name


def _record_version(store: Path) -> None:
    path = store / VERSION_FILE
    write_atomic(path, __version__ + "\n")
    if os.name != "nt":
        info = store.stat()
        os.chown(path, info.st_uid, info.st_gid)
