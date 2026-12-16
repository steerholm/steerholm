"""The system install's desired state on macOS, with the system commands
recorded instead of run. The real thing, as root on a real Mac, is the
e2e-installed job's (tests/ci/e2e_system.sh)."""
import os
import plistlib
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from steerholm import machine, machine_macos
from steerholm.migrations import per_user_install

pytestmark = pytest.mark.skipif(os.name == "nt", reason="macOS's system install")


@pytest.fixture
def system(tmp_path, monkeypatch):
    """The machine's folders under tmp_path, and every command recorded; the
    directory records exist once made."""
    monkeypatch.setattr(machine_macos, "PLIST_DIR", tmp_path / "LaunchDaemons")
    monkeypatch.setattr(machine_macos, "ENVIRONMENT", tmp_path / "etc" / "environment")
    monkeypatch.setattr(machine_macos, "system_store", lambda: tmp_path / "store")
    monkeypatch.setattr(machine_macos, "system_logs", lambda: tmp_path / "logs")
    monkeypatch.setattr(machine_macos, "binary", lambda: "/usr/local/steerholm/holm")
    monkeypatch.setattr(machine_macos.shutil, "chown", MagicMock())
    import pwd
    real_getpwnam = pwd.getpwnam
    monkeypatch.setattr(pwd, "getpwnam", lambda name: MagicMock(pw_uid=498) if name == "_steerholm"
                        else real_getpwnam(name))
    monkeypatch.setattr(os, "fchown", MagicMock())
    import grp
    monkeypatch.setattr(grp, "getgrnam", lambda name: MagicMock(gr_gid=499))
    commands, records = [], {"Groups": {"staff": 20, "other": 499}, "Users": {"root": 0, "x": 499}}
    members = set()

    def run(command):
        commands.append(command)
        if command[:4] == ["dseditgroup", "-o", "create", "-r"]:
            records["Groups"][command[-1]] = int(command[-2])
        if command[:3] == ["dscl", ".", "-create"] and command[4] == "UniqueID":
            records["Users"][command[3].split("/")[-1]] = int(command[5])
        if command[:4] == ["dseditgroup", "-o", "edit", "-a"]:
            members.add(command[4])

    def absent(command):
        if command[:3] == ["dscl", ".", "-read"]:
            kind, name = command[3].strip("/").split("/")
            return name not in records[kind]
        if command[:4] == ["dseditgroup", "-o", "checkmember", "-m"]:
            return command[4] not in members
        raise AssertionError(command)

    def listing(command, **kwargs):
        kind = command[3].strip("/")
        return MagicMock(stdout="".join(f"{n} {i}\n" for n, i in records[kind].items()))

    monkeypatch.setattr(machine_macos, "_run", run)
    monkeypatch.setattr(machine_macos, "_absent", absent)
    monkeypatch.setattr(machine_macos.subprocess, "run", listing)
    return tmp_path, commands


