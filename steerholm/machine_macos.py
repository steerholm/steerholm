"""The system install on macOS: what `holm setup` makes the machine.

Declarative: each part is checked and brought to what it should be, so
running it again changes nothing. A hidden service account and the steerholm
group, the store, the logs folder, the environment file, and two
LaunchDaemons: the spawner as root (it makes the runtime folder for the
sockets), the daemon as the account.
"""
import plistlib
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from .admin import GROUP
from .childenv import child_env
from .config import system_logs, system_runtime, system_store
from .machine import ENVIRONMENT, absent as _absent, binary, run as _run, wait_until_ended
from .machine import write_environment
from .machine import write_if_changed as _write_if_changed

ACCOUNT = "_steerholm"
DAEMON = "dev.steerholm.daemon"
SPAWNER = "dev.steerholm.spawner"
PLIST_DIR = Path("/Library/LaunchDaemons")
LOG_HINT = f"{system_logs()} (daemon/daemon.log, daemon.err; with sudo, spawner/)"
# Service accounts are below 500, where macOS shows no one at sign-in.
_IDS = range(499, 300, -1)


def _err(service: str) -> Path:
    """What a service writes before its own log is set up, or as it fails:
    launchd opens it as root, so it is in a folder root's: the logs folder for
    the daemon's, the spawner's own for the spawner's."""
    folder = system_logs() / "spawner" if service == "spawner" else system_logs()
    return folder / f"{service}.err"


def _plists(holm: str) -> dict:
    # launchd has no dependencies and no environment file: the daemon waits for
    # the spawner's socket, and takes the environment file, itself. Checked
    # first: a file the shell cannot read would end the daemon at every start.
    env = ENVIRONMENT
    start_daemon = (f"until [ -S {system_runtime()}/spawner.sock ]; do sleep 0.1; done; "
                    f"if [ -r {env} ] && sh -n {env}; then set -a; . {env}; set +a; "
                    f"elif [ -e {env} ]; then echo 'Not read: {env}' >&2; fi; "
                    f'exec "$0" serve')
    return {
        SPAWNER: {"Label": SPAWNER,
                  "ProgramArguments": [holm, "spawner", "--daemon-account", ACCOUNT],
                  "StandardErrorPath": str(_err("spawner")),
                  "RunAtLoad": True, "KeepAlive": True},
        DAEMON: {"Label": DAEMON, "UserName": ACCOUNT, "GroupName": GROUP,
                 "ProgramArguments": ["/bin/sh", "-c", start_daemon, holm],
                 "StandardErrorPath": str(_err("daemon")),
                 "RunAtLoad": True, "KeepAlive": True},
    }


def apply(person: Optional[str]) -> bool:
    """Bring the machine to the system install's desired state. `person`: the
    account that ran setup, added to the group. Returns whether they must sign
    in again to use it: never, on macOS."""
    _group_and_account()
    if person and not _member(person):
        _run(["dseditgroup", "-o", "edit", "-a", person, "-t", "user", GROUP])
    # The logs folder is root's: a folder the daemon's account could write would
    # let it point what root writes there at any file. The spawner's log is
    # root's alone (the servers' stderr is in it); the daemon's in its own.
    for folder, owner, mode in ((system_store(), ACCOUNT, 0o700),
                                (system_logs(), "root", 0o750),
                                (system_logs() / "spawner", "root", 0o700),
                                (system_logs() / "daemon", ACCOUNT, 0o750)):
        folder.mkdir(mode=mode, parents=True, exist_ok=True)
        shutil.chown(folder, owner, GROUP)
        folder.chmod(mode)
    # Made before launchd opens them, so each is its service's alone.
    for service, owner, mode in (("spawner", "root", 0o600), ("daemon", ACCOUNT, 0o640)):
        _err(service).touch(mode=mode)
        shutil.chown(_err(service), owner, GROUP)
        _err(service).chmod(mode)
    # The daemon reads it itself, as the account.
    write_environment(ENVIRONMENT, owner=ACCOUNT)
    for label, plist in _plists(binary()).items():
        _write_if_changed(PLIST_DIR / f"{label}.plist", plistlib.dumps(plist).decode(), 0o644)
    # macOS resolves group membership as it is used: no new sign-in is needed.
    return False


