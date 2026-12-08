"""Named pipes with an access list of their own, served by threads (Windows).

asyncio's pipe server creates every pipe with Windows' default security, which
lets only SYSTEM, Administrators and the pipe's creator write to it. The admin
channel must also let members of the steerholm group in, and the spawner only
the daemon's account, so both serve their pipes here instead: one thread
waits for clients, one more per connection.
"""
import ctypes
import logging
import threading
from typing import Callable, Optional, Sequence, Set, Tuple

import pywintypes
import win32api
import win32con
import win32file
import win32pipe
import win32security

logger = logging.getLogger("steerholm")

BUFFER = 65536
_FIRST_PIPE_INSTANCE = 0x00080000
_REJECT_REMOTE_CLIENTS = 0x00000008
_ERROR_PIPE_CONNECTED = 535
READ_WRITE = win32con.GENERIC_READ | win32con.GENERIC_WRITE
_THREAD_TERMINATE = 0x0001          # the access CancelSynchronousIo needs
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CancelSynchronousIo.argtypes = (ctypes.c_void_p,)


def security(owner: str, grants: Sequence[Tuple[str, int]]):
    """Security attributes allowing each (SID, access) and no one else, owned
    by `owner` — set, not left to Windows, which makes an elevated creator's
    objects Administrators'. A client checks a pipe's owner to know who serves
    it. Handles made with them are not inherited by processes started later."""
    acl = win32security.ACL()
    for sid, access in grants:
        acl.AddAccessAllowedAce(win32security.ACL_REVISION, access,
                                win32security.ConvertStringSidToSid(sid))
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorOwner(win32security.ConvertStringSidToSid(owner), False)
    descriptor.SetSecurityDescriptorDacl(1, acl, 0)
    attributes = win32security.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    # pywin32 makes handles inheritable by default; a process the spawner
    # starts would then be handed every pipe open at that moment.
    attributes.bInheritHandle = 0
    return attributes


def create(name: str, attributes, *, first: bool = False,
           instances: int = win32pipe.PIPE_UNLIMITED_INSTANCES):
    """One instance of the pipe `name`; `first` claims the name, failing if
    anyone already has it."""
    return win32pipe.CreateNamedPipe(
        name, win32pipe.PIPE_ACCESS_DUPLEX | (_FIRST_PIPE_INSTANCE if first else 0),
        win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT
        | _REJECT_REMOTE_CLIENTS,
        instances, BUFFER, BUFFER, 0, attributes)


def connect(pipe, name: Optional[str] = None, timeout: Optional[float] = None) -> None:
    """Wait for a client on `pipe`. With a timeout, give up after it
    (ValueError): opening the pipe ourselves ends ConnectNamedPipe's wait."""
    abandoned = threading.Event()

    def give_up():
        abandoned.set()
        try:
            win32file.CloseHandle(open_pipe(name))
        except pywintypes.error:
            pass

    timer = threading.Timer(timeout, give_up) if timeout is not None else None
    if timer:
        timer.start()
    try:
        win32pipe.ConnectNamedPipe(pipe, None)
    except pywintypes.error as e:
        if e.winerror != _ERROR_PIPE_CONNECTED:     # the client was quicker
            raise
    finally:
        if timer:
            timer.cancel()
    if abandoned.is_set():
        raise ValueError("No one opened the pipe in time.")


def open_pipe(name: str):
    return win32file.CreateFile(name, READ_WRITE, 0, None, win32file.OPEN_EXISTING, 0, None)


