"""The Windows spawner and its pipes, run as this account.

Starting a server as another account needs SYSTEM: tests/root covers that, run
as SYSTEM by CI. Here the spawner starts servers as the account running the
tests, which exercises everything else — the request, the server's own pipe,
MCP over it, the job object, stopping.
"""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import anyio
import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the Windows spawner")

if os.name == "nt":
    import win32api
    import win32con
    import win32file
    import win32profile
    import win32security

    from steerholm import spawner_win
    from steerholm.accountenv import account_env
    from steerholm.admin import own_identity
    from steerholm.models import Owner, Server
    from steerholm.process_manager import ServerProcess
    from steerholm.spawner import SpawnerError

DOWNSTREAM = Path(__file__).resolve().parents[1] / "smoke" / "downstream_server.py"
# Forward slashes: ServerProcess splits a command the POSIX way, where a
# backslash inside quotes can be an escape. Windows takes either.
PYTHON = Path(sys.executable).as_posix()


class _OwnLogon:
    """Stands in for an S4U logon, which needs SYSTEM: this account's own token,
    as a restricted copy, which starting a process with needs no privilege."""

    def __init__(self, name, domain):
        own = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.MAXIMUM_ALLOWED)
        self.token = win32security.CreateRestrictedToken(own, 0, None, None, None)
        own.Close()
        self.home = win32profile.GetUserProfileDirectory(self.token)
        self.env = anyio.run(account_env)

    def close(self):
        self.token.Close()


@pytest.fixture
def spawner(monkeypatch):
    me = own_identity()
    monkeypatch.setattr(spawner_win, "check_owner", lambda sid, daemon_sid: ("me", "here"))
    monkeypatch.setattr(spawner_win, "Logon", _OwnLogon)
    pipe = rf"\\.\pipe\steerholm-spawner-test-{uuid.uuid4().hex}"
    running = spawner_win.WindowsSpawner(me, pipe).start()
    yield pipe
    running.close()


def _server(command: str, **env) -> "Server":
    return Server(name="s", command=command, env=env, owner=Owner(id=own_identity(), name="me"))


def _alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                         capture_output=True, text=True).stdout
    return f'"{pid}"' in out


def _gone(pid: int, within: float = 15.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.2)
    return False


@pytest.mark.asyncio
async def test_a_server_started_by_the_spawner_answers_and_stops(spawner):
    proc = ServerProcess(_server(f'"{PYTHON}" "{DOWNSTREAM.as_posix()}"'), spawner=spawner)
    await proc.start()
    result = await proc.call_tool("add", {"a": 2, "b": 3})
    assert "5" in result.content[0].text
    await proc.stop()
    assert proc.session is None


@pytest.mark.asyncio
async def test_a_server_that_does_not_exit_is_ended_with_what_it_started(spawner, tmp_path):
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "stubborn.py"
    script.write_text(
        "import os, runpy, subprocess, sys, time\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "open(os.environ['CHILD_PID_FILE'], 'w').write(str(c.pid))\n"
        f"runpy.run_path({str(DOWNSTREAM)!r}, run_name='__main__')\n"
        "time.sleep(60)\n")
    proc = ServerProcess(_server(f'"{PYTHON}" "{script.as_posix()}"', CHILD_PID_FILE=str(pid_file)),
                         spawner=spawner)
    await proc.start()
    child = int(pid_file.read_text())
    assert _alive(child)
    await proc.stop()
    # Its job ends it and its child after STOP_GRACE.
    assert await anyio.to_thread.run_sync(_gone, child), "the server's child is still running"


_SPAWNER_PROCESS = """
import sys, threading
import win32api, win32con, win32profile, win32security, anyio
from steerholm import spawner_win
from steerholm.accountenv import account_env
from steerholm.admin import own_identity

class OwnLogon:
    def __init__(self, name, domain):
        own = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.MAXIMUM_ALLOWED)
        self.token = win32security.CreateRestrictedToken(own, 0, None, None, None)
        self.home = win32profile.GetUserProfileDirectory(self.token)
        self.env = anyio.run(account_env)
    def close(self):
        self.token.Close()

spawner_win.check_owner = lambda sid, daemon_sid: ("me", "here")
spawner_win.Logon = OwnLogon
spawner_win.WindowsSpawner(own_identity(), sys.argv[1]).start()
threading.Event().wait()
"""


