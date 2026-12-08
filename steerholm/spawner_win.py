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
  everything in it when the job is closed.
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
from .spawner import REQUEST_TIMEOUT, STOP_GRACE, SpawnerError, _LINE_LIMIT, owner_refusal
from .winlogon import enable_privileges, s4u_token

logger = logging.getLogger("steerholm.spawner")

DEFAULT_PIPE = r"\\.\pipe\steerholm-spawner"
_SERVER_PIPE = r"\\.\pipe\steerholm-server-"
_SYSTEM = "S-1-5-18"
_FIRST_PIPE_INSTANCE = 0x00080000
_REJECT_REMOTE_CLIENTS = 0x00000008
_PIPE_BUFFER = 65536
_STD_ERROR_HANDLE = -12
# Only one start at a time makes its pipe end inheritable, so no other start's
# handle leaks into a server.
_inherit = threading.Lock()


class StartRequest(BaseModel, strict=True):
    owner: str = Field(pattern=r"^S-1-\d+(-\d+)+$")     # a SID
    command: List[str] = Field(min_length=1)
    env: Dict[str, str] = {}


def check_owner(sid: str, daemon_sid: str):
    """(name, domain) of the account a server may be started as, or ValueError."""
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
    """An owner logged on for one server: token, loaded profile, environment."""

    def __init__(self, name: str, domain: str):
        self.token = s4u_token(name, domain)
        try:
            self.profile = win32profile.LoadUserProfile(
                self.token, {"UserName": name, "Flags": win32profile.PI_NOUI})
            self.home = win32profile.GetUserProfileDirectory(self.token)
            block = win32profile.CreateEnvironmentBlock(self.token, False)
        except BaseException:
            self.token.Close()
            raise
        self.env = {k.upper(): v for k, v in block.items()
                    if k.upper() in DEFAULT_INHERITED_ENV_VARS and not v.startswith("()")}

    def close(self) -> None:
        try:
            win32profile.UnloadUserProfile(self.token, self.profile)
        except pywintypes.error:
            pass                    # still in use by something else; Windows unloads it later
        self.token.Close()


# ── the spawner (SYSTEM) ────────────────────────────────────────────

class WindowsSpawner:
    """Serves the daemon (the account `daemon_sid`) on `pipe` until closed."""

    def __init__(self, daemon_sid: str, pipe: str = DEFAULT_PIPE):
        self.daemon_sid, self.pipe = daemon_sid, pipe
        self._closing = threading.Event()
        self._security = _pipe_security(daemon_sid)
        self._first = True
        enable_privileges(win32con.SE_TCB_NAME, win32con.SE_ASSIGNPRIMARYTOKEN_NAME,
                          win32con.SE_INCREASE_QUOTA_NAME, win32con.SE_BACKUP_NAME,
                          win32con.SE_RESTORE_NAME)
        self._listening = self._instance()   # created now: the name is ours from here
        self._thread = threading.Thread(target=self._accept, daemon=True)

    def start(self) -> "WindowsSpawner":
        logger.info("Spawner listening on %s for %s", self.pipe, self.daemon_sid)
        self._thread.start()
        return self

    def close(self) -> None:
        self._closing.set()
        try:                        # wake the accept loop
            win32file.CloseHandle(_open(self.pipe))
        except pywintypes.error:
            pass
        self._thread.join(5)

    def _instance(self):
        flags = win32pipe.PIPE_ACCESS_DUPLEX | (_FIRST_PIPE_INSTANCE if self._first else 0)
        self._first = False
        return win32pipe.CreateNamedPipe(
            self.pipe, flags,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT
            | _REJECT_REMOTE_CLIENTS,
            win32pipe.PIPE_UNLIMITED_INSTANCES, _PIPE_BUFFER, _PIPE_BUFFER, 0, self._security)

    def _accept(self) -> None:
        while not self._closing.is_set():
            handle, self._listening = self._listening, None
            try:
                _connect(handle)
            except pywintypes.error:
                handle.Close()
                handle = None
            if self._closing.is_set():
                if handle:
                    handle.Close()
                return
            while self._listening is None and not self._closing.is_set():
                try:
                    self._listening = self._instance()
                except pywintypes.error as e:
                    logger.error("Could not listen on %s: %s", self.pipe, _message(e))
                    self._closing.wait(1)
            if handle:
                threading.Thread(target=self._connection, args=(handle,), daemon=True).start()

    def _connection(self, control) -> None:
        # One server's connection failing must not end the spawner's others.
        try:
            self._serve_one(control)
        except Exception:
            logger.exception("A spawner connection failed")
        finally:
            control.Close()

    def _serve_one(self, control) -> None:
        peer = _pipe_peer_sid(int(control), server=False)
        if peer != self.daemon_sid:
            logger.warning("Refused a connection from %s", peer)
            return
        logon = None
        pipes = []                  # (name, handle): the server's stdin, then its stdout
        try:
            request = StartRequest.model_validate_json(_read_line(control))
            logon = Logon(*check_owner(request.owner, self.daemon_sid))
            for _ in range(2):
                name = _SERVER_PIPE + secrets.token_hex(16)
                pipes.append((name, win32pipe.CreateNamedPipe(
                    name, win32pipe.PIPE_ACCESS_DUPLEX | _FIRST_PIPE_INSTANCE,
                    win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT
                    | _REJECT_REMOTE_CLIENTS,
                    1, _PIPE_BUFFER, _PIPE_BUFFER, 0, self._security)))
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
    errors, opened = _stderr()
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
            raise
        finally:
            for handle in handles:
                win32api.SetHandleInformation(handle, win32con.HANDLE_FLAG_INHERIT, 0)
            if opened:
                errors.Close()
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


