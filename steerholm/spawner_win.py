"""The spawner on Windows: starts MCP servers as their owners.

The same job as spawner.py, Windows' way. It runs as SYSTEM, serves only the
daemon's account on its own named pipe, and keeps one connection per server.

- The owner is logged on with S4U (winlogon), their profile loaded and their
  environment built by Windows for that logon (CreateEnvironmentBlock).
- Each server gets two pipes of its own, one each way, under random names only
  the daemon's account may open. Two, not one: a process given one
  synchronous pipe as both stdin and stdout deadlocks, its write queued behind
  its own pending read. The daemon connects to both, then the server is
  started with its stdin and stdout on the spawner's ends — so it never reads
  before the daemon is there — with no window, in a job object that ends
  everything in it when the job is closed. Its stderr is read into the
  spawner's log, a line at a time.
- When the connection closes (the daemon stopped the server, or is gone), the
  server gets STOP_GRACE to exit, then its job ends it and what it started.
  If the spawner itself ends, Windows closes its jobs and so ends every server.

Request: one JSON line {"owner": <SID>, "command": [...], "env": {...}}.
Answers: {"ok": true, "pipes": [<stdin>, <stdout>]} once the owner is logged on, then
{"ok": true, "pid": n} once the server runs; {"ok": false, "error": ...}
instead of either.

Owners: local accounts and Active Directory accounts. Entra ID accounts have
no S4U logon and are refused.
"""
import asyncio
import json
import logging
import os
import secrets
import shutil
import subprocess
import threading
from contextlib import asynccontextmanager
from typing import Dict, List, Optional

import anyio
import anyio.abc
import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32job
import win32pipe
import win32process
import win32profile
import win32security
from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS
from pydantic import BaseModel, Field

from .admin import _pipe_peer_sid, is_system_account, own_identity
from .spawner import (REQUEST_TIMEOUT, STOP_GRACE, SpawnerError, _LINE_LIMIT, _STDERR_LINE,
                      owner_refusal)
from .winlogon import enable_privileges, s4u_token
from .winpipe import (PipeServer, connect as _connect, create as _create, message as _message,
                      open_pipe as _open, wait_until_closed as _wait_until_closed)
from . import winpipe

logger = logging.getLogger("steerholm.spawner")

DEFAULT_PIPE = r"\\.\pipe\steerholm-spawner"
_SERVER_PIPE = r"\\.\pipe\steerholm-server-"
_SYSTEM = "S-1-5-18"
# Only one start at a time makes its pipe end inheritable, so no other start's
# handle leaks into a server.
_inherit = threading.Lock()


class StartRequest(BaseModel, strict=True):
    owner: str = Field(pattern=r"^S-1-\d+(-\d+)+$")     # a SID
    command: List[str] = Field(min_length=1)
    env: Dict[str, str] = {}


def check_owner(sid: str, daemon_sid: str):
    """(name, domain) of the account a server may be started as, or ValueError.

    A spawner not running as SYSTEM — the daemon's own, run as a person (`holm
    serve`) — can only start servers as that person."""
    me = own_identity()
    if me != _SYSTEM:
        if sid != me:
            raise ValueError("This Steerholm runs as your account, so it can start servers "
                             "only as that account.")
        name, domain, _ = win32security.LookupAccountSid(None, win32security.ConvertStringSidToSid(sid))
        return name, domain
    if is_system_account(sid):
        raise ValueError("The spawner never starts a server as SYSTEM or a service account.")
    if sid == daemon_sid:
        raise ValueError("The spawner never starts a server as the daemon's own account.")
    if refusal := owner_refusal(sid):
        raise ValueError(refusal)
    try:
        name, domain, kind = win32security.LookupAccountSid(
            None, win32security.ConvertStringSidToSid(sid))
    except pywintypes.error:
        raise ValueError(f"There is no account {sid}.") from None
    if kind != win32security.SidTypeUser:
        raise ValueError(f"{domain}\\{name} is not a user account.")
    return name, domain


