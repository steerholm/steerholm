"""The spawner: starts MCP servers as their owners (Linux and macOS).

In the system install the daemon runs as a service account and each stdio
server must run as the account that added it. Only root can start a process as
another account, so this small root process does it, and nothing else: it runs
no MCP, reads no configuration, and does only what one account — the daemon's —
asks of it, within limits of its own.

One connection per server. The daemon connects, asks for a server to be
started as its owner, and gets back one end of a socket whose other end is the
server's stdin and stdout; it then talks MCP over it (sockettransport). The
connection stays open for as long as the server runs. When it closes — the
daemon stopped the server, or the daemon itself has gone — the spawner waits
for the server to exit, as MCP's stdio shutdown asks of a server whose input
has closed, and ends its whole process group if it does not.

The request is one JSON line: {"owner": <uid>, "command": [...], "env": {...}};
the answer one JSON line, {"ok": true, "pid": n} with the socket attached, or
{"ok": false, "error": <message>}.
"""
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import anyio
from anyio.abc import SocketAttribute, UNIXSocketStream
from pydantic import BaseModel, Field

from .accountenv import AccountEnvError, account_env, run_as
from .config import FIRST_USER_UID, system_runtime
from .admin import _peer_uid

logger = logging.getLogger("steerholm.spawner")

DEFAULT_SOCKET = str(system_runtime() / "spawner.sock")
# How long a server has to exit once its input has closed, then to end once it
# is asked to: the MCP SDK's own figures.
STOP_GRACE = 2.0
REQUEST_TIMEOUT = 30.0
_LINE_LIMIT = 1024 * 1024


class SpawnerError(RuntimeError):
    """The spawner refused or could not start a server; the message says why."""


class StartRequest(BaseModel, strict=True):
    owner: int = Field(ge=0, lt=2**32)          # a uid
    command: List[str] = Field(min_length=1)    # the program, then its arguments
    env: Dict[str, str] = {}                    # the server's own, over its owner's


ENTRA_REFUSAL = ("Steerholm cannot run servers as a Microsoft Entra ID account: Windows can "
                 "start a process as one only while it is signed in.")


def owner_refusal(identity: str) -> Optional[str]:
    """Why the spawner can never start a server as `identity` (a `uid:<n>` or a
    SID), known from the identity alone; None when only its account can tell.
    The daemon asks at `add server`, so the refusal comes before anything is
    saved, not later as a failed start."""
    if identity.startswith("uid:"):
        uid = int(identity[4:])
        if 0 < uid < FIRST_USER_UID:
            return (f"uid {uid} is a system account; the spawner starts servers only as "
                    f"people's accounts.")
        return None
    if identity.startswith("S-1-12-1-"):
        return ENTRA_REFUSAL
    if identity.startswith("S-") and not identity.startswith("S-1-5-21-"):
        return f"{identity} is not a person's account."
    return None


def check_owner(uid: int, daemon_uid: int) -> Any:
    """The account a server may be started as, or ValueError. The daemon is
    trusted to name the owner; these limits hold whatever it asks.

    A spawner that is not root — the daemon's own, run as a person (`holm
    serve`, a container) — can only start servers as that person."""
    import pwd
    me = os.geteuid()
    if me != 0:
        if uid != me:
            name = pwd.getpwuid(me).pw_name
            raise ValueError(f"This Steerholm runs as {name}, so it can start servers only "
                             f"as {name}.")
        return pwd.getpwuid(uid)
    if uid == 0:
        raise ValueError("The spawner never starts a server as root.")
    if uid == daemon_uid:
        raise ValueError("The spawner never starts a server as the daemon's own account.")
    if refusal := owner_refusal(f"uid:{uid}"):
        raise ValueError(refusal)
    try:
        return pwd.getpwuid(uid)
    except KeyError:
        raise ValueError(f"There is no account with uid {uid}.") from None


# ── the spawner (root) ──────────────────────────────────────────────

