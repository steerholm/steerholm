"""One-off of `holm setup`: a per-user install becomes the system install.

The person's own daemon is retired first — its service stopped and removed,
with the old `holm` it ran — whether or not their state moves: it would hold
the daemon's port, and the old CLI would come first on their PATH. Then their
state moves into the system store.

For machines that had the per-user install (0.1.2 and earlier): the daemon ran
as the person, from their own folder. `holm setup` runs elevated, so it finds
that person itself — the account that ran sudo, or on Windows the elevated
session's own account — and moves only their state, and only into a store that
is empty: anything in it means the system install has a history of its own.
Everything moved is theirs: every server and agent records them as
owner, so the servers keep running as them.

This collects only what `holm setup` alone can know — who the person is —
and leaves the state's shape as it was: the daemon upgrades it when it starts,
as it does any state. The owners written here survive that (m0003 leaves an
owner already set alone).

The person's folder is first renamed `….moving`, claiming it before anything
changes; the state is copied into a staging folder inside the store, given its
owners, and only then moved in; the folder is then renamed `….imported` and
kept, so nothing is lost. Any failure fails `holm setup`, and running it
again finishes the move from `….moving`.

Agent keys from before 0.1.2 were in the person's keyring, which the service
account's daemon cannot read. Those agents are reported, to reissue with `holm
rotate agent`; from 0.1.2 the key hash is in config.json and moves with it.

Removal: when upgrades from per-user installs are dropped, deliberately and
with a release note.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple, Union

from ..childenv import child_env
from ..files import fsync_dir, write_atomic

# The state, and the audit log (events-*.jsonl). Not the daemon's log or the
# update check's cache: those are the per-user daemon's and CLI's own.
_STATE = ("policies", "migrations", "config.json")       # config.json last
STAGING = ".moving-per-user-install"


@dataclass
class Moved:
    source: Path
    kept_at: Path
    servers: int = 0
    agents: int = 0
    # Agents whose key could not be carried: in the person's keyring, before 0.1.2.
    without_key: List[str] = field(default_factory=list)


def run(store: Path) -> Union[Moved, str, None]:
    """Move the invoking person's per-user state into `store`. Returns what was
    moved, why it was not (a message), or None when there is nothing to move.
    Raises if it fails part way; running it again finishes the move."""
    person = invoking_person()
    if person is None:
        return ("No per-user install was looked for: run this through sudo, or elevated "
                "from your own account, to move yours.")
    identity, folder = person
    _retire_per_user_daemon(identity, folder.parent)
    claimed = folder.with_name(folder.name + ".moving")
    if not claimed.exists():                                # else: a move that stopped part way
        if not (folder / "config.json").exists():
            return None
        if any(store.iterdir()):
            return (f"Your per-user state at {folder} was not moved: the system install "
                    f"at {store} already holds data.")
        # Claimed before anything changes, so a folder in use fails the install
        # here with nothing done.
        folder.rename(claimed)
    # Claimed: the store was empty then, and the daemon is stopped while `holm
    # install` runs, so whatever is in it came from this move.
    if not (store / "config.json").exists():
        _empty(store)
        _move(claimed, identity, store)
    shutil.rmtree(store / STAGING, ignore_errors=True)
    moved = _tally(claimed)
    moved.source = folder
    moved.kept_at = _free_name(folder.with_name(folder.name + ".imported"))
    claimed.rename(moved.kept_at)
    return moved


def invoking_person() -> Optional[Tuple[str, Path]]:
    """The person who ran `holm setup` and their per-user folder, or None
    when no person did (a root shell, `su`, configuration management)."""
    from ..admin import is_system_account, own_identity
    if os.name == "nt":
        # The session's: elevated with an administrator's password (UAC over
        # the shoulder), this process is that administrator's, the session
        # still the person's. A session no one signed in to (a service's,
        # SSH's): this process's own account.
        me = _session_person() or own_identity()
        if is_system_account(me):
            return None
        return me, app_data(me) / "steerholm"
    import pwd
    uid = os.environ.get("SUDO_UID", "")
    if not uid.isdigit() or int(uid) == 0:
        return None
    try:
        home = pwd.getpwuid(int(uid)).pw_dir
    except KeyError:
        return None
    return f"uid:{uid}", Path(home) / ".steerholm"


def _session_person() -> Optional[str]:
    """Windows: the SID of the account signed in to this process's session."""
    import win32security
    import win32ts
    session = win32ts.ProcessIdToSessionId(os.getpid())
    query = lambda what: win32ts.WTSQuerySessionInformation(
        win32ts.WTS_CURRENT_SERVER_HANDLE, session, what)
    user = query(win32ts.WTSUserName)
    if not user:
        return None
    sid, _, _ = win32security.LookupAccountName(None, f"{query(win32ts.WTSDomainName)}\\{user}")
    return win32security.ConvertSidToStringSid(sid)


