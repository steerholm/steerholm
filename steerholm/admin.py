"""The admin channel: how the CLI asks the daemon to read or change state.

A Unix socket on Linux and macOS, a named pipe on Windows. Either way the OS
tells the daemon which account is on the other end, so who may do what is
decided by the daemon from the connection, never from anything the caller says.

The protocol is one JSON object per line. A request is
`{"op": <name>, "args": {...}}`; the answer is `{"ok": true, "result": ...}` or
`{"ok": false, "error": <message>}`. A streaming request (`holm log --follow`)
gets a line per result until the CLI hangs up, with a `"result": null` line
every second so both ends notice when the other is gone.
"""
import asyncio
import contextlib
import inspect
import json
import logging
import os
import socket
import struct
import sys
from typing import Any, Awaitable, Callable, Dict, Optional, Set

from . import config as _config
from .files import restrict

logger = logging.getLogger("steerholm.admin")

PIPE_NAME = r"\\.\pipe\steerholm"
REQUEST_TIMEOUT = 30.0
# How long the daemon waits for a request on a connection it has accepted.
IDLE_TIMEOUT = 30.0
_LINE_LIMIT = 1024 * 1024
_PIPE_ATTEMPTS = 5
_PIPE_WAIT_MS = 1000

Handler = Callable[[str, Dict[str, Any]], Awaitable[Any]]


class DaemonNotRunning(Exception):
    """Nothing is answering on the admin channel."""


class AdminError(Exception):
    """The daemon refused or failed a request; the message says why."""


class NotAllowed(AdminError):
    """The caller may not use the daemon: the reason is about them."""


class SystemHoldsPipe(AdminError):
    """Windows, STEERHOLM_CONFIG_DIR set: the system install's daemon is on
    the one pipe, so none serves the folder."""


class ChannelInUse(Exception):
    """Another daemon already serves the admin channel."""


# Who may use the daemon besides its own account: members of this group, and
# root / Administrators (as with Docker). Created by the system install.
GROUP = "steerholm"            # on Windows too: group names there ignore case
_ADMINISTRATORS = "S-1-5-32-544"
_SYSTEM = "S-1-5-18"
_DAEMON_SID = _config.DAEMON_SID
JOINED_AFTER_SIGN_IN = (f"You were added to the {GROUP} group after this session started. "
                        f"Sign out and back in (or open a new login shell) to use Steerholm.")
SYSTEM_HOLDS_PIPE = ("The system install's daemon holds the admin channel, and on Windows "
                     "only one daemon runs at a time. Unset STEERHOLM_CONFIG_DIR to use "
                     "it, or stop it (holm stop, with the variable unset) to run your own.")
NOT_ALLOWED = (f"Only members of the {GROUP} group can use Steerholm on this machine. "
               f"Ask an administrator to add you.")


def socket_path():
    """Where this daemon serves: the system install's in the system runtime
    folder, any other in its own folder."""
    if _config.is_steerholm_service(own_identity()):
        return _system_socket()
    return _config.CONFIG_DIR / "admin.sock"


def _system_socket():
    # The runtime folder is root's (the spawner's socket); the daemon's own
    # socket is in its subfolder.
    return _config.system_runtime() / "daemon" / "admin.sock"


def daemon_socket():
    """Where the CLI finds the daemon: the one serving STEERHOLM_CONFIG_DIR
    when it is set (a separate daemon, even beside the system install); else
    the system install's whenever the machine has it, else the caller's own
    (`holm serve`)."""
    if os.environ.get("STEERHOLM_CONFIG_DIR"):
        return socket_path()
    system = _config.system_runtime()
    return _system_socket() if system.is_dir() else socket_path()


def served_channel() -> str:
    """Where this daemon serves its admin channel, for messages."""
    return PIPE_NAME if os.name == "nt" else str(socket_path())


# ── who is on the other end ─────────────────────────────────────────

own_identity = _config.own_identity


# Accounts that can own nothing that runs: root, and on Windows SYSTEM,
# LocalService, NetworkService and every service's virtual account (S-1-5-80).
# A server runs as its owner, and the spawner never launches as these.
_SYSTEM_ACCOUNTS = {"uid:0", "S-1-5-18", "S-1-5-19", "S-1-5-20"}


def is_system_account(identity: str) -> bool:
    return identity in _SYSTEM_ACCOUNTS or identity.startswith("S-1-5-80-")