class Logon:
    """An owner logged on for one server: token, loaded profile, environment.
    A spawner not running as SYSTEM starts servers as its own account, with a
    restricted copy of its own token — no logon, and no privilege needed."""

    def __init__(self, name: str, domain: str):
        if own_identity() != _SYSTEM:
            own = win32security.OpenProcessToken(win32api.GetCurrentProcess(),
                                                 win32con.MAXIMUM_ALLOWED)
            try:
                self.token = win32security.CreateRestrictedToken(own, 0, None, None, None)
            finally:
                own.Close()
            self.profile = None             # its own, loaded already
            self.home = win32profile.GetUserProfileDirectory(self.token)
            block = win32profile.CreateEnvironmentBlock(self.token, False)
            self.env = _sdk_names(block)
            return
        self.token = s4u_token(name, domain)
        try:
            self.profile = win32profile.LoadUserProfile(
                self.token, {"UserName": name, "Flags": win32profile.PI_NOUI})
            self.home = win32profile.GetUserProfileDirectory(self.token)
            block = win32profile.CreateEnvironmentBlock(self.token, False)
        except BaseException:
            self.token.Close()
            raise
        self.env = _sdk_names(block)

    def close(self) -> None:
        if self.profile is not None:
            # Detached first: UnloadUserProfile closes the key itself, and the
            # PyHKEY would close it again when collected, by then perhaps
            # another thread's handle that reused its value.
            try:
                win32profile.UnloadUserProfile(self.token, self.profile.Detach())
            except pywintypes.error:
                pass                # still in use by something else; Windows unloads it later
        self.token.Close()


def _sdk_names(block: Dict[str, str]) -> Dict[str, str]:
    """The variables the MCP SDK passes on, from an environment block."""
    return {k.upper(): v for k, v in block.items()
            if k.upper() in DEFAULT_INHERITED_ENV_VARS and not v.startswith("()")}


# ── the spawner (SYSTEM) ────────────────────────────────────────────

class WindowsSpawner:
    """Serves the daemon (the account `daemon_sid`) on `pipe` until closed."""

    def __init__(self, daemon_sid: str, pipe: str = DEFAULT_PIPE):
        self.daemon_sid, self.pipe = daemon_sid, pipe
        self._security = _pipe_security(daemon_sid)
        enable_privileges(win32con.SE_TCB_NAME, win32con.SE_ASSIGNPRIMARYTOKEN_NAME,
                          win32con.SE_INCREASE_QUOTA_NAME, win32con.SE_BACKUP_NAME,
                          win32con.SE_RESTORE_NAME)
        self._server = PipeServer(pipe, self._security, self._serve_one)

    def start(self) -> "WindowsSpawner":
        logger.info("Spawner listening on %s for %s", self.pipe, self.daemon_sid)
        self._server.start()
        return self

    def close(self) -> None:
        self._server.close()

    def _serve_one(self, control) -> None:
        try:
            line = winpipe.read_line(control, _LINE_LIMIT, timeout=REQUEST_TIMEOUT)
        except (ValueError, pywintypes.error):
            return                  # connected and never asked
        peer, _ = winpipe.client_identity(control)
        if peer != self.daemon_sid:
            logger.warning("Refused a connection from %s", peer)
            return
        logon = None
        pipes = []                  # (name, handle): the server's stdin, then its stdout
        try:
            request = StartRequest.model_validate_json(line)
            logon = Logon(*check_owner(request.owner, self.daemon_sid))
            for _ in range(2):
                name = _SERVER_PIPE + secrets.token_hex(16)
                pipes.append((name, _create(name, self._security, first=True, instances=1)))
        except (ValueError, OSError, pywintypes.error) as e:
            for _, handle in pipes:
                handle.Close()
            if logon:
                logon.close()
            logger.warning("Refused to start a server: %s", _message(e))
            _write_line(control, {"ok": False, "error": _message(e)})
            return
        job = process = None
        try:
            _write_line(control, {"ok": True, "pipes": [name for name, _ in pipes]})
            # The daemon opens its ends; only then does the server start, so it
            # never reads from a pipe nobody is on.
            for name, handle in pipes:
                _connect(handle, name, timeout=REQUEST_TIMEOUT)
                if _pipe_peer_sid(int(handle), server=False) != self.daemon_sid:
                    raise ValueError("Someone other than the daemon opened the server's pipe.")
            env = {**logon.env, **request.env}
            job, process, pid = _start(logon, request.command, env, pipes[0][1], pipes[1][1])
            _write_line(control, {"ok": True, "pid": pid})
            logger.info("Started %s as %s (pid %d)", request.command[0], request.owner, pid)
        except (ValueError, OSError, pywintypes.error) as e:
            logger.warning("Could not start a server: %s", _message(e))
            try:
                _write_line(control, {"ok": False, "error": _message(e)})
            except pywintypes.error:
                pass
        finally:
            for _, handle in pipes:
                handle.Close()      # the server holds its own copies
        try:
            if process:
                _wait_until_closed(control)
        finally:
            if process:
                _stop(job, process)
            logon.close()