def test_the_desired_state(system):
    root, commands = system
    assert machine_macos.apply("ana") is False                      # no new sign-in on macOS
    assert ["dseditgroup", "-o", "create", "-r", "Steerholm", "-i", "498", "steerholm"] in commands
    account = {c[4]: c[5] for c in commands if c[:4] == ["dscl", ".", "-create", "/Users/_steerholm"]}
    assert account["UniqueID"] == "498"                             # free, below 500
    assert account["PrimaryGroupID"] == "499" and account["IsHidden"] == "1"
    assert [c for c in commands if c[:3] == ["dscl", ".", "-create"]][-1][4] == "UniqueID"   # last
    assert ["dseditgroup", "-o", "edit", "-a", "ana", "-t", "user", "steerholm"] in commands
    assert stat.S_IMODE((root / "store").stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "logs").stat().st_mode) == 0o750
    machine_macos.shutil.chown.assert_any_call(root / "store", "_steerholm", "steerholm")
    # The root spawner's log is in a folder only root writes; the daemon's apart.
    machine_macos.shutil.chown.assert_any_call(root / "logs", "root", "steerholm")
    machine_macos.shutil.chown.assert_any_call(root / "logs" / "daemon", "_steerholm", "steerholm")
    assert ["dscacheutil", "-flushcache"] in commands               # found by name at once
    # The environment file is the account's before it appears under its name:
    # given as it is written, not changed after.
    assert [c.args[1:] for c in os.fchown.call_args_list] == [(498, -1)]
    assert not any(c.args[0] == root / "etc" / "environment"
                   for c in machine_macos.shutil.chown.call_args_list)
    spawner = plistlib.loads((root / "LaunchDaemons" / "dev.steerholm.spawner.plist").read_bytes())
    assert spawner["ProgramArguments"] == [
        "/usr/local/steerholm/holm", "spawner", "--daemon-account", "_steerholm"]
    assert "UserName" not in spawner                                # root
    daemon = plistlib.loads((root / "LaunchDaemons" / "dev.steerholm.daemon.plist").read_bytes())
    assert (daemon["UserName"], daemon["GroupName"]) == ("_steerholm", "steerholm")
    shell, _, script, holm = daemon["ProgramArguments"]
    assert (shell, holm) == ("/bin/sh", "/usr/local/steerholm/holm")
    assert "spawner.sock" in script and str(root / "etc" / "environment") in script
    assert script.endswith('exec "$0" serve')
    # The spawner's log is root's alone: the servers' stderr is in it.
    machine_macos.shutil.chown.assert_any_call(root / "logs" / "spawner", "root", "steerholm")
    assert stat.S_IMODE((root / "logs" / "spawner").stat().st_mode) == 0o700
    # Errors before a service's own log, in folders root's; each made for it.
    assert spawner["StandardErrorPath"] == str(root / "logs" / "spawner" / "spawner.err")
    assert daemon["StandardErrorPath"] == str(root / "logs" / "daemon.err")
    machine_macos.shutil.chown.assert_any_call(root / "logs" / "spawner" / "spawner.err", "root", "steerholm")
    machine_macos.shutil.chown.assert_any_call(root / "logs" / "daemon.err", "_steerholm", "steerholm")


def test_applying_it_again_changes_nothing(system):
    root, commands = system
    machine_macos.apply("ana")
    (root / "etc" / "environment").write_text("HTTPS_PROXY=http://proxy:3128\n")   # the admin's
    files = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    commands.clear()
    machine_macos.apply("ana")
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == files
    assert commands == []


def _start_daemon(tmp_path, env_text):
    """The wrapper, run with an environment file: (what `holm serve` got, what
    it said on stderr)."""
    import socket
    import subprocess
    import tempfile
    runtime = Path(tempfile.mkdtemp(dir="/tmp"))          # macOS caps a socket path at 104
    env = tmp_path / "environment"
    env.write_text(env_text)
    holm = tmp_path / "holm"
    holm.write_text('#!/bin/sh\necho "$1 $HTTPS_PROXY"\n')
    holm.chmod(0o755)
    from unittest.mock import patch
    with patch.object(machine_macos, "system_runtime", lambda: runtime), \
            patch.object(machine_macos, "ENVIRONMENT", env):
        args = machine_macos._plists(str(holm))[machine_macos.DAEMON]["ProgramArguments"]
    waiting = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    with pytest.raises(subprocess.TimeoutExpired):
        waiting.wait(0.5)                                           # no socket yet
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(runtime / "spawner.sock"))
    try:
        return waiting.communicate(timeout=5)
    finally:
        sock.close()
        import shutil
        shutil.rmtree(runtime, ignore_errors=True)


def test_the_daemon_starts_its_command_from_the_shell(tmp_path):
    """It waits for the spawner's socket, takes the environment file, and runs
    `holm serve`."""
    out, _ = _start_daemon(tmp_path, "# a comment\nHTTPS_PROXY=http://proxy:3128\n")
    assert out == "serve http://proxy:3128\n"


def test_an_environment_file_the_shell_cannot_read_is_said_and_skipped(tmp_path):
    # Else the daemon would end at every start, and launchd start it again.
    out, err = _start_daemon(tmp_path, "HTTPS_PROXY=http://proxy:3128\nif then\n")
    assert out == "serve \n"
    assert "Not read:" in err


