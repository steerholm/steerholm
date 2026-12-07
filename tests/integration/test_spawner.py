"""The spawner and the socket transport, run as this account.

Starting a server as another account needs root: tests/root covers that. Here
the spawner starts servers as the account running the tests, which exercises
everything else — the request, the socket handed back, MCP over it, stopping.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import anyio
import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the Unix spawner")

if os.name != "nt":
    import pwd

    from anyio.abc import UNIXSocketStream
    from mcp import ClientSession

    from steerholm import spawner
    from steerholm.models import Owner, Server
    from steerholm.process_manager import ServerProcess
    from steerholm.sockettransport import socket_transport

DOWNSTREAM = Path(__file__).resolve().parents[1] / "smoke" / "downstream_server.py"


def _gone(pid: int, within: float = 10.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")           # a zombie is as good as gone
        if stat.exists() and stat.read_text().split()[2] == "Z":
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def spawner_socket(monkeypatch):
    """A spawner serving this account, which may start servers as itself."""
    me = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(spawner, "check_owner", lambda uid, daemon_uid: me)
    monkeypatch.setattr(spawner, "run_as", lambda account: {})
    return _short_socket_path()


def _short_socket_path() -> str:
    import tempfile
    # A Unix socket path is limited to ~104 bytes on macOS.
    return os.path.join(tempfile.mkdtemp(prefix="sp", dir="/tmp"), "s")


async def _serving(path: str, daemon_uid: int, tg) -> None:
    tg.start_soon(spawner.run_spawner, path, daemon_uid)
    for _ in range(100):
        if os.path.exists(path):
            return
        await anyio.sleep(0.02)


def _server(command: str, **env) -> "Server":
    return Server(name="s", command=command, env=env,
                  owner=Owner(id=f"uid:{os.getuid()}", name="me"))


def _python(*args) -> str:
    return " ".join([sys.executable, *args])


@pytest.mark.asyncio
async def test_a_server_started_by_the_spawner_answers_and_stops(spawner_socket):
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid(), tg)
        proc = ServerProcess(_server(_python(str(DOWNSTREAM)), STEERVAL="x"), spawner=spawner_socket)
        await proc.start()
        result = await proc.call_tool("add", {"a": 2, "b": 3})
        assert "5" in result.content[0].text
        await proc.stop()
        assert proc.session is None
        tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_a_server_that_does_not_exit_is_ended_with_what_it_started(spawner_socket, tmp_path):
    # Its input closed, a server has STOP_GRACE to exit; this one stays up, and
    # it and its child — which ignores SIGTERM — are ended.
    pid_file = tmp_path / "child.pid"
    script = ("import os, runpy, subprocess, sys, time; "
              "c = subprocess.Popen([sys.executable, '-c', "
              "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)']); "
              "open(os.environ['CHILD_PID_FILE'], 'w').write(str(c.pid)); "
              f"runpy.run_path({str(DOWNSTREAM)!r}, run_name='__main__'); time.sleep(60)")
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid(), tg)
        proc = ServerProcess(_server(_python("-c", repr(script)), CHILD_PID_FILE=str(pid_file)),
                             spawner=spawner_socket)
        await proc.start()
        child = int(pid_file.read_text())
        await proc.stop()
        # Off the event loop: the spawner stops the server on it.
        assert await anyio.to_thread.run_sync(_gone, child), "the server's child is still running"
        tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_a_spawner_stopped_by_its_service_manager_ends_its_servers(tmp_path):
    # Its own process here, to be sent SIGTERM as systemd or launchd would.
    path = _short_socket_path()
    script = ("import os, pwd, anyio; from steerholm import spawner; "
              "me = pwd.getpwuid(os.getuid()); "
              "spawner.check_owner = lambda uid, daemon_uid: me; spawner.run_as = lambda a: {}; "
              f"anyio.run(spawner.run_spawner, {path!r}, os.getuid())")
    process = subprocess.Popen([sys.executable, "-c", script])
    try:
        for _ in range(250):
            if os.path.exists(path):
                break
            await anyio.sleep(0.02)
        pid_file = tmp_path / "server.pid"
        server = ["sh", "-c", f'echo $$ > {pid_file}; exec sleep 60']
        async with spawner.launch(path, os.getuid(), server, {}):
            for _ in range(100):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                await anyio.sleep(0.05)
            pid = int(pid_file.read_text())
            process.send_signal(signal.SIGTERM)
            assert await anyio.to_thread.run_sync(process.wait, 15) == 0
            assert await anyio.to_thread.run_sync(_gone, pid), "the server outlived the spawner"
    finally:
        process.kill()


@pytest.mark.asyncio
async def test_the_spawners_refusal_reaches_the_daemon(monkeypatch):
    path = _short_socket_path()
    async with anyio.create_task_group() as tg:
        await _serving(path, os.getuid(), tg)
        # Its own limits, not this test's stand-in: root is refused.
        with pytest.raises(spawner.SpawnerError, match="never starts a server as root"):
            async with spawner.launch(path, 0, ["true"], {}):
                pass
        tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_only_the_daemons_account_is_served(spawner_socket, monkeypatch):
    monkeypatch.setattr(spawner.os, "chown", lambda *a: None)   # root's to do
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid() + 1, tg)
        with pytest.raises(spawner.SpawnerError, match="hung up"):
            async with spawner.launch(spawner_socket, os.getuid(), ["true"], {}):
                pass
        tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_a_spawner_that_is_not_running_is_reported():
    with pytest.raises(spawner.SpawnerError, match="not answering"):
        async with spawner.launch(_short_socket_path(), os.getuid(), ["true"], {}):
            pass


@pytest.mark.parametrize("request_line,problem", [
    (b"not json", "Invalid JSON"),
    (b'{"command": ["x"]}', "owner"),
    (b'{"owner": true, "command": ["x"]}', "owner"),
    (b'{"owner": "1000", "command": ["x"]}', "owner"),
    (b'{"owner": 99999999999, "command": ["x"]}', "owner"),
    (b'{"owner": 1000, "command": []}', "command"),
    (b'{"owner": 1000, "command": "x"}', "command"),
    (b'{"owner": 1000, "command": [1]}', "command"),
    (b'{"owner": 1000, "command": ["x"], "env": []}', "env"),
    (b'{"owner": 1000, "command": ["x"], "env": {"A": 1}}', "env"),
])
@pytest.mark.asyncio
async def test_a_malformed_request_is_answered_with_what_is_wrong(request_line, problem):
    path = _short_socket_path()
    async with anyio.create_task_group() as tg:
        await _serving(path, os.getuid(), tg)
        control = await anyio.connect_unix(path)
        async with control:
            await control.send(request_line + b"\n")
            answer = json.loads(await control.receive())
        assert answer["ok"] is False and problem in answer["error"]
        # And it keeps serving.
        with pytest.raises(spawner.SpawnerError, match="root"):
            async with spawner.launch(path, 0, ["true"], {}):
                pass
        tg.cancel_scope.cancel()


def test_the_spawners_limits():
    me = os.getuid()
    with pytest.raises(ValueError, match="root"):
        spawner.check_owner(0, me)
    with pytest.raises(ValueError, match="daemon's own account"):
        spawner.check_owner(me + 5, me + 5)
    with pytest.raises(ValueError, match="system account"):
        spawner.check_owner(1, me)
    with pytest.raises(ValueError, match="no account"):
        spawner.check_owner(3_999_999, me)


def test_a_server_without_an_owner_is_not_started():
    proc = ServerProcess(Server(name="s", command="x"), spawner="/nowhere")
    with pytest.raises(ValueError, match="no owner"):
        proc._owner_uid()


@pytest.mark.asyncio
async def test_the_socket_transport_carries_mcp_to_a_real_server():
    ours, theirs = socket.socketpair()
    server = subprocess.Popen([sys.executable, str(DOWNSTREAM)], stdin=theirs, stdout=theirs,
                              stderr=subprocess.DEVNULL)
    theirs.close()
    async with socket_transport(await UNIXSocketStream.from_socket(ours)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            assert "5" in (await session.call_tool("add", {"a": 2, "b": 3})).content[0].text
    # Closing it is MCP's way of asking a stdio server to exit.
    assert server.wait(timeout=10) == 0