def _start(logon: Logon, command: List[str], env: Dict[str, str], stdin, stdout):
    executable = shutil.which(command[0], path=env.get("PATH")) or command[0]
    command_line = subprocess.list2cmdline([executable, *command[1:]])
    # The server's stderr, read into the spawner's log: a pipe whose reading
    # end stays here.
    reading, errors = win32pipe.CreatePipe(None, 0)
    startup = win32process.STARTUPINFO()
    startup.dwFlags = win32con.STARTF_USESTDHANDLES
    startup.hStdInput, startup.hStdOutput, startup.hStdError = stdin, stdout, errors
    job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    with _inherit:
        handles = [int(stdin), int(stdout), int(errors)]
        for handle in handles:
            win32api.SetHandleInformation(handle, win32con.HANDLE_FLAG_INHERIT, 1)
        try:
            # Suspended until it is in its job, so nothing it starts escapes it.
            process, thread, pid, _ = win32process.CreateProcessAsUser(
                logon.token, None, command_line, None, None, True,
                win32con.CREATE_SUSPENDED | win32con.CREATE_NO_WINDOW
                | win32con.CREATE_UNICODE_ENVIRONMENT,
                env, logon.home, startup)
        except BaseException:
            job.Close()
            reading.Close()
            raise
        finally:
            for handle in handles:
                win32api.SetHandleInformation(handle, win32con.HANDLE_FLAG_INHERIT, 0)
            errors.Close()                  # the server holds its own copy
    threading.Thread(target=_log_stderr, args=(reading, os.path.basename(executable), pid),
                     daemon=True).start()
    try:
        win32job.AssignProcessToJobObject(job, process)
        win32process.ResumeThread(thread)
    except BaseException:
        win32process.TerminateProcess(process, 1)
        job.Close()
        raise
    finally:
        thread.Close()
    return job, process, pid


def _stop(job, process) -> None:
    """The daemon has closed its end, which asks the server to exit: it gets
    STOP_GRACE, then its job ends it and everything it started."""
    try:
        if win32event.WaitForSingleObject(process, int(STOP_GRACE * 1000)) == win32con.WAIT_TIMEOUT:
            win32job.TerminateJobObject(job, 1)
    finally:
        process.Close()
        job.Close()             # kill-on-close: whatever it started is ended too


def _log_stderr(reading, name: str, pid: int) -> None:
    """A server's stderr, a line at a time, until every process holding its
    end has ended. A line is cut at _STDERR_LINE, as on Unix."""
    buffered = b""
    try:
        while True:
            try:
                _, chunk = win32file.ReadFile(reading, _STDERR_LINE)
            except pywintypes.error:
                break                       # broken pipe: no writer left
            lines, buffered = _lines(buffered + chunk)
            for line in lines:
                _log_line(name, pid, line)
        if buffered:
            _log_line(name, pid, buffered)
    finally:
        reading.Close()


def _lines(buffered: bytes):
    """The whole lines in `buffered`, each cut at _STDERR_LINE, and what is
    left of it."""
    lines = []
    while True:
        end = buffered.find(b"\n", 0, _STDERR_LINE + 1)
        if end >= 0:
            lines.append(buffered[:end])
            buffered = buffered[end + 1:]
        elif len(buffered) >= _STDERR_LINE:
            lines.append(buffered[:_STDERR_LINE])
            buffered = buffered[_STDERR_LINE:]
        else:
            return lines, buffered


def _log_line(name: str, pid: int, line: bytes) -> None:
    logger.info("[%s %d] %s", name, pid, line.decode(errors="replace").rstrip())