def profile(sid: str) -> Path:
    """Windows: the account's profile folder, as the machine records it."""
    import winreg
    key = rf"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\{sid}"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
        return Path(os.path.expandvars(winreg.QueryValueEx(k, "ProfileImagePath")[0]))


def app_data(sid: str, local: bool = False) -> Path:
    """Windows: the account's AppData folder (Roaming, or Local), where it is:
    Group Policy may redirect it, to a share. Read from their own settings,
    there while they are signed in; otherwise the one in their profile."""
    import winreg
    home = profile(sid)
    name, default = ("Local AppData", "Local") if local else ("AppData", "Roaming")
    key = rf"{sid}\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
    try:
        with winreg.OpenKey(winreg.HKEY_USERS, key) as k:
            value = winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return home / "AppData" / default
    # Theirs, not this process's: elevated over the shoulder, it is another's.
    value = re.sub("%USERPROFILE%", lambda _: str(home), value, flags=re.IGNORECASE)
    return Path(os.path.expandvars(value))


def _retire_per_user_daemon(identity: str, home: Path) -> None:
    """Stop and remove the person's own daemon service and the `holm` it ran.
    Linux: a systemd user unit, stopped through their own service manager
    (`systemctl --user -M` needs systemd 248; Ubuntu 20.04 has 245). macOS: a
    LaunchAgent, in their GUI session or, signed in only remotely, their user
    domain. Windows: their logon task (_retire_logon_task)."""
    if os.name == "nt":
        _retire_logon_task(identity)
        return
    uid = int(identity[4:])
    old = home / ".local" / "bin" / "holm"
    if sys.platform.startswith("linux"):
        import pwd
        unit = home / ".config" / "systemd" / "user" / "steerholm.service"
        if unit.exists():
            as_person = ["runuser", "-u", pwd.getpwuid(uid).pw_name, "--",
                         "env", f"XDG_RUNTIME_DIR=/run/user/{uid}", "systemctl", "--user"]
            # Fails when their service manager is not running, and then neither
            # is the daemon it runs.
            subprocess.run(as_person + ["disable", "--now", "steerholm"],
                           capture_output=True, env=child_env())
            _wait_until_ended(uid, old)
            unit.unlink()
            subprocess.run(as_person + ["daemon-reload"], capture_output=True,
                           env=child_env())
    elif sys.platform == "darwin":
        agent = home / "Library" / "LaunchAgents" / "dev.steerholm.daemon.plist"
        if agent.exists():
            domains = (f"gui/{uid}", f"user/{uid}")
            # By its service target: no file of theirs read as root. Fails in
            # a domain it is not in.
            for domain in domains:
                subprocess.run(["launchctl", "bootout", f"{domain}/dev.steerholm.daemon"],
                               capture_output=True, env=child_env())
            _wait_until_ended(uid, old)
            agent.unlink()
    if _is_executable_file(old):
        old.unlink()


_TASK = "Steerholm"                         # the per-user install's logon task


def _retire_logon_task(identity: str) -> None:
    """Windows: the person's logon task, the holmd.exe it ran, their
    `%LOCALAPPDATA%\\steerholm\\bin` and its entry on their PATH. Found by their
    SID, as the account running setup may be another's (invoking_person).
    Their holm.exe may be the `holm update` that ran this
    setup: a file that cannot be removed while it runs goes at the next
    restart."""
    from ..admin import account_name
    run = lambda *command: subprocess.run(list(command), capture_output=True, text=True,
                                          env=child_env())
    try:
        folder = app_data(identity, local=True) / "steerholm" / "bin"
    except FileNotFoundError:
        return                              # no profile: never signed in here
    if run("schtasks", "/Query", "/TN", _TASK).returncode != 0 and not folder.is_dir():
        return                              # no per-user install here
    run("schtasks", "/End", "/TN", _TASK)
    run("schtasks", "/Delete", "/TN", _TASK, "/F")
    # holmd.exe is a single-file build, a launcher and the daemon it started:
    # the tree, and only this person's.
    who = f"USERNAME eq {account_name(identity)}"
    run("taskkill", "/F", "/T", "/FI", who, "/IM", "holmd.exe")
    for _ in range(300):
        listed = run("tasklist", "/NH", "/FI", who, "/FI", "IMAGENAME eq holmd.exe").stdout
        if "holmd.exe" not in listed.lower():
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("Your per-user Steerholm daemon did not stop.")
    _remove_from_user_path(identity, str(folder))
    if folder.is_dir():
        for item in folder.iterdir():
            _remove_now_or_at_restart(item)
        _remove_now_or_at_restart(folder)


