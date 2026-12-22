"""The system install on Windows: what `holm setup` makes the machine.

Declarative: each part is checked and brought to what it should be, so
running it again changes nothing. The steerholm group, the system folder with
the store, the logs and the environment file, and two Windows services run by
holmd.exe: the spawner as LocalSystem, the daemon as its own virtual account
(NT SERVICE\\Steerholm), started after the spawner.

What SYSTEM or an administrator writes is never in a folder the daemon's
account can write (as on macOS): the system folder and the logs folder are
theirs, the store and the daemon's logs folder the daemon's.
"""
import os
import time
from pathlib import Path
from typing import Optional

import pywintypes
import win32api
import win32con
import win32event
import win32net
import win32security
import win32service

from . import winacl
from .admin import GROUP, _group_sid
from .config import DAEMON_SERVICE, DAEMON_SID, own_identity, system_folder, system_logs, system_store
from .machine import binary

SPAWNER_SERVICE = "SteerholmSpawner"
ACCOUNT = f"NT SERVICE\\{DAEMON_SERVICE}"
ENVIRONMENT = system_folder() / "environment"
LOG_HINT = f"{system_logs()} (daemon\\daemon.log; as an administrator, spawner\\)"

_ENVIRONMENT_TEMPLATE = """\
# The environment of Steerholm's daemon, a Windows service: it gets no one's
# environment. Set a proxy here if its connections to remote servers need
# one, then, as an administrator: holm stop; holm start
#
# One KEY=VALUE per line, the value as it is: no quotes.
#
# HTTPS_PROXY=http://proxy.example.com:3128
# HTTP_PROXY=http://proxy.example.com:3128
# NO_PROXY=localhost,127.0.0.1
"""

_ERROR_SERVICE_DOES_NOT_EXIST = 1060
_ERROR_SERVICE_NOT_ACTIVE = 1062
_ERROR_SERVICE_CANNOT_ACCEPT_CTRL = 1061
_ERROR_SERVICE_ALREADY_RUNNING = 1056
_ERROR_ALIAS_EXISTS = 1379
_NERR_GROUP_EXISTS = 2223
_STOP_WAIT = 30                         # seconds; as launchd gives a job 20
_RESTART_DELAY = 5                      # seconds, after a failure


def _layout():
    """Each folder with its access list, the one above first."""
    admins = list(winacl.ADMINS)
    group = _group_sid()
    readers = [(group, winacl.READ)] if group else []
    logs = system_logs()
    return [
        (system_folder(), admins + [(DAEMON_SID, winacl.READ)]),
        (system_store(), admins + [(DAEMON_SID, winacl.FULL)]),
        (logs, admins + readers),
        (logs / "daemon", admins + [(DAEMON_SID, winacl.FULL)] + readers),
        (logs / "spawner", admins),            # the servers' stderr is in it
    ]


def _services(holmd: str) -> list:
    """(name, display name, command line, account, dependencies, description)."""
    return [
        (SPAWNER_SERVICE, "Steerholm spawner", f'"{holmd}" service spawner', "LocalSystem", None,
         "Starts MCP servers as their owners for the Steerholm daemon."),
        (DAEMON_SERVICE, "Steerholm", f'"{holmd}" service daemon', ACCOUNT, [SPAWNER_SERVICE],
         "Steerholm, the MCP permission gateway."),
    ]


def apply(person: Optional[str]) -> bool:
    """Bring the machine to the system install's desired state. `person`: the
    SID of the account that ran setup, added to the group. Returns whether
    this added them: their sessions get the group only once they sign in
    again."""
    _group()
    joined = bool(person) and not _member(person)
    if joined:
        win32net.NetLocalGroupAddMembers(None, GROUP, 0,
                                         [{"sid": win32security.ConvertStringSidToSid(person)}])
    # What is there already is the administrators', the system's or the
    # daemon's, or this account's (an administrator's: with UAC off, what it
    # makes is its own): anyone may make a folder in %ProgramData%, and its
    # maker owns it and what they put in it, whatever access list it gets.
    if os.path.lexists(system_folder()):
        winacl.refuse_foreign(system_folder(), (winacl.SYSTEM, winacl.ADMINISTRATORS, DAEMON_SID,
                                                own_identity()))
    layout = _layout()
    for folder, grants in layout:
        if not os.path.lexists(folder):
            winacl.make_folder(folder, grants)      # with its list from the start
        winacl.give(folder, grants, folder=True)
    if not ENVIRONMENT.exists():
        ENVIRONMENT.write_text(_ENVIRONMENT_TEMPLATE, encoding="utf-8")
    # The system folder's entries: administrators write it, the daemon reads.
    winacl.give(ENVIRONMENT, layout[0][1], folder=False)
    holmd = str(Path(binary()).with_name("holmd.exe"))
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        for service in _services(holmd):
            _define(scm, *service)
    finally:
        win32service.CloseServiceHandle(scm)
    return joined