def installed() -> bool:
    return (PLIST_DIR / f"{DAEMON}.plist").exists()


def stop() -> None:
    """Both services out of launchd, and their processes gone. As root: the
    CLI asks for it once (main._launchd)."""
    # The daemon gone before the spawner, as systemd orders them: its servers
    # are not ended under it while it stops.
    for label in (DAEMON, SPAWNER):
        if not _loaded(label):
            continue
        # Can say "Operation now in progress" while the job ends normally: the
        # wait below decides, and what it said is shown only if it did not.
        said = subprocess.run(["launchctl", "bootout", f"system/{label}"],
                              capture_output=True, text=True, env=child_env())
        detail = (said.stderr or said.stdout).strip()
        # Its processes, not the job: launchd drops the job before they end.
        uid, command = (_uid(ACCOUNT), "serve") if label == DAEMON else (0, "spawner")
        wait_until_ended(uid, binary(), command,
                         "launchctl bootout: the Steerholm services did not stop."
                         + (f" ({detail})" if detail else ""))


def start() -> None:
    for label in (SPAWNER, DAEMON):
        if not _loaded(label):
            _launchctl("enable", f"system/{label}")
            _launchctl("bootstrap", "system", str(PLIST_DIR / f"{label}.plist"))


def state() -> str:
    """The daemon's job as `holm status` tells it: running, restarting (ended,
    and launchd starts it again), or stopped."""
    shown = subprocess.run(["launchctl", "print", f"system/{DAEMON}"],
                           capture_output=True, text=True, env=child_env())
    if shown.returncode != 0:
        return "stopped"
    if "\tstate = running" in shown.stdout:
        return "running"
    if "\tstate = spawn scheduled" not in shown.stdout:
        return "stopped"
    # Scheduled after a run that ended, or (never exited) its first start.
    ended = "\tlast exit code = (never exited)" not in shown.stdout
    return "restarting" if ended else "running"


def _uid(account: str) -> int:
    import pwd
    return pwd.getpwnam(account).pw_uid


def _loaded(label: str) -> bool:
    return not _absent(["launchctl", "print", f"system/{label}"])


def _launchctl(*args: str) -> None:
    """As `holm start` runs systemctl on Linux: what it says goes to the user."""
    if subprocess.run(["launchctl", *args], env=child_env()).returncode != 0:
        raise RuntimeError(f"launchctl {args[0]} failed.")


def _group_and_account() -> None:
    import grp
    if _absent(["dscl", ".", "-read", f"/Groups/{GROUP}", "PrimaryGroupID"]):
        _run(["dseditgroup", "-o", "create", "-r", "Steerholm",
              "-i", str(_free_id("Groups", "PrimaryGroupID")), GROUP])
        _flush_cache()                      # else not found by name at once
    # Its id last: an account without one, from a run that stopped, is made again.
    if _absent(["dscl", ".", "-read", f"/Users/{ACCOUNT}", "UniqueID"]):
        record = f"/Users/{ACCOUNT}"
        for key, value in (("PrimaryGroupID", str(grp.getgrnam(GROUP).gr_gid)),
                           ("UserShell", "/usr/bin/false"),
                           ("NFSHomeDirectory", str(system_store())),
                           ("RealName", "Steerholm"),
                           ("Password", "*"),
                           ("IsHidden", "1"),
                           ("UniqueID", str(_free_id("Users", "UniqueID")))):
            _run(["dscl", ".", "-create", record, key, value])
        _flush_cache()


def _flush_cache() -> None:
    _run(["dscacheutil", "-flushcache"])


def _free_id(kind: str, key: str) -> int:
    listed = subprocess.run(["dscl", ".", "-list", f"/{kind}", key],
                            capture_output=True, text=True, env=child_env()).stdout
    taken = {int(line.split()[-1]) for line in listed.splitlines()
             if line.split() and line.split()[-1].lstrip("-").isdigit()}
    for n in _IDS:
        if n not in taken:
            return n
    raise RuntimeError(f"No free id below 500 for the {ACCOUNT} account or {GROUP} group.")


def _member(person: str) -> bool:
    return not _absent(["dseditgroup", "-o", "checkmember", "-m", person, GROUP])