def prepare_runtime(daemon_uid: int) -> None:
    """The system install's runtime folder, made at every start (macOS empties
    /var/run at boot). Root's, with the spawner's socket in it: what root
    makes there no other account can swap. The daemon's socket is in a
    subfolder of its own. Both open to the steerholm group (0750)."""
    import grp
    import pwd
    from .admin import GROUP
    try:
        gid = grp.getgrnam(GROUP).gr_gid
    except KeyError:
        gid = pwd.getpwuid(daemon_uid).pw_gid
    runtime = system_runtime()
    runtime.mkdir(parents=True, exist_ok=True)
    os.chown(runtime, 0, gid)
    os.chmod(runtime, 0o750)
    daemon = runtime / "daemon"
    # Left by an earlier build, whose folder was the daemon's: not a folder of
    # root's making.
    if daemon.is_symlink() or (daemon.exists() and not daemon.is_dir()):
        daemon.unlink()
    daemon.mkdir(exist_ok=True)
    os.chown(daemon, daemon_uid, gid)
    os.chmod(daemon, 0o750)


async def run_spawner(socket_path: str, daemon_uid: int, handle_signals: bool = True) -> None:
    """Serve the daemon (the account `daemon_uid`) until stopped. As its own
    process it stops on SIGTERM / SIGINT; inside the daemon (`handle_signals`
    False) the daemon's own handling of them must stay in place."""
    path = Path(socket_path)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    # Made under another name and renamed into place once it listens and is
    # the daemon's: its name is what the daemon waits for, so it appears only
    # ready. Only the daemon's account can connect; the peer check below is the
    # rule, this keeps everyone else from reaching it at all. Changed by name:
    # safe as the folder is root's (prepare_runtime), or, inside a person's
    # daemon, theirs.
    making = path.with_name(path.name + ".new")
    making.unlink(missing_ok=True)
    listener = await anyio.create_unix_listener(making, mode=0o600)
    os.chown(making, daemon_uid, -1)
    os.rename(making, path)
    logger.info("Spawner listening on %s for uid %d", path, daemon_uid)
    try:
        await _serve(listener, path, daemon_uid, handle_signals)
    finally:
        # Gone with the spawner: what waits for it waits for a new one.
        path.unlink(missing_ok=True)


async def _serve(listener, path: Path, daemon_uid: int, handle_signals: bool) -> None:
    async with listener, anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, lambda stream: _connection(stream, daemon_uid))
        if not handle_signals:
            return
        # Stopped by its service manager: end the servers it started rather than
        # leave them running — each is in its own session, out of the spawner's
        # process group, which is all launchd ends.
        with anyio.open_signal_receiver(signal.SIGTERM, signal.SIGINT) as signals:
            async for sig in signals:
                logger.info("Spawner stopping (signal %d)", sig)
                # Its name first: no one new reaches it, and what waits for
                # the spawner waits from now, not once the servers are ended.
                path.unlink(missing_ok=True)
                tg.cancel_scope.cancel()
                break


async def _connection(stream: UNIXSocketStream, daemon_uid: int) -> None:
    # One server's connection failing must not end the spawner's other servers.
    try:
        await _serve_one(stream, daemon_uid)
    except Exception:
        logger.exception("A spawner connection failed")


async def _serve_one(stream: UNIXSocketStream, daemon_uid: int) -> None:
    async with stream:
        peer = _peer_uid(stream.extra(SocketAttribute.raw_socket))
        if peer != daemon_uid:
            logger.warning("Refused a connection from uid %d", peer)
            return
        try:
            with anyio.fail_after(REQUEST_TIMEOUT):
                request = StartRequest.model_validate_json(await _read_line(stream))
            process, daemon_end = await _start(request, daemon_uid)
        except (anyio.EndOfStream, anyio.BrokenResourceError):
            return       # the daemon hung up before asking
        except (TimeoutError, ValueError, AccountEnvError, OSError) as e:
            logger.warning("Refused to start a server: %s", e)
            await _answer(stream, {"ok": False, "error": str(e) or type(e).__name__})
            return
        try:
            with daemon_end:
                await _answer(stream, {"ok": True, "pid": process.pid}, daemon_end.fileno())
            # Open for as long as the daemon wants the server.
            while await stream.receive():
                pass
        except (anyio.EndOfStream, anyio.BrokenResourceError, OSError):
            pass
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(_stop, process)