@pytest.mark.asyncio
async def test_a_spawner_that_ends_takes_its_servers_with_it(tmp_path):
    # Its jobs close with its process — however it ends — and every server goes.
    pipe = rf"\\.\pipe\steerholm-spawner-test-{uuid.uuid4().hex}"
    process = subprocess.Popen([sys.executable, "-c", _SPAWNER_PROCESS, pipe])
    try:
        pid_file = tmp_path / "server.pid"
        script = tmp_path / "server.py"
        script.write_text(f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
                          "time.sleep(60)\n")
        for _ in range(100):
            try:
                async with spawner_win.launch(pipe, own_identity(), [sys.executable, str(script)], {}):
                    for _ in range(100):
                        if pid_file.exists() and pid_file.read_text():
                            break
                        await anyio.sleep(0.05)
                    pid = int(pid_file.read_text())
                    process.kill()               # TerminateProcess: no clean-up of its own
                    assert await anyio.to_thread.run_sync(_gone, pid), "the server outlived the spawner"
                break
            except SpawnerError as e:
                if "not answering" not in str(e):
                    raise
                await anyio.sleep(0.1)           # still starting
    finally:
        process.kill()


@pytest.mark.parametrize("request_line,problem", [
    (b"not json", "Invalid JSON"),
    (b'{"command": ["x"]}', "owner"),
    (b'{"owner": 1000, "command": ["x"]}', "owner"),
    (b'{"owner": "nobody", "command": ["x"]}', "owner"),
    (b'{"owner": "S-1-5-21-1-2-3-1001", "command": []}', "command"),
    (b'{"owner": "S-1-5-21-1-2-3-1001", "command": ["x"], "env": []}', "env"),
])
def test_a_malformed_request_is_answered_with_what_is_wrong(request_line, problem):
    pipe = rf"\\.\pipe\steerholm-spawner-test-{uuid.uuid4().hex}"
    running = spawner_win.WindowsSpawner(own_identity(), pipe).start()
    try:
        control = spawner_win._open(pipe)
        try:
            win32file.WriteFile(control, request_line + b"\n")
            answer = json.loads(spawner_win._read_line(control))
        finally:
            control.Close()
        assert answer["ok"] is False and problem in answer["error"]
    finally:
        running.close()


@pytest.mark.asyncio
async def test_the_spawners_refusal_reaches_the_daemon():
    pipe = rf"\\.\pipe\steerholm-spawner-test-{uuid.uuid4().hex}"
    running = spawner_win.WindowsSpawner(own_identity(), pipe).start()
    try:
        with pytest.raises(SpawnerError, match="SYSTEM"):
            async with spawner_win.launch(pipe, "S-1-5-18", ["cmd"], {}):
                pass
    finally:
        running.close()


@pytest.mark.asyncio
async def test_a_spawner_that_is_not_running_is_reported():
    with pytest.raises(SpawnerError, match="not answering"):
        async with spawner_win.launch(rf"\\.\pipe\steerholm-none-{uuid.uuid4().hex}",
                                      own_identity(), ["cmd"], {}):
            pass


def test_the_spawners_limits():
    me = own_identity()
    for sid, message in (("S-1-5-18", "SYSTEM"), ("S-1-5-19", "SYSTEM"), (me, "daemon's own"),
                         ("S-1-12-1-1111-2222-3333-4444", "Entra ID"),
                         ("S-1-5-32-544", "not a person's account"),
                         ("S-1-5-21-1-2-3-99999", "no account")):
        with pytest.raises(ValueError, match=message):
            spawner_win.check_owner(sid, me)


def test_no_pipe_the_spawner_creates_is_inherited_by_a_server():
    # Only the one pipe end made inheritable for a start is handed to its
    # server; anything else would give it other servers' pipes.
    import win32pipe
    pipe = win32pipe.CreateNamedPipe(
        rf"\\.\pipe\steerholm-test-{uuid.uuid4().hex}", win32pipe.PIPE_ACCESS_DUPLEX,
        win32pipe.PIPE_TYPE_BYTE, 1, 512, 512, 0, spawner_win._pipe_security(own_identity()))
    try:
        assert not win32api.GetHandleInformation(pipe) & win32con.HANDLE_FLAG_INHERIT
    finally:
        pipe.Close()