def _remove_from_user_path(identity: str, folder: str) -> None:
    import winreg
    # Their registry hive: loaded while they are signed in, as they are.
    with winreg.OpenKey(winreg.HKEY_USERS, rf"{identity}\Environment", 0,
                        winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            return
        kept = [entry for entry in value.split(";")
                if entry and os.path.normcase(entry.rstrip("\\")) != os.path.normcase(folder)]
        if ";".join(kept) != value:
            winreg.SetValueEx(key, "Path", 0, kind, ";".join(kept))


def _remove_now_or_at_restart(path: Path) -> None:
    try:
        path.rmdir() if path.is_dir() else path.unlink()
    except OSError:
        import win32api
        import win32file
        win32api.MoveFileEx(str(path), None, win32file.MOVEFILE_DELAY_UNTIL_REBOOT)


def _wait_until_ended(uid: int, binary: Path) -> None:
    """Their daemon gone before their folder is moved: not their `holm
    update` that ran this setup, which runs the same file."""
    from ..machine import wait_until_ended
    wait_until_ended(uid, str(binary), "serve", "Your per-user Steerholm daemon did not stop.")


# ELF; Mach-O 64-bit, and universal.
_EXECUTABLE = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


def _is_executable_file(path: Path) -> bool:
    """The per-user install's `holm`: a frozen build, an executable file. A
    script there is `pip install --user`'s, not the install's."""
    try:
        with path.open("rb") as f:
            return f.read(4) in _EXECUTABLE
    except OSError:
        return False


def _move(source: Path, identity: str, store: Path) -> None:
    """Prepared whole in staging — owners, modes and all — then moved in with
    config.json last and flushed before it, as the migration engine commits its
    marker: a store holds config.json only once the move is whole."""
    staged = store / STAGING
    if os.name == "nt":
        # Administrators' alone from the start, as root's is on Unix.
        from .. import winacl
        winacl.make_folder(staged, winacl.ADMINS)
    else:
        staged.mkdir()
    for name in _STATE:
        item = source / name
        if item.is_dir():
            shutil.copytree(item, staged / name)
        elif item.exists():
            shutil.copy2(item, staged / name)
    for log in source.glob("events-*.jsonl"):
        shutil.copy2(log, staged / log.name)
    _set_owner(staged / "config.json", identity)
    _give_to_store_owner(staged, store)

    for item in staged.iterdir():
        if item.name != "config.json":
            os.replace(item, store / item.name)
    fsync_dir(store)
    os.replace(staged / "config.json", store / "config.json")
    fsync_dir(store)


def _empty(store: Path) -> None:
    for item in store.iterdir():
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()


def _set_owner(path: Path, identity: str) -> None:
    """Every server and agent is the person's: they added them, as the account
    the per-user daemon ran as. Up to schema 3 there is no owner; from it,
    the owner recorded is that same account."""
    from ..admin import account_name
    config = json.loads(path.read_text(encoding="utf-8"))
    owner = {"id": identity, "name": account_name(identity)}
    for section in ("servers", "agents"):
        for entry in (config.get(section) or {}).values():
            entry["owner"] = dict(owner)
    write_atomic(path, json.dumps(config, indent=2))


def _tally(source: Path) -> Moved:
    config = json.loads((source / "config.json").read_text(encoding="utf-8"))
    agents = config.get("agents") or {}
    return Moved(source=source, kept_at=source, servers=len(config.get("servers") or {}),
                 agents=len(agents),
                 without_key=[name for name, agent in agents.items() if not agent.get("key_hash")])


def _give_to_store_owner(staged: Path, store: Path) -> None:
    """The service account's, and no one else's, as the daemon keeps them.

    Deepest first, each folder given away only once what is in it is: until
    then it is root's (Administrators'), so no name in it can be swapped for a
    link that root would follow. On Unix folders by their open descriptor,
    not their name. On Windows each gets the store's access list of its own:
    a move does not change what a file inherited."""
    if os.name == "nt":
        from .. import winacl
        from ..config import DAEMON_SID
        grants = list(winacl.ADMINS) + [(DAEMON_SID, winacl.FULL)]
        for folder, _, files in os.walk(staged, topdown=False):
            for name in files:
                winacl.give(Path(folder, name), grants, folder=False)
            winacl.give(Path(folder), grants, folder=True)
        return
    info = store.stat()
    for _, _, files, folder in os.fwalk(staged, topdown=False):
        for name in files:
            os.chown(name, info.st_uid, info.st_gid, dir_fd=folder, follow_symlinks=False)
            os.chmod(name, 0o600, dir_fd=folder)
        os.fchown(folder, info.st_uid, info.st_gid)
        os.fchmod(folder, 0o700)


def _free_name(path: Path) -> Path:
    n = 1
    candidate = path
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.name}-{n}")
    return candidate