def read_line(pipe, limit: int, timeout: Optional[float] = None) -> bytes:
    """One line from `pipe`. With a timeout, a client that sends nothing in
    time is given up on (ValueError): a blocking read takes no timeout of its
    own, so a timer cancels it."""
    late, done = threading.Event(), threading.Event()
    thread = timer = None
    if timeout is not None:
        thread = win32api.OpenThread(_THREAD_TERMINATE, False, threading.get_native_id())

        def give_up():
            late.set()
            # Until the read is over: a cancel landing just before a read
            # starts finds nothing to cancel, so keep cancelling.
            while not done.is_set():
                _kernel32.CancelSynchronousIo(int(thread))
                done.wait(0.2)

        timer = threading.Timer(timeout, give_up)
        timer.start()
    raw = b""
    try:
        while not raw.endswith(b"\n"):
            # Also between reads: a timer firing then has no read to cancel.
            if late.is_set():
                raise ValueError("No request arrived in time.")
            try:
                _, data = win32file.ReadFile(pipe, BUFFER)
            except pywintypes.error:
                if late.is_set():
                    raise ValueError("No request arrived in time.") from None
                raise
            if not data:
                raise ValueError("The request ended early.")
            raw += data
            if len(raw) > limit:
                raise ValueError("The request is too long.")
    finally:
        if timer:
            done.set()
            timer.cancel()
            timer.join()        # a give_up already running ends before its handle does
            thread.Close()
    return raw


def client_identity(pipe) -> Tuple[str, Set[str]]:
    """The account on the other end of a server pipe, and the groups enabled
    in its sign-in, as SIDs. Read by briefly impersonating it — Windows' way
    for a pipe server to know its client, needing no access to the client's
    process. Only after something has been read from the pipe."""
    win32security.ImpersonateNamedPipeClient(pipe)
    try:
        token = win32security.OpenThreadToken(win32api.GetCurrentThread(),
                                              win32con.TOKEN_QUERY, True)
    finally:
        win32security.RevertToSelf()
    try:
        user, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        groups = win32security.GetTokenInformation(token, win32security.TokenGroups)
    finally:
        token.Close()
    return (win32security.ConvertSidToStringSid(user),
            {win32security.ConvertSidToStringSid(sid) for sid, attributes in groups
             if attributes & win32security.SE_GROUP_ENABLED})


def owner(handle) -> str:
    """The SID of the account that owns a pipe: who serves it."""
    descriptor = win32security.GetSecurityInfo(int(handle), win32security.SE_KERNEL_OBJECT,
                                               win32security.OWNER_SECURITY_INFORMATION)
    return win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())


def write(pipe, data: bytes) -> None:
    win32file.WriteFile(pipe, data)


def wait_until_closed(pipe) -> None:
    """Return when the other end closes the pipe, or is gone."""
    try:
        while True:
            win32file.ReadFile(pipe, BUFFER)
    except pywintypes.error:
        pass


def message(error: BaseException) -> str:
    if isinstance(error, pywintypes.error):
        return f"{error.funcname}: {error.strerror}"
    return str(error) or type(error).__name__


class PipeServer:
    """Serves `name` until closed: `handler(handle)` runs on a thread of its
    own for each connection, and the handle is closed after it."""

    def __init__(self, name: str, attributes, handler: Callable):
        self.name, self._attributes, self._handler = name, attributes, handler
        self._closing = threading.Event()
        self._listening = create(name, attributes, first=True)   # the name is ours from here
        self._thread = threading.Thread(target=self._accept, daemon=True)

    def start(self) -> "PipeServer":
        self._thread.start()
        return self

    def close(self) -> None:
        self._closing.set()
        try:                        # wake the accept loop
            win32file.CloseHandle(open_pipe(self.name))
        except pywintypes.error:
            pass
        self._thread.join(5)

    def _accept(self) -> None:
        while not self._closing.is_set():
            handle, self._listening = self._listening, None
            try:
                connect(handle)
            except pywintypes.error:
                handle.Close()
                handle = None
            if self._closing.is_set():
                if handle:
                    handle.Close()
                return
            while self._listening is None and not self._closing.is_set():
                try:
                    self._listening = create(self.name, self._attributes)
                except pywintypes.error as e:
                    logger.error("Could not listen on %s: %s", self.name, message(e))
                    self._closing.wait(1)
            if handle:
                threading.Thread(target=self._serve, args=(handle,), daemon=True).start()

    def _serve(self, handle) -> None:
        try:
            self._handler(handle)
        except Exception:
            logger.exception("A connection on %s failed", self.name)
        finally:
            handle.Close()