def _stderr():
    """Where a server's own messages go: the spawner's log, else nowhere.
    (handle, whether it was opened here and so is to be closed)."""
    try:
        handle = win32api.GetStdHandle(_STD_ERROR_HANDLE)
        if handle and int(handle) != -1:
            return handle, False
    except pywintypes.error:
        pass
    return win32file.CreateFile("NUL", win32file.GENERIC_WRITE, 0, None,
                                win32file.OPEN_EXISTING, 0, None), True


def _pipe_security(daemon_sid: str):
    """The spawner's own account may do anything with its pipes; the daemon's
    may read and write; no one else may open them at all."""
    acl = win32security.ACL()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL,
                            win32security.ConvertStringSidToSid(own_identity()))
    acl.AddAccessAllowedAce(win32security.ACL_REVISION,
                            win32con.GENERIC_READ | win32con.GENERIC_WRITE,
                            win32security.ConvertStringSidToSid(daemon_sid))
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorDacl(1, acl, 0)
    attributes = win32security.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    # pywin32 makes handles inheritable by default; a server would then be
    # handed every other server's pipe, other owners' included.
    attributes.bInheritHandle = 0
    return attributes


def _connect(pipe, name: Optional[str] = None, timeout: Optional[float] = None) -> None:
    """Wait for a client on `pipe`. With a timeout, give up after it
    (ValueError): opening the pipe ourselves ends ConnectNamedPipe's wait."""
    abandoned = threading.Event()

    def give_up():
        abandoned.set()
        try:
            win32file.CloseHandle(_open(name))
        except pywintypes.error:
            pass

    timer = threading.Timer(timeout, give_up) if timeout is not None else None
    if timer:
        timer.start()
    try:
        win32pipe.ConnectNamedPipe(pipe, None)
    except pywintypes.error as e:
        if e.winerror != 535:    # ERROR_PIPE_CONNECTED: the client was quicker
            raise
    finally:
        if timer:
            timer.cancel()
    if abandoned.is_set():
        raise ValueError("The daemon did not open the server's pipe in time.")


def _open(name: str):
    return win32file.CreateFile(name, win32file.GENERIC_READ | win32file.GENERIC_WRITE, 0, None,
                                win32file.OPEN_EXISTING, 0, None)


def _read_line(pipe) -> bytes:
    raw = b""
    while not raw.endswith(b"\n"):
        _, data = win32file.ReadFile(pipe, _PIPE_BUFFER)
        if not data:
            raise ValueError("The request ended early.")
        raw += data
        if len(raw) > _LINE_LIMIT:
            raise ValueError("The request is too long.")
    return raw


def _write_line(pipe, message: dict) -> None:
    win32file.WriteFile(pipe, (json.dumps(message) + "\n").encode())


def _wait_until_closed(control) -> None:
    """Return when the daemon closes the connection, or is gone."""
    try:
        while True:
            win32file.ReadFile(control, _PIPE_BUFFER)
    except pywintypes.error:
        pass


def _message(error: BaseException) -> str:
    if isinstance(error, pywintypes.error):
        return f"{error.funcname}: {error.strerror}"
    return str(error) or type(error).__name__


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
        if _pipe_peer_sid(int(control), server=True) not in (_SYSTEM, own_identity()):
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
