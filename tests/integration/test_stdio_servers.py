"""Real stdio servers, started and stopped by ServerProcess."""
import subprocess
import sys
import time
from pathlib import Path

import pytest

from steerholm.models import Server
from steerholm.process_manager import ServerProcess

DOWNSTREAM = Path(__file__).resolve().parents[1] / "smoke" / "downstream_server.py"


def _command(*args) -> str:
    # Forward slashes survive the posix shlex.split ServerProcess uses, on every OS.
    return " ".join([Path(sys.executable).as_posix(), *args])


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True).stdout
        return str(pid) in out
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child of init can linger as a zombie for a moment.
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().split()[2] == "Z")


def _gone(pid: int, within: float = 10.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


@pytest.mark.asyncio
async def test_a_real_stdio_server_answers():
    proc = ServerProcess(Server(name="downstream", command=_command(DOWNSTREAM.as_posix())))
    await proc.start()
    try:
        assert {t.name for t in proc.tools} >= {"echo", "add"}
        result = await proc.call_tool("add", {"a": 2, "b": 3})
        assert "5" in result.content[0].text
    finally:
        await proc.stop()
    assert proc.session is None


@pytest.mark.asyncio
async def test_a_server_that_does_not_exit_when_asked_is_ended_with_what_it_started(tmp_path):
    # MCP stops a stdio server by closing its stdin; one that exits then cleans
    # up after itself. One that keeps running is ended, and with it everything it
    # started (an `npx` server is node under npm). This one starts a child,
    # serves, and stays up after its stdin closes.
    pid_file = tmp_path / "child.pid"
    script = ("import os, runpy, subprocess, sys, time; "
              "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
              "open(os.environ['CHILD_PID_FILE'], 'w').write(str(c.pid)); "
              f"runpy.run_path({DOWNSTREAM.as_posix()!r}, run_name='__main__'); "
              "time.sleep(60)")
    proc = ServerProcess(Server(name="parent", command=_command("-c", repr(script)),
                                env={"CHILD_PID_FILE": str(pid_file)}))
    await proc.start()
    child = int(pid_file.read_text())
    assert _alive(child)

    await proc.stop()

    assert _gone(child), "the server's own child process is still running"