def _pipe_security(daemon_sid: str):
    """The spawner's own account may do anything with its pipes; the daemon's
    may read and write; no one else may open them at all."""
    return winpipe.security(own_identity(), [(own_identity(), win32con.GENERIC_ALL),
                                             (daemon_sid, winpipe.READ_WRITE)])


def _read_line(pipe) -> bytes:
    return winpipe.read_line(pipe, _LINE_LIMIT)


def _write_line(pipe, message: dict) -> None:
    winpipe.write(pipe, (json.dumps(message) + "\n").encode())


# ── the daemon's side ───────────────────────────────────────────────

@asynccontextmanager
async def launch(pipe: str, owner_sid: str, command: List[str], env: Dict[str, str]):
    """Have the spawner start a server as `owner_sid`; yields a stream to the
    server's stdin and stdout. Leaving it lets the spawner stop the server."""
    control = await anyio.to_thread.run_sync(_ask, pipe, owner_sid, command, env)
    try:
        stream = await _server_stream(control)
        try:
            yield stream
        finally:
            await stream.aclose()
    finally:
        win32file.CloseHandle(control)


async def _server_stream(control) -> "_PipeStream":
    try:
        answer = json.loads(await anyio.to_thread.run_sync(_read_line, control))
        if not answer.get("ok"):
            raise SpawnerError(answer.get("error") or "The spawner refused.")
        stdin, stdout = answer["pipes"]
        loop = asyncio.get_running_loop()
        writing, protocol = await loop.create_pipe_connection(
            lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()), stdin)
        reader = asyncio.StreamReader()
        try:
            reading, _ = await loop.create_pipe_connection(
                lambda: asyncio.StreamReaderProtocol(reader), stdout)
        except BaseException:
            writing.close()
            raise
        stream = _PipeStream(reader, asyncio.StreamWriter(writing, protocol, None, loop), reading)
    except (pywintypes.error, ValueError, OSError) as e:
        raise SpawnerError(f"The spawner failed: {_message(e)}") from None
    try:
        started = json.loads(await anyio.to_thread.run_sync(_read_line, control))
    except (pywintypes.error, ValueError, OSError) as e:
        await stream.aclose()
        raise SpawnerError(f"The spawner failed: {_message(e)}") from None
    if not started.get("ok"):
        await stream.aclose()
        raise SpawnerError(started.get("error") or "The spawner could not start it.")
    return stream


def _ask(pipe: str, owner_sid: str, command: List[str], env: Dict[str, str]):
    try:
        win32pipe.WaitNamedPipe(pipe, 2000)
        control = _open(pipe)
    except pywintypes.error as e:
        raise SpawnerError(f"The spawner is not answering at {pipe}: {e.strerror}") from None
    try:
        # Only SYSTEM — or, in tests, this account — may stand behind the
        # name: someone else could have taken it while the spawner was down.
        if winpipe.owner(control) not in (_SYSTEM, own_identity()):
            raise SpawnerError(f"Something other than the spawner is serving {pipe}.")
        _write_line(control, {"owner": owner_sid, "command": command, "env": env})
    except BaseException as e:
        win32file.CloseHandle(control)
        if isinstance(e, pywintypes.error):
            raise SpawnerError(f"The spawner failed: {_message(e)}") from None
        raise
    return control


class _PipeStream(anyio.abc.ByteStream):
    """asyncio's two pipe connections — to the server's stdin and from its
    stdout — as the anyio stream socket_transport reads."""

    def __init__(self, reader: "asyncio.StreamReader", writer: "asyncio.StreamWriter", reading):
        self._reader, self._writer, self._reading = reader, writer, reading

    async def receive(self, max_bytes: int = 65536) -> bytes:
        data = await self._reader.read(max_bytes)
        if not data:
            raise anyio.EndOfStream
        return data

    async def send(self, item: bytes) -> None:
        try:
            self._writer.write(item)
            await self._writer.drain()
        except (ConnectionError, OSError):
            raise anyio.BrokenResourceError from None

    async def send_eof(self) -> None:
        self._writer.close()

    async def aclose(self) -> None:
        self._writer.close()        # the server reads end-of-input
        self._reading.close()
