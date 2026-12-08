"""The Windows spawner starting servers as another account, for real: run as
SYSTEM, with STEERHOLM_TEST_OWNER naming a throwaway local account (the
`spawner-root` CI job creates it and runs these through a SYSTEM scheduled
task)."""
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import anyio
import pytest

OWNER = os.environ.get("STEERHOLM_TEST_OWNER")
# Naming an owner asks for these tests: then not being SYSTEM fails, not skips.
pytestmark = pytest.mark.skipif(os.name != "nt" or not OWNER, reason="needs STEERHOLM_TEST_OWNER")

if os.name == "nt":
    import win32security

    from steerholm import spawner_win
    from steerholm.admin import own_identity
    from steerholm.models import Owner, Server
    from steerholm.process_manager import ServerProcess
    from steerholm.spawner import SpawnerError

WHOAMI = Path(__file__).with_name("whoami_server.py")
SHARED = Path(r"C:\Users\Public\steerholm-test")


@pytest.fixture(autouse=True)
def owner_sid():
    assert own_identity() == "S-1-5-18", "the Windows spawner tests run as SYSTEM"
    sid, _, _ = win32security.LookupAccountName(None, OWNER)
    return win32security.ConvertSidToStringSid(sid)


@pytest.fixture
def spawner():
    # The daemon here is this test, running as SYSTEM.
    pipe = rf"\\.\pipe\steerholm-spawner-test-{uuid.uuid4().hex}"
    running = spawner_win.WindowsSpawner("S-1-5-18", pipe).start()
    yield pipe
    running.close()


@pytest.fixture
def shared_dir():
    """Somewhere the owner can read and write: a new account can't reach the
    checkout or SYSTEM's own temp folder."""
    directory = SHARED / uuid.uuid4().hex
    directory.mkdir(parents=True)
    subprocess.run(["icacls", str(directory), "/grant", "Everyone:(OI)(CI)F"], check=True,
                   capture_output=True)
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.asyncio
async def test_a_server_runs_as_its_owner_with_the_owners_environment(spawner, owner_sid, shared_dir):
    script = shared_dir / "whoami_server.py"
    shutil.copy(WHOAMI, script)
    # Forward slashes: ServerProcess splits a command the POSIX way.
    command = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    server = Server(name="s", command=command, env={"STEERVAL": "own"},
                    owner=Owner(id=owner_sid, name=OWNER))
    proc = ServerProcess(server, spawner=spawner)
    await proc.start()
    facts = json.loads((await proc.call_tool("whoami", {})).content[0].text)
    await proc.stop()

    assert owner_sid in facts["sid"]
    env = {k.upper(): v for k, v in facts["env"].items()}
    profile = env["USERPROFILE"]
    assert Path(profile).name.lower().startswith(OWNER.lower())
    assert os.path.normcase(facts["cwd"]) == os.path.normcase(profile)
    assert env["USERNAME"].lower() == OWNER.lower()
    assert "system32" in env["PATH"].lower()                     # Windows' own, for this logon
    assert env["STEERVAL"] == "own"
    assert "STEERHOLM_TEST_OWNER" not in env                     # nothing of SYSTEM's


@pytest.mark.asyncio
async def test_stopping_ends_the_owners_server_and_what_it_started(spawner, owner_sid, shared_dir):
    pid_file = shared_dir / "child.pid"
    script = shared_dir / "stubborn.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(c.pid))\n"
        "time.sleep(60)\n")
    async with spawner_win.launch(spawner, owner_sid, [sys.executable, str(script)], {}):
        for _ in range(200):
            if pid_file.exists() and pid_file.read_text():
                break
            await anyio.sleep(0.05)
        child = int(pid_file.read_text())
        assert _alive(child)
    # Leaving it is the daemon stopping the server: its job ends it and its child.
    assert await anyio.to_thread.run_sync(_gone, child)


@pytest.mark.asyncio
async def test_the_spawner_refuses_its_limits_as_system(spawner):
    for sid, message in (("S-1-5-18", "SYSTEM"), ("S-1-12-1-1111-2222-3333-4444", "Entra ID"),
                         ("S-1-5-21-1-2-3-99999", "no account")):
        with pytest.raises(SpawnerError, match=message):
            async with spawner_win.launch(spawner, sid, ["cmd"], {}):
                pass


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
