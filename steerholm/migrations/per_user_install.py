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
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple, Union

from ..childenv import child_env
from ..files import fsync_dir, restrict, write_atomic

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
        me = own_identity()
        if is_system_account(me):
            return None
        return me, Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "steerholm"
    import pwd
    uid = os.environ.get("SUDO_UID", "")
    if not uid.isdigit() or int(uid) == 0:
        return None
    try:
        home = pwd.getpwuid(int(uid)).pw_dir
    except KeyError:
        return None
    return f"uid:{uid}", Path(home) / ".steerholm"


def _retire_per_user_daemon(identity: str, home: Path) -> None:
    """Stop and remove the person's own daemon service and the `holm` it ran.
    Linux: a systemd user unit, stopped through their own service manager
    (`systemctl --user -M` needs systemd 248; Ubuntu 20.04 has 245). macOS: a
    LaunchAgent, in their GUI session or, signed in only remotely, their user
    domain."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        return                              # Windows: its own step; a SID, not a uid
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


def _wait_until_ended(uid: int, binary: Path) -> None:
    """A stop can return while the daemon is still ending (launchd drops the
    job first), still holding the port and writing their folder: it is moved
    once no process of theirs runs the old binary's daemon, the frozen
    build's child included. Longer than launchd gives a job to exit (20s) before it kills it."""
    for _ in range(300):
        if not _runs(uid, binary):
            return
        time.sleep(0.1)
    raise RuntimeError("Your per-user Steerholm daemon did not stop.")


def _runs(uid: int, binary: Path) -> bool:
    """Whether a process of this account runs this file as the daemon (`serve`,
    as its service did): not their `holm update` that started this setup."""
    exact = "".join("\\" + c if c in ".[]()*+?{}|^$\\" else c for c in str(binary))
    return subprocess.run(["pgrep", "-U", str(uid), "-f", f"^{exact} serve( |$)"],
                          capture_output=True, env=child_env()).returncode == 0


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
    """The service account's, and no one else's, as the daemon keeps them. On
    Windows the store's access list is inherited."""
    if os.name == "nt":
        return
    info = store.stat()
    for folder, _, files in os.walk(staged):
        os.chown(folder, info.st_uid, info.st_gid)
        restrict(Path(folder), 0o700)
        for name in files:
            os.chown(os.path.join(folder, name), info.st_uid, info.st_gid)
            restrict(Path(folder, name), 0o600)


def _free_name(path: Path) -> Path:
    n = 1
    candidate = path
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.name}-{n}")
    return candidate
