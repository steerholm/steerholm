"""The spawner starting servers as another account, for real: run as root, with
STEERHOLM_TEST_OWNER naming a throwaway account whose login shell is bash (the
`spawner-root` CI job creates it)."""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import anyio
import pytest

OWNER = os.environ.get("STEERHOLM_TEST_OWNER")
# Naming an owner asks for these tests: then not being root fails, not skips.
pytestmark = pytest.mark.skipif(os.name == "nt" or not OWNER, reason="needs STEERHOLM_TEST_OWNER")

if os.name != "nt":
    import pwd

    from steerholm import spawner
    from steerholm.models import Owner, Server
    from steerholm.process_manager import ServerProcess

WHOAMI = Path(__file__).with_name("whoami_server.py")


@pytest.fixture(autouse=True)
def owner():
    assert os.geteuid() == 0, "the spawner tests run as root"
    return pwd.getpwnam(OWNER)


@pytest.fixture
def server_script():
    # Somewhere the owner can read: the checkout may be under a home it can't.
    directory = Path(tempfile.mkdtemp(prefix="sp", dir="/tmp"))
    directory.chmod(0o755)
    script = directory / "whoami_server.py"
    shutil.copy(WHOAMI, script)
    script.chmod(0o644)
    return script


@pytest.fixture
def startup_file(owner):
    """The owner's login shell puts ~/tools on PATH, as nvm would."""
    profile = Path(owner.pw_dir) / ".bash_profile"
    profile.write_text('export PATH="$HOME/tools:$PATH"\n'
                       'export STEERVAL_SHELL_ONLY=not-passed\n')
    os.chown(profile, owner.pw_uid, owner.pw_gid)
    yield
    profile.unlink()


async def _spawner(tg) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="sp", dir="/tmp"), "s")
    # The daemon here is this test, running as root.
    tg.start_soon(spawner.run_spawner, path, 0)
    for _ in range(100):
        if os.path.exists(path):
            break
        await anyio.sleep(0.02)
    return path


def _server(owner, command: str, **env) -> "Server":
    return Server(name="s", command=command, env=env,
                  owner=Owner(id=f"uid:{owner.pw_uid}", name=owner.pw_name))


@pytest.mark.asyncio
async def test_a_server_runs_as_its_owner_with_the_owners_environment(owner, server_script, startup_file):
    async with anyio.create_task_group() as tg:
        path = await _spawner(tg)
        proc = ServerProcess(_server(owner, f"/usr/bin/python3 {server_script}", STEERVAL="own"),
                             spawner=path)
        await proc.start()
        facts = json.loads((await proc.call_tool("whoami", {})).content[0].text)
        await proc.stop()
        tg.cancel_scope.cancel()

    assert facts["uid"] == owner.pw_uid and facts["gid"] == owner.pw_gid
    assert set(os.getgrouplist(owner.pw_name, owner.pw_gid)) <= set(facts["groups"]) | {facts["gid"]}
    assert os.path.realpath(facts["cwd"]) == os.path.realpath(owner.pw_dir)
    env = facts["env"]
    assert env["HOME"] == owner.pw_dir and env["USER"] == owner.pw_name
    assert env["PATH"].startswith(f"{owner.pw_dir}/tools:")      # from its login shell
    assert env["STEERVAL"] == "own"
    assert "STEERVAL_SHELL_ONLY" not in env                      # only the SDK's names
    assert "SUDO_USER" not in env                                # nothing of root's


@pytest.mark.asyncio
async def test_stopping_ends_the_owners_server_and_what_it_started(owner, tmp_path):
    directory = Path(tempfile.mkdtemp(prefix="sp", dir="/tmp"))
    directory.chmod(0o777)
    pid_file = directory / "child.pid"
    script = directory / "stubborn.py"
    script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "c = subprocess.Popen(['/usr/bin/python3', '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(c.pid))\n"
        "time.sleep(60)\n")
    script.chmod(0o644)
    async with anyio.create_task_group() as tg:
        path = await _spawner(tg)
        async with spawner.launch(path, owner.pw_uid, ["/usr/bin/python3", str(script)], {}):
            for _ in range(100):
                if pid_file.exists() and pid_file.read_text():
                    break
                await anyio.sleep(0.05)
            child = int(pid_file.read_text())
            assert _owner_of(child) == owner.pw_uid
        # Leaving it is the daemon stopping the server: the spawner ends the group.
        assert await anyio.to_thread.run_sync(_gone, child)
        tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_the_spawner_refuses_its_limits_as_root(owner):
    async with anyio.create_task_group() as tg:
        path = await _spawner(tg)
        for uid, message in ((0, "root"), (1, "system account")):
            with pytest.raises(spawner.SpawnerError, match=message):
                async with spawner.launch(path, uid, ["/usr/bin/true"], {}):
                    pass
        tg.cancel_scope.cancel()


def _owner_of(pid: int) -> int:
    out = subprocess.run(["ps", "-o", "uid=", "-p", str(pid)], capture_output=True, text=True)
    return int(out.stdout.strip())


def _gone(pid: int, within: float = 15.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        if not out.stdout.strip() or out.stdout.strip().startswith("Z"):
            return True
        time.sleep(0.1)
    return False