def account_name(identity: str) -> str:
    """The name of the account an identity stands for, or the identity itself
    if it no longer resolves (an account since deleted)."""
    try:
        if identity.startswith("uid:"):
            import pwd
            return pwd.getpwuid(int(identity[4:])).pw_name
        if os.name == "nt":
            return _sid_account_name(identity)
    except (KeyError, ValueError, OSError, ImportError):    # ImportError: no pwd on Windows
        pass
    return identity


def may_administer(caller: str, own: str, signed_in_groups: Optional[Set[str]] = None) -> bool:
    """Whether `caller` may use the daemon running as `own`: its own account,
    root / Administrators, or a member of GROUP.

    Two checks, as with Docker: the OS lets only the group's members reach the
    channel at all (the socket's group, the pipe's access list), judged by the
    groups of their sign-in, so someone just added signs out and back in once.
    This one reads the account database, so someone removed loses access at
    once, even while their sign-in still lists the group.

    On Windows the database lookup of a domain account's groups needs a domain
    controller; away from one it falls back to `signed_in_groups`, the SIDs
    of the groups in the caller's sign-in, which the pipe's access check has
    trusted already."""
    if caller in (own, "uid:0", _SYSTEM):
        return True
    if os.name == "nt":
        try:
            return bool(_local_groups(caller) & {GROUP.lower(), _account_of(_ADMINISTRATORS)})
        except Exception:
            return bool(signed_in_groups and signed_in_groups & {_group_sid(), _ADMINISTRATORS})
    try:
        uid = int(caller[4:])
        import grp
        import pwd
        account = pwd.getpwuid(uid)
        return grp.getgrnam(GROUP).gr_gid in os.getgrouplist(account.pw_name, account.pw_gid)
    except Exception:
        return False                 # no such account, or no such group (yet)


def _peer_uid(sock: socket.socket) -> int:
    if hasattr(socket, "SO_PEERCRED"):                     # Linux
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", creds)[1]
    if sys.platform == "darwin":
        # LOCAL_PEERCRED (level SOL_LOCAL = 0, option 1) returns a struct xucred:
        # u_int cr_version, uid_t cr_uid, short cr_ngroups, gid_t cr_groups[16].
        creds = sock.getsockopt(0, 1, 76)
        return struct.unpack_from("I", creds, 4)[0]
    raise OSError("Cannot identify the peer of a Unix socket on this platform.")


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    import pywintypes
    import win32con

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _kernel32.GetNamedPipeClientProcessId.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
    _kernel32.GetNamedPipeServerProcessId.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
    _kernel32.WaitNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    _kernel32.SetNamedPipeHandleState.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p,
    )
    _advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    _advapi32.GetTokenInformation.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    _advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    _advapi32.ConvertStringSidToSidW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p))
    _advapi32.LookupAccountSidW.argtypes = (
        wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    )

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    _PIPE_READMODE_BYTE = 0

    def _check(ok) -> None:
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def _process_sid(pid: int) -> str:
        """The SID of the account a process runs as, e.g. `S-1-5-21-…-1001`."""
        process = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        _check(process)
        try:
            token = wintypes.HANDLE()
            _check(_advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)))
            try:
                size = wintypes.DWORD()
                _advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
                buf = ctypes.create_string_buffer(size.value)
                _check(_advapi32.GetTokenInformation(
                    token, _TOKEN_USER, buf, size, ctypes.byref(size)))
                # TOKEN_USER starts with SID_AND_ATTRIBUTES, whose first field is the PSID.
                sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
                text = wintypes.LPWSTR()
                _check(_advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)))
                try:
                    return text.value
                finally:
                    _kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
            finally:
                _kernel32.CloseHandle(token)
        finally:
            _kernel32.CloseHandle(process)

    def _sid_account_name(sid_text: str) -> str:
        """`DOMAIN\\name` for a SID string."""
        sid = ctypes.c_void_p()
        _check(_advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(sid)))
        try:
            name, domain = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
            name_len, domain_len = wintypes.DWORD(256), wintypes.DWORD(256)
            use = wintypes.DWORD()
            _check(_advapi32.LookupAccountSidW(None, sid, name, ctypes.byref(name_len),
                                               domain, ctypes.byref(domain_len), ctypes.byref(use)))
            return f"{domain.value}\\{name.value}" if domain.value else name.value
        finally:
            _kernel32.LocalFree(sid)

    def _local_groups(sid: str) -> set:
        """Lower-case names of the local groups `sid` is in, directly or through
        a domain group."""
        import win32net
        return {g.lower() for g in win32net.NetUserGetLocalGroups(None, _sid_account_name(sid), 1)}

    def _account_of(sid: str) -> str:
        """A well-known account's name on this machine (names are localised)."""
        return _sid_account_name(sid).split("\\")[-1].lower()

    def _wait_for_pipe() -> bool:
        """Wait until an instance of the pipe can be opened; False if none
        becomes free in time, or the pipe is gone."""
        return bool(_kernel32.WaitNamedPipeW(PIPE_NAME, _PIPE_WAIT_MS))

    def _pipe_peer_sid(handle: int, *, server: bool) -> str:
        pid = wintypes.ULONG()
        lookup = (_kernel32.GetNamedPipeServerProcessId if server
                  else _kernel32.GetNamedPipeClientProcessId)
        _check(lookup(handle, ctypes.byref(pid)))
        return _process_sid(pid.value)