class TestThePerUserDaemonRetires:
    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setattr(per_user_install.sys, "platform", "darwin")
        agent = tmp_path / "Library" / "LaunchAgents" / "dev.steerholm.daemon.plist"
        agent.parent.mkdir(parents=True)
        agent.write_text("<plist/>")
        old = tmp_path / ".local" / "bin" / "holm"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"\xcf\xfa\xed\xfe the per-user binary")
        run = MagicMock(return_value=MagicMock(returncode=0))
        monkeypatch.setattr(per_user_install.subprocess, "run", run)
        monkeypatch.setattr(machine, "runs", lambda uid, binary, command: False)
        return tmp_path, agent, old, run

    def test_its_agent_and_binary_go(self, home):
        root, agent, old, run = home
        per_user_install._retire_per_user_daemon("uid:501", root)
        assert not agent.exists() and not old.exists()
        assert [c.args[0] for c in run.call_args_list] == [
            ["launchctl", "bootout", "gui/501/dev.steerholm.daemon"],
            ["launchctl", "bootout", "user/501/dev.steerholm.daemon"]]

    def test_its_daemon_is_gone_before_the_move(self, home, monkeypatch):
        # launchd drops the job before its processes end.
        root, agent, old, _ = home
        asked = []
        alive = [True] * 3                                          # ending, for a while
        monkeypatch.setattr(machine, "runs", lambda *asking: (
            asked.append(asking) or (bool(alive) and alive.pop())))
        monkeypatch.setattr(machine.time, "sleep", lambda _: None)
        per_user_install._retire_per_user_daemon("uid:501", root)
        assert not alive and not old.exists()
        assert asked[0] == (501, str(old), "serve")

    def test_a_daemon_that_does_not_end_fails_setup(self, home, monkeypatch):
        root, agent, old, _ = home
        monkeypatch.setattr(machine, "runs", lambda uid, binary, command: True)
        monkeypatch.setattr(machine.time, "sleep", lambda _: None)
        with pytest.raises(RuntimeError, match="did not stop"):
            per_user_install._retire_per_user_daemon("uid:501", root)
        assert old.exists()                                         # nothing moved; rerun

    def test_a_holm_pip_installed_there_is_kept(self, home):
        root, agent, old, _ = home
        old.write_text("#!/usr/bin/python3\nfrom steerholm.main import app\n")
        per_user_install._retire_per_user_daemon("uid:501", root)
        assert old.exists() and not agent.exists()


@pytest.fixture
def services(monkeypatch):
    """Both loaded; bootout drops a job at once, its processes end later."""
    loaded = {machine_macos.DAEMON, machine_macos.SPAWNER}
    events = []
    monkeypatch.setattr(machine_macos, "_loaded", lambda label: label in loaded)
    monkeypatch.setattr(machine_macos, "_uid", lambda account: 299)
    monkeypatch.setattr(machine_macos, "binary", lambda: "/usr/local/steerholm/holm")

    def run(command, **kwargs):
        label = command[-1].split("/")[-1]
        events.append(("bootout", label))
        loaded.discard(label)
        return MagicMock(stdout="", stderr="")
    monkeypatch.setattr(machine_macos.subprocess, "run", run)
    monkeypatch.setattr(machine_macos, "wait_until_ended",
                        lambda *waited: events.append(("ended",) + waited[:3]))
    return events


def test_stop_ends_the_daemon_before_the_spawner(services):
    # As systemd orders them: the daemon is gone before its servers are ended.
    machine_macos.stop()
    holm = "/usr/local/steerholm/holm"
    assert services == [("bootout", machine_macos.DAEMON), ("ended", 299, holm, "serve"),
                        ("bootout", machine_macos.SPAWNER), ("ended", 0, holm, "spawner")]


def test_stop_says_a_service_that_does_not_end(services, monkeypatch):
    monkeypatch.setattr(machine, "runs", lambda uid, binary, command: True)
    monkeypatch.setattr(machine.time, "sleep", lambda _: None)
    monkeypatch.setattr(machine_macos, "wait_until_ended", machine.wait_until_ended)
    with pytest.raises(RuntimeError, match="services did not stop"):
        machine_macos.stop()


@pytest.mark.parametrize("code, shown, state", [
    (0, "system/dev.steerholm.daemon = {\n\tstate = running\n", "running"),
    (0, "system/dev.steerholm.daemon = {\n\tstate = spawn scheduled\n"
        "\tlast exit code = 1\n", "restarting"),
    # Its first start, not yet made: not a failure.
    (0, "system/dev.steerholm.daemon = {\n\tstate = spawn scheduled\n"
        "\tlast exit code = (never exited)\n", "running"),
    (0, "system/dev.steerholm.daemon = {\n\tstate = not running\n", "stopped"),
    (113, "", "stopped"),                                            # not loaded
])
def test_the_daemons_state(monkeypatch, code, shown, state):
    monkeypatch.setattr(machine_macos.subprocess, "run",
                        MagicMock(return_value=MagicMock(returncode=code, stdout=shown)))
    assert machine_macos.state() == state
