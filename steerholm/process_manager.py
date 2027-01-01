import asyncio
import contextlib
import logging
import os
import secrets
import shlex
import shutil
import tempfile
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

import anyio
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from .sockettransport import socket_transport
from .models import Server, ServerType

logger = logging.getLogger("steerholm")

# A server that hasn't completed its MCP handshake within this budget is treated
# as failed, so one misbehaving server can't hang reconcile indefinitely.
CONNECT_TIMEOUT = 120  # seconds


def split_command(command: str) -> List[str]:
    """Split a server's command as its OS does: on Windows by Windows' own rules
    (backslashes kept, only double quotes group words), which the Windows
    spawner's list2cmdline reverses; elsewhere as a POSIX shell does."""
    if os.name != "nt":
        return shlex.split(command)
    # An unquoted program name ends at the first space, so a leading space
    # would make it empty; an empty command would name the running program.
    command = command.lstrip(" \t")
    if not command:
        return []
    import ctypes
    from ctypes import wintypes
    shell32, kernel32 = ctypes.windll.shell32, ctypes.windll.kernel32
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    count = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(command, ctypes.byref(count))
    if not argv:
        raise ctypes.WinError()
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        kernel32.LocalFree(ctypes.cast(argv, wintypes.HLOCAL))


@dataclass
class ServerHealth:
    state: str
    error: Optional[str] = None


