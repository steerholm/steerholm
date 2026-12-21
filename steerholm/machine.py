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
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple, Union

from . import __version__
from .childenv import child_env
from .files import write_atomic
from .migrations import per_user_install

VERSION_FILE = "installed-version"
ENVIRONMENT = Path("/etc/steerholm/environment")

# What the daemon's own outbound connections (remote `--url` servers) use. A
# service gets no one's environment, so a proxy is set here.
_ENVIRONMENT_TEMPLATE = """\
# The environment of Steerholm's daemon, a system service: it gets no one's
# shell environment. Set a proxy here if its connections to remote servers
# need one, then run: sudo holm stop && sudo holm start
#
# One KEY=VALUE per line, the value as it is: no quotes, $ or backslashes.
#
# HTTPS_PROXY=http://proxy.example.com:3128
# HTTP_PROXY=http://proxy.example.com:3128
# NO_PROXY=localhost,127.0.0.1
"""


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
    try:
        # Inside: a stop that ends part way is undone like any other failure.
        if own:
            own.stop()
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
    if sys.platform == "darwin":
        from . import machine_macos
        return machine_macos
    if sys.platform == "win32":
        from . import machine_windows
        return machine_windows
    return None


# ── for the OS's own parts ──────────────────────────────────────────

def binary() -> str:
    """The `holm` the services run: this one."""
    # The file itself, not /usr/local/bin's link to it: the services run what
    # is in root's folder.
    if getattr(sys, "frozen", False):
        return os.path.realpath(sys.executable)
    return os.path.realpath(shutil.which(sys.argv[0]) or sys.argv[0])


def write_environment(path: Path, owner: Optional[str] = None) -> None:
    """The daemon's environment file, made once: an administrator's edits stay."""
    if path.exists():
        return
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    # Given to its owner before it appears: a setup cut short leaves no file,
    # which the next one makes, never one the daemon cannot read.
    import pwd
    write_atomic(path, _ENVIRONMENT_TEMPLATE, mode=0o600,
                 owner=(pwd.getpwnam(owner).pw_uid, -1) if owner else None)


def write_if_changed(path: Path, text: str, mode: int) -> bool:
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, text, mode=mode)
    return True


def absent(command: List[str]) -> bool:
    """Whether a lookup finds nothing (it fails)."""
    return subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          env=child_env()).returncode != 0


def run(command: List[str]) -> None:
    """Run a system command, with the environment the user had (not a frozen
    build's libraries), failing with what it said."""
    result = subprocess.run(command, capture_output=True, text=True, env=child_env())
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command)} failed: "
                           f"{(result.stderr or result.stdout).strip()}")


def _person_name():
    """The account that ran setup, as the OS's part takes it: a name, or on
    Windows a SID."""
    person = per_user_install.invoking_person()
    if person is None:
        return None
    if os.name == "nt":
        return person[0]
    import pwd
    return pwd.getpwuid(int(person[0][4:])).pw_name


def _record_version(store: Path) -> None:
    path = store / VERSION_FILE
    # The store's owner's from the start: the store is not root's.
    info = store.stat()
    write_atomic(path, __version__ + "\n",
                 owner=(info.st_uid, info.st_gid) if os.name != "nt" else None)


def runs(uid: int, binary: str, command: str) -> bool:
    """Whether a process of this account runs `<binary> <command>`, as a
    service started it: a frozen build's child included, which has its
    parent's arguments. The system install runs the frozen build; a holm run
    through an interpreter shows as `python … holm` and is not found."""
    exact = "".join("\\" + c if c in ".[]()*+?{}|^$\\" else c for c in binary)
    try:
        result = subprocess.run(["pgrep", "-U", str(uid), "-f", f"^{exact} {command}( |$)"],
                                capture_output=True, text=True, env=child_env())
    except OSError as e:
        raise RuntimeError(f"pgrep failed: {e}") from None
    if result.returncode > 1:                   # 1: none found
        raise RuntimeError(f"pgrep failed: {result.stderr.strip()}")
    return result.returncode == 0


def wait_until_ended(uid: int, binary: str, command: str, failure: str) -> None:
    """A service manager can say a service stopped while its processes still
    end (launchd drops the job first): until then they hold its port and
    files. Longer than launchd gives a job to exit (20s) before it kills it."""
    for _ in range(300):
        if not runs(uid, binary, command):
            return
        time.sleep(0.1)
    raise RuntimeError(failure)