def _define(scm, name, display, command, account, depends, description) -> None:
    access = win32service.SERVICE_ALL_ACCESS
    kind, start = win32service.SERVICE_WIN32_OWN_PROCESS, win32service.SERVICE_AUTO_START
    error = win32service.SERVICE_ERROR_NORMAL
    try:
        handle = win32service.OpenService(scm, name, access)
        win32service.ChangeServiceConfig(handle, kind, start, error, command, None, 0,
                                         depends or [], account, None, display)
    except pywintypes.error as e:
        if e.winerror != _ERROR_SERVICE_DOES_NOT_EXIST:
            raise
        handle = win32service.CreateService(scm, name, display, access, kind, start, error,
                                            command, None, 0, depends, account, None)
    try:
        win32service.ChangeServiceConfig2(handle, win32service.SERVICE_CONFIG_DESCRIPTION,
                                          description)
        if account == ACCOUNT:
            # Its own SID in its token: what the virtual account is.
            win32service.ChangeServiceConfig2(handle, win32service.SERVICE_CONFIG_SERVICE_SID_INFO,
                                              win32service.SERVICE_SID_TYPE_UNRESTRICTED)
        # Restarted when it fails, as systemd's Restart=on-failure; a failure
        # it reports itself counts too, not only a crash.
        win32service.ChangeServiceConfig2(handle, win32service.SERVICE_CONFIG_FAILURE_ACTIONS, {
            "ResetPeriod": 24 * 3600, "RebootMsg": None, "Command": None,
            "Actions": [(win32service.SC_ACTION_RESTART, _RESTART_DELAY * 1000)] * 3})
        win32service.ChangeServiceConfig2(handle, win32service.SERVICE_CONFIG_FAILURE_ACTIONS_FLAG,
                                          True)
    finally:
        win32service.CloseServiceHandle(handle)


def installed() -> bool:
    return _status(DAEMON_SERVICE) is not None


def _said(action):
    """What the service manager refused, as RuntimeError: said to the user."""
    def wrapped():
        try:
            action()
        except pywintypes.error as e:
            raise RuntimeError(f"{e.funcname}: {e.strerror}") from None
    wrapped.__doc__ = action.__doc__
    return wrapped


@_said
def stop() -> None:
    """Both services stopped, and their processes gone: until then they hold
    the binary, which an update replaces. The daemon first, as it depends on
    the spawner.

    One that failed is stopped already, but may be started again in a moment
    (its recovery actions), as systemd's stop cancels: while stopping, the
    services are disabled, so that start is refused, and enabled again once
    it is due. Windows does not tell whether one is due: one that failed
    and was not run since is waited for, each time."""
    restarting = False
    _set_start(win32service.SERVICE_DISABLED)
    try:
        for name in (DAEMON_SERVICE, SPAWNER_SERVICE):
            status = _status(name)
            if status is None:
                continue
            if status["CurrentState"] == win32service.SERVICE_STOPPED:
                restarting = restarting or _failed(status)
                continue
            process = _open_process(status["ProcessId"])
            try:
                _stop(name)
                if process and win32event.WaitForSingleObject(
                        process, _STOP_WAIT * 1000) == win32con.WAIT_TIMEOUT:
                    raise RuntimeError(f"The {name} service's process did not end.")
            finally:
                if process:
                    process.Close()
        if restarting:
            time.sleep(_RESTART_DELAY + 1)
    finally:
        _set_start(win32service.SERVICE_AUTO_START)