class ServerProcess:
    """A connection to one MCP server.

    The MCP client contexts (`stdio_client` / `streamable_http_client` and
    `ClientSession`) are opened AND closed inside a single dedicated task
    (`_run`). anyio's structured concurrency requires the task that enters a
    cancel scope to be the one that exits it; opening in the reconcile task and
    closing from the shutdown task (an `AsyncExitStack.aclose()` elsewhere) raised
    "Attempted to exit cancel scope in a different task", which corrupted shutdown
    and left the daemon holding its port. `stop()` signals `_run` to unwind on its
    own task instead.
    """

    def __init__(self, server: Server, spawner: Optional[str] = None):
        self.server_config = server
        self._spawner = spawner             # where a stdio server is started: SteerholmDaemon
        self.session: Optional[ClientSession] = None
        self._session_lock = anyio.Lock()
        self.tools: List = []               # cached tool list from the last start
        self.started_at: Optional[float] = None  # time.monotonic() when it went live
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()       # set once connected OR failed
        self._error: Optional[BaseException] = None

    async def start(self):
        logger.info(f"Starting server {self.server_config.name}...")
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=CONNECT_TIMEOUT)
        except asyncio.CancelledError:
            # Cancelled mid-start — the daemon shutting down while servers are
            # still coming up. Not registered anywhere yet, so nothing else would
            # ever stop it: unwind it on its own task, where its contexts live.
            self._stop.set()
            self._task.cancel()
            raise
        except asyncio.TimeoutError:
            logger.error(
                f"Server {self.server_config.name} did not connect within "
                f"{CONNECT_TIMEOUT}s."
            )
            await self.stop()
            raise TimeoutError(
                f"Server {self.server_config.name} did not connect within "
                f"{CONNECT_TIMEOUT}s"
            )
        if self._error is not None:
            # _run already unwound its own contexts; just surface the failure.
            with contextlib.suppress(Exception):
                await self._task
            raise self._error

    async def _run(self):
        """Own the connection for its whole lifetime: open the contexts, stay
        alive until asked to stop, then close them here — all on this task."""
        try:
            if self.server_config.server_type == ServerType.http:
                async with streamable_http_client(self.server_config.url) as (read, write, _):
                    await self._serve_session(read, write)
            else:
                parts = split_command(self.server_config.command)
                if not parts:
                    raise ValueError(
                        f"Invalid empty command for {self.server_config.name}"
                    )
                if not self._spawner:
                    raise RuntimeError("No spawner to start the server with.")
                # Always through a spawner, which starts it as its owner and
                # hands back its stdin and stdout.
                async with _launcher()(self._spawner, self._owner_id(), parts,
                                       self.server_config.env) as stream:
                    async with socket_transport(stream) as (read, write):
                        await self._serve_session(read, write)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(
                f"Failed to start/connect to {self.server_config.name}: {e}"
            )
            self._error = e
        finally:
            self.session = None
            self._ready.set()

    def _owner_id(self):
        """The owner as the spawner takes it: a uid, or on Windows a SID."""
        owner = self.server_config.owner
        if owner is not None and os.name == "nt" and owner.id.startswith("S-"):
            return owner.id
        if owner is not None and owner.id.startswith("uid:"):
            return int(owner.id[4:])
        raise ValueError(f"Server {self.server_config.name} has no owner to run as.")

    async def _serve_session(self, read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            self.tools = tools.tools
            self.session = session
            self.started_at = time.monotonic()
            logger.info(
                f"Connected to {self.server_config.name}. "
                f"Provides {len(tools.tools)} tools."
            )
            self._ready.set()
            await self._stop.wait()

    async def stop(self):
        logger.info(f"Stopping server {self.server_config.name}...")
        self._stop.set()
        task = self._task
        if task is not None and not task.done():
            done, _ = await asyncio.wait({task}, timeout=10)
            if not done:
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.session = None
        logger.info(f"Server {self.server_config.name} stopped.")

    async def list_tools(self):
        if not self.session:
            return []
        async with self._session_lock:
            return await self.session.list_tools()

    async def call_tool(self, name: str, arguments: dict):
        if not self.session:
            raise RuntimeError(f"Server {self.server_config.name} not connected")
        async with self._session_lock:
            return await self.session.call_tool(name, arguments)


def _launcher():
    # Loaded when a server starts, not with this module: on Windows it brings
    # in LSA and pywin32.
    if os.name == "nt":
        from .spawner_win import launch
    else:
        from .spawner import launch
    return launch


class SteerholmDaemon:
    def __init__(self):
        # Every stdio server is started through a spawner (open_spawner).
        self.spawner: Optional[str] = None
        # Whether that spawner can start servers as other accounts: the system
        # install's, or the daemon's own when it runs as root / SYSTEM. If not,
        # it starts them only as `self.account`, the daemon's own.
        self.privileged = False
        self.account: Optional[str] = None
        self._own_spawner = None
        self._own_folder: Optional[str] = None     # the Unix one's socket folder
        self.shared_processes: Dict[str, ServerProcess] = {}
        self.server_health: Dict[str, ServerHealth] = {}

    async def open_spawner(self) -> None:
        """Choose the spawner, by who the daemon runs as.

        As the system install's service account, the privileged spawner at its
        fixed place: that account must never run a server itself, so there is
        no fallback; servers fail if it is not answering. As anyone else —
        `holm serve`, a container, CI — a spawner of its own, in this process,
        which can start servers only as that account."""
        from .config import is_steerholm_service, own_identity
        me = own_identity()
        self.account = me
        self.privileged = is_steerholm_service(me) or me in ("uid:0", "S-1-5-18")
        if is_steerholm_service(me):
            if os.name == "nt":
                from .spawner_win import DEFAULT_PIPE as address
            else:
                from .spawner import DEFAULT_SOCKET as address
            self.spawner = address
            return
        if os.name == "nt":
            from .spawner_win import WindowsSpawner
            pipe = rf"\\.\pipe\steerholm-spawner-{os.getpid()}-{secrets.token_hex(4)}"
            self._own_spawner = WindowsSpawner(me, pipe).start()
            self.spawner = pipe
            return
        from .spawner import run_spawner
        # Short: macOS caps a Unix socket path at 104 bytes.
        self._own_folder = tempfile.mkdtemp(prefix="holm", dir="/tmp")
        path = os.path.join(self._own_folder, "spawner.sock")
        self._own_spawner = asyncio.create_task(
            run_spawner(path, os.getuid(), handle_signals=False))
        for _ in range(200):
            if os.path.exists(path) or self._own_spawner.done():
                break
            await asyncio.sleep(0.01)
        if not os.path.exists(path):
            await self.close_spawner()
            raise RuntimeError("The daemon's own spawner did not start.")
        self.spawner = path

    async def close_spawner(self) -> None:
        """End the daemon's own spawner, if it has one."""
        own, self._own_spawner = self._own_spawner, None
        folder, self._own_folder = self._own_folder, None
        if own is not None:
            if os.name == "nt":
                await asyncio.to_thread(own.close)
            else:
                own.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await own
        if folder:
            shutil.rmtree(folder, ignore_errors=True)

    async def start_shared_server(self, server: Server):
        proc = ServerProcess(server, spawner=self.spawner)
        # Reported while it comes up: the daemon answers before its servers have
        # started, and "stopped" would say the opposite of what is happening.
        self.server_health[server.name] = ServerHealth(state="starting")
        try:
            await proc.start()
        except asyncio.CancelledError:
            self.server_health.pop(server.name, None)
            raise
        except Exception as exc:
            self.shared_processes.pop(server.name, None)
            self.server_health[server.name] = ServerHealth(
                state="failed",
                error=str(exc),
            )
            raise

        self.shared_processes[server.name] = proc
        self.server_health[server.name] = ServerHealth(state="healthy")

    async def stop_shared_server(self, name: str):
        if name in self.shared_processes:
            await self.shared_processes[name].stop()
            del self.shared_processes[name]
        self.server_health.pop(name, None)

    async def stop_all_shared(self):
        # Stop concurrently so one server with a slow/hung teardown can't
        # serialize the whole shutdown past the service manager's stop budget.
        await asyncio.gather(
            *(self.stop_shared_server(name)
              for name in list(self.shared_processes.keys())),
            return_exceptions=True,
        )

    def mark_starting(self, name: str) -> None:
        """Report a server as starting before its start is reached."""
        self.server_health[name] = ServerHealth(state="starting")

    def get_shared_process(self, name: str) -> Optional[ServerProcess]:
        return self.shared_processes.get(name)

    def get_server_health(self, name: str) -> Optional[ServerHealth]:
        return self.server_health.get(name)