async def _start(request: StartRequest, daemon_uid: int):
    owner = check_owner(request.owner, daemon_uid)
    command = request.command
    env = {**await account_env(owner), **request.env}
    daemon_end, server_end = socket.socketpair()
    with server_end:
        try:
            process = subprocess.Popen(
                [shutil.which(command[0], path=env.get("PATH")) or command[0], *command[1:]],
                stdin=server_end, stdout=server_end, env=env,
                # Into the spawner's log, not the file or journal it inherits.
                stderr=subprocess.PIPE,
                # Its own process group, so ending it reaches what it started.
                start_new_session=True,
                **(run_as(owner) if owner.pw_uid != os.geteuid() else {}),
            )
        except BaseException:
            daemon_end.close()
            raise
    logger.info("Started %s as %s (pid %d)", command[0], owner.pw_name, process.pid)
    threading.Thread(target=_log_stderr, args=(process,), daemon=True).start()
    return process, daemon_end


_STDERR_LINE = 64 * 1024


def _log_stderr(process: subprocess.Popen) -> None:
    """A server's stderr, a line at a time, until it exits. A line is cut at
    _STDERR_LINE: output without newlines must not fill the spawner's memory."""
    name = os.path.basename(process.args[0])
    with process.stderr:
        for line in iter(lambda: process.stderr.readline(_STDERR_LINE), b""):
            logger.info("[%s %d] %s", name, process.pid,
                        line.decode(errors="replace").rstrip())


def _stop(process: subprocess.Popen) -> None:
    """MCP's stdio shutdown, the input already closed: wait, then end the
    group. A server that exits by itself cleans up after itself."""
    try:
        process.wait(STOP_GRACE)
        return
    except subprocess.TimeoutExpired:
        pass
    # The group, not the process: an `npx` server is node under npm.
    _signal_group(process.pid, signal.SIGTERM)
    try:
        process.wait(STOP_GRACE)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(process.pid, signal.SIGKILL)     # whatever ignored the first
    process.wait()


def _signal_group(group: int, sig: int) -> None:
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        pass


# ── the daemon's side ───────────────────────────────────────────────

@asynccontextmanager
async def launch(socket_path: str, owner_uid: int, command: List[str], env: Dict[str, str]):
    """Have the spawner start a server as `owner_uid`; yields the daemon's end of
    the server's stdin and stdout. Leaving it lets the spawner stop the server."""
    try:
        control = await anyio.connect_unix(socket_path)
    except OSError as e:
        raise SpawnerError(f"The spawner is not answering at {socket_path}: {e}") from None
    async with control:
        raw, fds = b"", []
        try:
            await control.send(_line({"owner": owner_uid, "command": command, "env": env}))
            while not raw.endswith(b"\n"):
                data, received = await control.receive_fds(_LINE_LIMIT, 1)
                if not data:
                    break
                raw += data
                fds += received
        except (anyio.BrokenResourceError, anyio.EndOfStream):
            raw = b""      # it closed on us: refused the connection
        answer = json.loads(raw or b'{"ok": false, "error": "The spawner hung up."}')
        if not answer.get("ok") or not fds:
            for fd in fds:
                os.close(fd)
            raise SpawnerError(answer.get("error") or "The spawner sent no socket.")
        server = await UNIXSocketStream.from_socket(socket.socket(fileno=fds[0]))
        yield server


async def _read_line(stream: UNIXSocketStream) -> bytes:
    raw = b""
    while not raw.endswith(b"\n"):
        raw += await stream.receive()
        if len(raw) > _LINE_LIMIT:
            raise ValueError("The request is too long.")
    return raw


async def _answer(stream: UNIXSocketStream, answer: Dict[str, Any], fd: int = None) -> None:
    if fd is None:
        await stream.send(_line(answer))
    else:
        await stream.send_fds(_line(answer), [fd])


def _line(message: Dict[str, Any]) -> bytes:
    return (json.dumps(message) + "\n").encode()