def _stop(name: str) -> None:
    """Asked to stop until it is stopped: one starting or stopping cannot be
    asked (1061) until it is running or stopped."""
    deadline = time.monotonic() + _STOP_WAIT
    while True:
        status = _status(name)
        if status is None or status["CurrentState"] == win32service.SERVICE_STOPPED:
            return
        if status["CurrentState"] == win32service.SERVICE_RUNNING:
            try:
                _control(name, win32service.SERVICE_CONTROL_STOP)
            except pywintypes.error as e:
                if e.winerror not in (_ERROR_SERVICE_NOT_ACTIVE, _ERROR_SERVICE_CANNOT_ACCEPT_CTRL):
                    raise
        if time.monotonic() > deadline:
            raise RuntimeError(f"The {name} service did not stop.")
        time.sleep(0.1)


def _set_start(start: int) -> None:
    """How each service is started (automatically, or not at all)."""
    no_change = win32service.SERVICE_NO_CHANGE
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        for name in (DAEMON_SERVICE, SPAWNER_SERVICE):
            try:
                handle = win32service.OpenService(scm, name, win32service.SERVICE_CHANGE_CONFIG)
            except pywintypes.error as e:
                if e.winerror == _ERROR_SERVICE_DOES_NOT_EXIST:
                    continue
                raise
            try:
                win32service.ChangeServiceConfig(handle, no_change, start, no_change,
                                                 None, None, 0, None, None, None, None)
            finally:
                win32service.CloseServiceHandle(handle)
    finally:
        win32service.CloseServiceHandle(scm)


@_said
def start() -> None:
    """The daemon's service, and so the spawner's, which it depends on.
    Enabled first: a stop that did not end (its process killed, the machine
    off) leaves them disabled."""
    _set_start(win32service.SERVICE_AUTO_START)
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        handle = win32service.OpenService(scm, DAEMON_SERVICE, win32service.SERVICE_START)
        try:
            win32service.StartService(handle, None)
        except pywintypes.error as e:
            if e.winerror != _ERROR_SERVICE_ALREADY_RUNNING:
                raise RuntimeError(f"The {DAEMON_SERVICE} service did not start: "
                                   f"{e.strerror}") from None
        finally:
            win32service.CloseServiceHandle(handle)
    finally:
        win32service.CloseServiceHandle(scm)


def state() -> str:
    """The daemon's service as `holm status` tells it: running, failed (it
    ended with an error and has not run since: Windows does not tell whether
    its recovery actions start it again), or stopped."""
    status = _status(DAEMON_SERVICE)
    if status is None:
        return "stopped"
    current = status["CurrentState"]
    if current in (win32service.SERVICE_RUNNING, win32service.SERVICE_START_PENDING,
                   win32service.SERVICE_CONTINUE_PENDING):
        return "running"
    if _failed(status):
        return "failed"
    return "stopped"


def _failed(status: dict) -> bool:
    """Stopped by a failure, and not run since. 1077: not started since
    boot."""
    return (status["CurrentState"] == win32service.SERVICE_STOPPED
            and status["Win32ExitCode"] not in (0, 1077))


def _status(name: str) -> Optional[dict]:
    """The service's status, or None when there is no such service."""
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        try:
            handle = win32service.OpenService(scm, name, win32service.SERVICE_QUERY_STATUS)
        except pywintypes.error as e:
            if e.winerror == _ERROR_SERVICE_DOES_NOT_EXIST:
                return None
            raise
        try:
            return win32service.QueryServiceStatusEx(handle)
        finally:
            win32service.CloseServiceHandle(handle)
    finally:
        win32service.CloseServiceHandle(scm)


def _control(name: str, control: int) -> None:
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        handle = win32service.OpenService(scm, name, win32service.SERVICE_STOP
                                          | win32service.SERVICE_QUERY_STATUS)
        try:
            win32service.ControlService(handle, control)
        finally:
            win32service.CloseServiceHandle(handle)
    finally:
        win32service.CloseServiceHandle(scm)


def _open_process(pid: int):
    if not pid:
        return None
    try:
        return win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
    except pywintypes.error:
        return None                                 # already gone


def _group() -> None:
    try:
        win32net.NetLocalGroupAdd(None, 1, {"name": GROUP,
                                            "comment": "May use Steerholm on this machine."})
    except pywintypes.error as e:
        if e.winerror not in (_ERROR_ALIAS_EXISTS, _NERR_GROUP_EXISTS):
            raise


def _member(sid: str) -> bool:
    resume = 0
    while True:
        members, _, resume = win32net.NetLocalGroupGetMembers(None, GROUP, 0, resume)
        if any(win32security.ConvertSidToStringSid(m["sid"]) == sid for m in members):
            return True
        if not resume:
            return False