def _group_sid():
    """GROUP's SID on this machine, or None before the system install made it."""
    try:
        import win32security
        sid, _, _ = win32security.LookupAccountName(None, GROUP)
        return win32security.ConvertSidToStringSid(sid)
    except Exception:
        return None


def _open_to_group(path) -> None:
    """The socket: read-write for the daemon's account and GROUP (0660) once
    the system install has made the group; this account only (0600) before."""
    try:
        import grp
        os.chown(path, -1, grp.getgrnam(GROUP).gr_gid)
    except (KeyError, PermissionError):
        restrict(path, 0o600)
        return
    restrict(path, 0o660)


def peer_identity(writer: asyncio.StreamWriter) -> str:
    """The account on the other end of an accepted socket connection (the
    Windows pipe identifies its client in AdminServer._pipe_connection)."""
    return f"uid:{_peer_uid(writer.get_extra_info('socket'))}"


# ── daemon side ─────────────────────────────────────────────────────

class AdminServer:
    """Serves admin requests. `handlers` maps an op name to
    `async handler(caller, args)`; a ValueError from it is the refusal the
    caller sees, anything else is logged and reported as an internal error."""

    def __init__(self, handlers: Dict[str, Handler], refusal: Optional[str] = None):
        self._handlers = handlers
        # Set when the daemon cannot use its stored data: every request, from
        # anyone allowed to ask, is answered with it.
        self._refusal = refusal
        self._own = own_identity()
        self._servers = []
        self._pipe = None

    async def start(self) -> None:
        """Open the channel. Raises ChannelInUse when another daemon serves it:
        a second daemon on another port must not take the CLI's channel over."""
        refuse_if_taken()
        if os.name == "nt":
            from . import winpipe
            loop = asyncio.get_running_loop()
            grants = [(self._own, win32con.GENERIC_ALL), (_ADMINISTRATORS, winpipe.READ_WRITE)]
            group = _group_sid()
            if group:
                grants.append((group, winpipe.READ_WRITE))
            self._pipe = winpipe.PipeServer(
                PIPE_NAME, winpipe.security(self._own, grants),
                lambda handle: self._pipe_connection(handle, loop)).start()
            return
        path = socket_path()
        # Nothing answers on it, so a socket file left here is a stopped
        # daemon's, and binding needs it gone.
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self._connection, path=str(path), limit=_LINE_LIMIT)
        _open_to_group(path)
        self._servers = [server]

    async def close(self) -> None:
        if self._pipe is not None:
            await asyncio.to_thread(self._pipe.close)
            self._pipe = None
        for server in self._servers:
            server.close()
        if os.name != "nt":
            for server in self._servers:
                await server.wait_closed()
            socket_path().unlink(missing_ok=True)
        self._servers = []

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            caller = peer_identity(writer)
            try:
                line = await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT)
            except TimeoutError:
                return   # connected and never asked; don't hold the connection
            if not line:
                return
            # aclosing: when the CLI hangs up mid-stream, end the request's stream
            # now, not whenever the generator happens to be collected.
            async with contextlib.aclosing(self.answers(caller, line)) as answers:
                async for answer in answers:
                    writer.write(answer)
                    await writer.drain()
        except ConnectionError:
            pass         # the CLI hung up, e.g. Ctrl-C on `holm log --follow`
        except Exception as e:
            logger.error("Admin connection failed: %s", e)
        finally:
            writer.close()

    def _pipe_connection(self, handle, loop) -> None:
        """One connection on the Windows pipe, on its own thread: the request
        is answered on the event loop, the answers written here."""
        from . import winpipe
        try:
            line = winpipe.read_line(handle, _LINE_LIMIT, timeout=IDLE_TIMEOUT)
        except (ValueError, pywintypes.error):
            return       # connected and never asked; don't hold the connection
        caller, groups = winpipe.client_identity(handle)
        answers = self.answers(caller, line, groups)
        try:
            while True:
                try:
                    answer = asyncio.run_coroutine_threadsafe(_awaited(answers.__anext__()),
                                                              loop).result()
                except StopAsyncIteration:
                    return
                winpipe.write(handle, answer)
        except pywintypes.error:
            pass             # the CLI hung up, e.g. Ctrl-C on `holm log --follow`
        finally:
            # End the request's stream now, as aclosing does for the socket.
            asyncio.run_coroutine_threadsafe(_awaited(answers.aclose()), loop).result()

    async def answer(self, caller: str, line: bytes) -> bytes:
        """The encoded answer to one request line from `caller`."""
        return _encode(await self._single(caller, line))

    async def answers(self, caller: str, line: bytes, signed_in_groups=None):
        """Every encoded answer to one request line: one, or a stream."""
        op, handler, args, refusal = self._resolve(caller, line, signed_in_groups)
        if refusal is not None:
            yield _encode(refusal)
            return
        if not inspect.isasyncgenfunction(handler):
            yield _encode(await self._call(op, handler, caller, args))
            return
        try:
            async with contextlib.aclosing(handler(caller, args)) as results:
                async for result in results:
                    yield _encode({"ok": True, "result": result})
        except ValueError as e:
            yield _encode({"ok": False, "error": str(e)})
        except Exception as e:
            logger.exception("Admin request '%s' failed", op)
            yield _encode({"ok": False, "error": f"The daemon could not complete the request: {e}"})

    async def _single(self, caller: str, line: bytes) -> dict:
        op, handler, args, refusal = self._resolve(caller, line)
        if refusal is not None:
            return refusal
        return await self._call(op, handler, caller, args)

    def _resolve(self, caller: str, line: bytes, signed_in_groups=None):
        """(op, handler, args, None) for a request, or a refusal in last place."""
        if not may_administer(caller, self._own, signed_in_groups):
            logger.warning("Refused an admin request from %s.", caller)
            return None, None, None, {"ok": False, "error": NOT_ALLOWED}
        if self._refusal is not None:
            return None, None, None, {"ok": False, "error": self._refusal}
        try:
            request = json.loads(line)
            op, args = request["op"], request.get("args") or {}
            if not isinstance(op, str) or not isinstance(args, dict):
                raise TypeError
        except (ValueError, KeyError, TypeError, AttributeError):
            return None, None, None, {"ok": False, "error": "Malformed request."}
        handler = self._handlers.get(op)
        if handler is None:
            return op, None, None, {
                "ok": False,
                "error": f"Unknown request '{op}'. Is the CLI the same version as the daemon?",
            }
        return op, handler, args, None

    async def _call(self, op: str, handler: Handler, caller: str, args: dict) -> dict:
        try:
            return {"ok": True, "result": await handler(caller, args)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            logger.exception("Admin request '%s' failed", op)
            return {"ok": False, "error": f"The daemon could not complete the request: {e}"}


async def _awaited(awaitable):
    """`awaitable` as a coroutine, which run_coroutine_threadsafe requires."""
    return await awaitable


def _encode(answer: dict) -> bytes:
    return json.dumps(answer).encode("utf-8") + b"\n"


# ── CLI side ────────────────────────────────────────────────────────

def request(op: str, **args) -> Any:
    """Send one request to the daemon and return its result.

    Raises DaemonNotRunning when nothing answers, AdminError when the daemon
    refuses or fails the request.
    """
    for raw in _answers(op, args):
        return parse_answer(raw)
    return parse_answer(b"")          # hung up without answering


def stream(op: str, **args):
    """Send a streaming request and yield each result until the daemon stops
    sending. Closing the generator hangs up, which ends the stream."""
    for raw in _answers(op, args):
        result = parse_answer(raw)
        if result is not None:        # null is the daemon's keep-alive
            yield result


def _answers(op: str, args: dict):
    """Each answer line the daemon sends to one request."""
    try:
        with _open_channel() as (read, write):
            write(encode_request(op, args))
            yield from _lines(read)
    except TimeoutError:
        raise AdminError(f"The daemon did not answer within {REQUEST_TIMEOUT:.0f}s.")
    except OSError as e:
        raise AdminError(f"The connection to the daemon failed: {e}")


def encode_request(op: str, args: dict) -> bytes:
    return json.dumps({"op": op, "args": args}).encode("utf-8") + b"\n"


def parse_answer(raw: bytes) -> Any:
    try:
        answer = json.loads(raw)
    except ValueError:
        raise AdminError("The daemon sent an answer that could not be read.")
    if not answer.get("ok"):
        raise AdminError(answer.get("error") or "The daemon refused the request.")
    return answer.get("result")


def _lines(read):
    buf = b""
    while True:
        chunk = read()
        if not chunk:
            if buf:
                yield buf             # cut off mid-line: fails to parse, as it should
            return
        buf += chunk
        while b"\n" in buf:
            line, _, buf = buf.partition(b"\n")
            yield line


def refuse_if_taken() -> None:
    """Raise ChannelInUse if another daemon already serves the admin channel."""
    if _channel_answers():
        # The pipe name is machine-wide; the socket lives in this account's
        # state directory.
        where = "on this machine" if os.name == "nt" else "for this account"
        raise ChannelInUse(
            f"Another Steerholm daemon is already running {where}. "
            "Check with holm status."
        )


def _channel_answers() -> bool:
    """Whether a daemon is serving the admin channel right now."""
    if os.name == "nt":
        try:
            open(PIPE_NAME, "rb").close()
        except FileNotFoundError:
            return False
        except OSError:
            return True      # busy, or another account's: either way it is taken
        return True
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.connect(str(socket_path()))
        except OSError:
            return False
        return True


@contextlib.contextmanager
def _open_channel():
    """(read, write) on a connection to this account's daemon."""
    if os.name == "nt":
        with _open_pipe() as pipe:
            handle = msvcrt.get_osfhandle(pipe.fileno())
            # Any account can create a pipe by this name; only talk to a daemon
            # run by this account, or the system install's (its service's
            # virtual account). The pipe's owner says which, with no access to
            # its process needed.
            from . import winpipe
            owner = winpipe.owner(handle)
            if owner == _DAEMON_SID and os.environ.get("STEERHOLM_CONFIG_DIR"):
                # One pipe for the machine: the folder's daemon is not on it.
                raise SystemHoldsPipe(SYSTEM_HOLDS_PIPE)
            if owner not in (own_identity(), _DAEMON_SID):
                raise AdminError(f"{PIPE_NAME} is not served by Steerholm's daemon.")
            mode = wintypes.DWORD(_PIPE_READMODE_BYTE)
            _check(_kernel32.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None))
            # No timeout on a pipe read, unlike the socket: a blocking read
            # cannot be given one without overlapped I/O.
            yield (lambda: pipe.read(65536)), pipe.write
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(REQUEST_TIMEOUT)
        try:
            sock.connect(str(daemon_socket()))
        except (FileNotFoundError, ConnectionRefusedError):
            raise DaemonNotRunning()
        except PermissionError:
            raise NotAllowed(_refusal()) from None
        yield (lambda: sock.recv(65536)), sock.sendall


def _refusal() -> str:
    """Why the OS kept this caller out. The group is part of a session's
    sign-in, so someone added since signs in again before it counts."""
    try:
        import grp
        import pwd
        group = grp.getgrnam(GROUP)
        if (pwd.getpwuid(os.getuid()).pw_name in group.gr_mem
                and group.gr_gid not in os.getgroups()):
            return JOINED_AFTER_SIGN_IN
    except KeyError:
        pass
    return NOT_ALLOWED


def _open_pipe():
    # Between serving one client and listening for the next, every instance of
    # the pipe can be busy. `open` reports that as a bare EINVAL, so rather than
    # read the error, wait for a free instance the way Windows intends.
    for attempt in range(_PIPE_ATTEMPTS):
        try:
            return open(PIPE_NAME, "r+b", buffering=0)
        except FileNotFoundError:
            raise DaemonNotRunning()
        except PermissionError:
            raise NotAllowed(NOT_ALLOWED) from None
        except OSError:
            if attempt == _PIPE_ATTEMPTS - 1 or not _wait_for_pipe():
                raise
