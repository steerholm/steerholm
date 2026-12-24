"""The spawner and the socket transport, run as this account.

Starting a server as another account needs root: tests/root covers that. Here
the spawner runs unprivileged, as the daemon's own does under `holm serve`, and
starts servers as the account running the tests: the request, the socket
handed back, MCP over it, stopping.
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


_made = []


@pytest.fixture(autouse=True)
def _remove_socket_folders():
    yield
    import shutil
    while _made:
        shutil.rmtree(_made.pop(), ignore_errors=True)


@pytest.fixture
def spawner_socket():
    return _short_socket_path()


def _short_socket_path() -> str:
    import tempfile
    # A Unix socket path is limited to ~104 bytes on macOS.
    _made.append(tempfile.mkdtemp(prefix="sp", dir="/tmp"))
    return os.path.join(_made[-1], "s")


async def _serving(path: str, daemon_uid: int, tg) -> None:
    tg.start_soon(lambda: spawner.run_spawner(path, daemon_uid, handle_signals=False))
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
async def test_a_servers_stderr_goes_to_the_spawners_log(spawner_socket, caplog):
    # Not to what the spawner inherited: on macOS a root-owned file none rotates.
    script = ("import runpy, sys; print('stderr from the server', file=sys.stderr, flush=True); "
              f"runpy.run_path({str(DOWNSTREAM)!r}, run_name='__main__')")
    caplog.set_level("INFO", logger="steerholm.spawner")
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid(), tg)
        proc = ServerProcess(_server(_python("-c", repr(script))), spawner=spawner_socket)
        await proc.start()
        await proc.call_tool("add", {"a": 2, "b": 3})
        await proc.stop()
        tg.cancel_scope.cancel()
    # Its own lines: reader threads of earlier tests' servers can still log.
    assert any(r.name == "steerholm.spawner" and "stderr from the server" in r.getMessage()
               for r in caplog.records)


def test_a_servers_stderr_without_newlines_is_logged_in_bounded_pieces(caplog):
    caplog.set_level("INFO", logger="steerholm.spawner")
    process = subprocess.Popen(
        [sys.executable, "-c", f"import sys; sys.stderr.write('x' * {3 * spawner._STDERR_LINE})"],
        stderr=subprocess.PIPE)
    spawner._log_stderr(process)
    process.wait()
    # Its own lines: reader threads of earlier tests' servers can still log.
    mine = f"[{os.path.basename(process.args[0])} {process.pid}] "
    pieces = [r.getMessage() for r in caplog.records
              if r.name == "steerholm.spawner" and r.getMessage().startswith(mine)]
    assert len(pieces) == 3 and all(len(p) < spawner._STDERR_LINE + 50 for p in pieces)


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
    # A grace as long as the test waits for the socket below: the spawner is
    # still ending its server however late the test looks.
    script = ("import os, anyio; from steerholm import spawner; spawner.STOP_GRACE = 5; "
              f"anyio.run(spawner.run_spawner, {path!r}, os.getuid())")
    process = subprocess.Popen([sys.executable, "-c", script])
    try:
        # A new Python importing steerholm: slow on a loaded machine.
        with anyio.move_on_after(30):
            while not os.path.exists(path):
                await anyio.sleep(0.02)
        assert os.path.exists(path), "the spawner did not start"
        pid_file = tmp_path / "server.pid"
        server = ["sh", "-c", f'echo $$ > {pid_file}; exec sleep 60']
        async with spawner.launch(path, os.getuid(), server, {}):
            with anyio.move_on_after(30):
                while not (pid_file.exists() and pid_file.read_text().strip()):
                    await anyio.sleep(0.05)
            pid = int(pid_file.read_text())
            process.send_signal(signal.SIGTERM)
            # Its socket goes first, while the server still has its grace:
            # what waits for a spawner waits from now.
            with anyio.move_on_after(5):                      # within its grace
                while os.path.exists(path):
                    await anyio.sleep(0.01)
            assert not os.path.exists(path) and process.poll() is None
            assert await anyio.to_thread.run_sync(process.wait, 15) == 0
            assert await anyio.to_thread.run_sync(_gone, pid), "the server outlived the spawner"
    finally:
        process.kill()


@pytest.mark.asyncio
async def test_the_spawners_refusal_reaches_the_daemon(monkeypatch):
    path = _short_socket_path()
    async with anyio.create_task_group() as tg:
        await _serving(path, os.getuid(), tg)
        # Unprivileged, it starts servers only as its own account.
        with pytest.raises(spawner.SpawnerError, match="can start servers only as"):
            async with spawner.launch(path, 0, ["true"], {}):
                pass
        tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_only_the_daemons_account_is_served(spawner_socket, monkeypatch):
    monkeypatch.setattr(spawner.os, "chown", lambda *a, **k: None)   # root's to do
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid() + 1, tg)
        with pytest.raises(spawner.SpawnerError, match="hung up"):
            async with spawner.launch(spawner_socket, os.getuid(), ["true"], {}):
                pass
        tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_the_socket_is_the_daemons_alone_and_goes_with_the_spawner(spawner_socket, monkeypatch):
    # 0600 and the daemon's from the moment its name is there, listening: the
    # name is what the daemon waits for. Removed when it stops, so what waits
    # for the spawner waits for the next one.
    given = []
    chown = os.chown
    monkeypatch.setattr(spawner.os, "chown", lambda path, uid, gid: (
        given.append(os.path.exists(spawner_socket)), chown(path, uid, gid)))
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid(), tg)
        assert os.stat(spawner_socket).st_mode & 0o777 == 0o600
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(spawner_socket)                      # listening already
        assert given == [False]                                 # the daemon's before it is there
        tg.cancel_scope.cancel()
    assert not os.path.exists(spawner_socket)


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
        with pytest.raises(spawner.SpawnerError, match="can start servers only as"):
            async with spawner.launch(path, 0, ["true"], {}):
                pass
        tg.cancel_scope.cancel()


def test_unprivileged_it_starts_servers_only_as_its_own_account():
    me = os.getuid()
    assert spawner.check_owner(me, me).pw_uid == me
    with pytest.raises(ValueError, match="can start servers only as"):
        spawner.check_owner(me + 1, me)


def test_the_privileged_spawners_limits(monkeypatch):
    monkeypatch.setattr(spawner.os, "geteuid", lambda: 0)     # as root
    me = os.getuid()
    with pytest.raises(ValueError, match="root"):
        spawner.check_owner(0, me)
    with pytest.raises(ValueError, match="daemon's own account"):
        spawner.check_owner(me + 5, me + 5)
    with pytest.raises(ValueError, match="system account"):
        spawner.check_owner(1, me)
    with pytest.raises(ValueError, match="no account"):
        spawner.check_owner(3_999_999, me)




@pytest.mark.asyncio
async def test_a_server_gets_its_owners_variables_then_its_own(spawner_socket, tmp_path):
    # Read from the account when it starts, then --env, which wins.
    import json
    whoami = Path(__file__).resolve().parents[1] / "root" / "whoami_server.py"
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid(), tg)
        proc = ServerProcess(_server(_python(str(whoami)), STEERVAL="own", HOME="/elsewhere"),
                             spawner=spawner_socket)
        await proc.start()
        env = json.loads((await proc.call_tool("whoami", {})).content[0].text)["env"]
        await proc.stop()
        tg.cancel_scope.cancel()
    assert env["STEERVAL"] == "own" and env["HOME"] == "/elsewhere"
    assert env.get("PATH")
    assert "PYTEST_CURRENT_TEST" not in env          # nothing of the daemon's own


@pytest.mark.asyncio
async def test_an_owner_whose_environment_cannot_be_read_is_refused(spawner_socket, monkeypatch):
    async def broken(account=None):
        raise spawner.AccountEnvError("Your login shell (/bin/x) did not finish")
    monkeypatch.setattr(spawner, "account_env", broken)
    async with anyio.create_task_group() as tg:
        await _serving(spawner_socket, os.getuid(), tg)
        with pytest.raises(spawner.SpawnerError, match="login shell"):
            async with spawner.launch(spawner_socket, os.getuid(), ["true"], {}):
                pass
        tg.cancel_scope.cancel()


def test_a_server_without_an_owner_is_not_started():
    proc = ServerProcess(Server(name="s", command="x"), spawner="/nowhere")
    with pytest.raises(ValueError, match="no owner"):
        proc._owner_id()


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


class TestTheRuntimeFolder:
    """Made by the spawner at every start (macOS empties /var/run at boot):
    root's, with the spawner's socket; the daemon's socket in a subfolder of
    its own; both open to the steerholm group."""

    @pytest.fixture
    def runtime(self, tmp_path, monkeypatch):
        runtime = tmp_path / "run" / "steerholm"
        monkeypatch.setattr(spawner, "system_runtime", lambda: runtime)
        owners = {}
        monkeypatch.setattr(os, "chown", lambda path, uid, gid: owners.__setitem__(Path(path), (uid, gid)))
        return runtime, owners

    def test_the_folder_is_roots_before_anything_in_it_is_looked_at(self, runtime, monkeypatch):
        # Else the daemon's account, whose folder it was, could swap `daemon`
        # between the check and the mkdir.
        import grp
        runtime, _ = runtime
        monkeypatch.setattr(grp, "getgrnam", lambda name: grp.struct_group(("steerholm", "x", 4242, [])))
        steps = []
        monkeypatch.setattr(os, "chown", lambda path, uid, gid: steps.append(("chown", Path(path))))
        monkeypatch.setattr(os, "chmod", lambda path, mode: steps.append(("chmod", Path(path))))
        # Every look at, or change to, a name: however the code is written.
        for name in ("stat", "lstat", "mkdir", "unlink", "rmdir"):
            def recorded(path, *args, _real=getattr(os, name), _name=name, **kwargs):
                if isinstance(path, (str, os.PathLike)):        # not another thread's fd
                    steps.append((_name, Path(path)))
                return _real(path, *args, **kwargs)
            monkeypatch.setattr(os, name, recorded)
        spawner.prepare_runtime(1234)
        monkeypatch.undo()
        inside = [i for i, (_, p) in enumerate(steps) if runtime in p.parents]
        assert inside and ("chown", runtime) in steps[:inside[0]] and ("chmod", runtime) in steps[:inside[0]]

    def test_roots_with_a_folder_for_the_daemon(self, runtime, monkeypatch):
        import grp
        runtime, owners = runtime
        monkeypatch.setattr(grp, "getgrnam", lambda name: grp.struct_group(("steerholm", "x", 4242, [])))
        spawner.prepare_runtime(1234)
        assert owners == {runtime: (0, 4242), runtime / "daemon": (1234, 4242)}
        assert runtime.stat().st_mode & 0o777 == 0o750
        assert (runtime / "daemon").stat().st_mode & 0o777 == 0o750
        (runtime / "daemon").chmod(0o700)
        spawner.prepare_runtime(1234)                        # again: brought back
        assert (runtime / "daemon").stat().st_mode & 0o777 == 0o750

    def test_a_link_in_place_of_the_daemons_folder_is_replaced(self, runtime, monkeypatch, tmp_path):
        import grp
        runtime, owners = runtime
        monkeypatch.setattr(grp, "getgrnam", lambda name: grp.struct_group(("steerholm", "x", 4242, [])))
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        runtime.mkdir(parents=True)
        (runtime / "daemon").symlink_to(elsewhere)           # from a build whose folder was the daemon's
        spawner.prepare_runtime(1234)
        assert not (runtime / "daemon").is_symlink() and (runtime / "daemon").is_dir()
        assert elsewhere not in owners

    def test_the_daemons_socket_is_in_the_folder_made_for_it(self, runtime, monkeypatch):
        import grp
        from steerholm import admin
        runtime, _ = runtime
        monkeypatch.setattr(grp, "getgrnam", lambda name: grp.struct_group(("steerholm", "x", 4242, [])))
        monkeypatch.setattr(admin._config, "system_runtime", lambda: runtime)
        monkeypatch.delenv("STEERHOLM_CONFIG_DIR")
        spawner.prepare_runtime(1234)
        assert admin.daemon_socket().parent == runtime / "daemon"
        assert (runtime / "daemon").is_dir()

    def test_a_config_dir_override_finds_its_own_daemon_beside_it(self, runtime, monkeypatch, tmp_path):
        # A test daemon (`STEERHOLM_CONFIG_DIR=... holm serve`) on a machine
        # with the system install: the CLI given the same folder reaches it.
        from steerholm import admin
        runtime, _ = runtime
        runtime.mkdir(parents=True)
        monkeypatch.setattr(admin._config, "system_runtime", lambda: runtime)
        monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
        assert admin.daemon_socket() == admin.socket_path()
        monkeypatch.delenv("STEERHOLM_CONFIG_DIR")
        assert admin.daemon_socket().parent == runtime / "daemon"

    def test_before_the_group_exists_the_daemons_own(self, runtime, monkeypatch):
        import grp
        runtime, owners = runtime
        monkeypatch.setattr(grp, "getgrnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
        spawner.prepare_runtime(os.getuid())
        assert owners[runtime][1] == pwd.getpwuid(os.getuid()).pw_gid
