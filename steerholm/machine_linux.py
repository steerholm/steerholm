"""The system install on Linux: what `holm setup` makes the machine.

Declarative: each part is checked and brought to what it should be, so
running it again changes nothing. A system account and group, the store, the
environment file, and two systemd services: the spawner as root (it makes the
runtime folder for the sockets), the daemon as the account.
"""
import os
import shutil
from pathlib import Path
from typing import Optional

from .admin import GROUP
from .config import system_runtime, system_store
from .machine import ENVIRONMENT, absent as _absent, binary, run as _run, write_environment
from .machine import write_if_changed as _write_if_changed

ACCOUNT = "steerholm"
DAEMON_UNIT = "steerholm.service"
SPAWNER_UNIT = "steerholm-spawner.service"
UNIT_DIR = Path("/etc/systemd/system")
# An unreleased build made the runtime folder the account's at every boot; the
# spawner makes it, root's.
_OLD_TMPFILES = Path("/etc/tmpfiles.d/steerholm.conf")
LOG_HINT = f"sudo journalctl -u {DAEMON_UNIT} -u {SPAWNER_UNIT}"


def _units(holm: str) -> dict:
    runtime = system_runtime()
    return {
        SPAWNER_UNIT: f"""\
[Unit]
Description=Steerholm spawner (starts MCP servers as their owners)

[Service]
ExecStart={holm} spawner --daemon-account {ACCOUNT}
# Ready once its socket is there: the daemon is started after it.
ExecStartPost=/bin/sh -c 'until [ -S {runtime}/spawner.sock ]; do sleep 0.1; done'
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
""",
        DAEMON_UNIT: f"""\
[Unit]
Description=Steerholm daemon
Requires={SPAWNER_UNIT}
After={SPAWNER_UNIT} network-online.target
Wants=network-online.target

[Service]
User={ACCOUNT}
Group={ACCOUNT}
EnvironmentFile=-{ENVIRONMENT}
ExecStart={holm} serve
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
""",
    }


def apply(person: Optional[str]) -> bool:
    """Bring the machine to the system install's desired state. `person`: the
    account that ran setup, added to the group. Returns whether this added
    them: their sessions get the group only once they sign in again."""
    _group_and_account()
    joined = bool(person) and not _member(person)
    if joined:
        _run(["usermod", "-a", "-G", GROUP, person])
    store = system_store()
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.chown(store, ACCOUNT, ACCOUNT)
    store.chmod(0o700)
    write_environment(ENVIRONMENT)
    _OLD_TMPFILES.unlink(missing_ok=True)
    changed = [_write_if_changed(UNIT_DIR / name, text, 0o644)
               for name, text in _units(binary()).items()]
    if any(changed):
        _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "enable", "--quiet", SPAWNER_UNIT, DAEMON_UNIT])
    return joined


def installed() -> bool:
    return (UNIT_DIR / DAEMON_UNIT).exists()


def stop() -> None:
    if installed():
        _run(["systemctl", "stop", DAEMON_UNIT, SPAWNER_UNIT])


def start() -> None:
    _run(["systemctl", "start", DAEMON_UNIT])


def _group_and_account() -> None:
    if _absent(["getent", "group", GROUP]):
        _run(["groupadd", "--system", GROUP])
    if _absent(["getent", "passwd", ACCOUNT]):
        _run(["useradd", "--system", "--gid", GROUP, "--home-dir", str(system_store()),
              "--no-create-home", "--shell", _nologin(), ACCOUNT])


def _member(person: str) -> bool:
    import grp
    import pwd
    group = grp.getgrnam(GROUP)
    return person in group.gr_mem or pwd.getpwnam(person).pw_gid == group.gr_gid


def _nologin() -> str:
    for path in ("/usr/sbin/nologin", "/sbin/nologin"):
        if os.path.exists(path):
            return path
    return "/bin/false"
