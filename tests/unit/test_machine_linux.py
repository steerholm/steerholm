"""The system install's desired state on Linux, with the system commands
recorded instead of run. The real thing, as root on a real machine, is the
e2e-installed job's (tests/ci/e2e_system.sh)."""
import os
import stat
import subprocess
from unittest.mock import MagicMock

import pytest

from steerholm import machine, machine_linux
from steerholm.migrations import per_user_install

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux's system install")


@pytest.fixture
def system(tmp_path, monkeypatch):
    """The machine's folders under tmp_path, and every command recorded; the
    account and group exist once their add command has run."""
    monkeypatch.setattr(machine_linux, "UNIT_DIR", tmp_path / "units")
    monkeypatch.setattr(machine_linux, "ENVIRONMENT", tmp_path / "etc" / "environment")
    monkeypatch.setattr(machine_linux, "_OLD_TMPFILES", tmp_path / "tmpfiles.d" / "steerholm.conf")
    monkeypatch.setattr(machine_linux, "system_store", lambda: tmp_path / "store")
    monkeypatch.setattr(machine_linux, "system_runtime", lambda: tmp_path / "run")
    monkeypatch.setattr(machine_linux, "binary", lambda: "/usr/local/bin/holm")
    monkeypatch.setattr(machine_linux.shutil, "chown", MagicMock())
    commands, made = [], set()

    def run(command):
        commands.append(command)
        if command[0] in ("groupadd", "useradd", "usermod"):
            made.add(command[0])

    monkeypatch.setattr(machine_linux, "_run", run)
    monkeypatch.setattr(machine_linux, "_absent",
                        lambda c: ("groupadd" if c[1] == "group" else "useradd") not in made)
    monkeypatch.setattr(machine_linux, "_member", lambda person: "usermod" in made)
    return tmp_path, commands


def test_the_desired_state(system):
    root, commands = system
    assert machine_linux.apply("ana") is True                        # just added
    names = [c[0] for c in commands]
    assert names[:3] == ["groupadd", "useradd", "usermod"]
    assert ["usermod", "-a", "-G", "steerholm", "ana"] in commands
    assert stat.S_IMODE((root / "store").stat().st_mode) == 0o700
    machine_linux.shutil.chown.assert_called_with(root / "store", "steerholm", "steerholm")
    assert stat.S_IMODE((root / "etc" / "environment").stat().st_mode) == 0o600
    daemon = (root / "units" / "steerholm.service").read_text()
    assert "User=steerholm" in daemon and "ExecStart=/usr/local/bin/holm serve" in daemon
    assert "Requires=steerholm-spawner.service" in daemon
    spawner = (root / "units" / "steerholm-spawner.service").read_text()
    assert "ExecStart=/usr/local/bin/holm spawner --daemon-account steerholm" in spawner
    assert "User=" not in spawner                                    # root
    assert ["systemctl", "daemon-reload"] in commands
    assert commands[-1][:3] == ["systemctl", "enable", "--quiet"]


def test_applying_it_again_changes_nothing(system):
    root, commands = system
    machine_linux.apply("ana")
    (root / "etc" / "environment").write_text("HTTPS_PROXY=http://proxy:3128\n")   # the admin's
    files = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    commands.clear()
    assert machine_linux.apply("ana") is False                       # already a member
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == files
    names = [c[0] for c in commands]
    assert "groupadd" not in names and "useradd" not in names and "usermod" not in names
    assert ["systemctl", "daemon-reload"] not in commands


def test_a_new_binary_place_rewrites_the_units(system, monkeypatch):
    root, commands = system
    machine_linux.apply(None)
    commands.clear()
    monkeypatch.setattr(machine_linux, "binary", lambda: "/opt/holm")
    machine_linux.apply(None)
    assert ["systemctl", "daemon-reload"] in commands
    assert "ExecStart=/opt/holm serve" in (root / "units" / "steerholm.service").read_text()


def test_the_old_tmpfiles_rule_goes(system):
    root, _ = system
    rule = root / "tmpfiles.d" / "steerholm.conf"
    rule.parent.mkdir()
    rule.write_text("d /run/steerholm 0750 steerholm steerholm\n")
    machine_linux.apply(None)
    assert not rule.exists()


def test_no_person_is_added_to_nothing(system):
    _, commands = system
    assert machine_linux.apply(None) is False
    assert not [c for c in commands if c[0] == "usermod"]


def test_stop_only_what_is_there(system):
    root, commands = system
    machine_linux.stop()
    assert commands == []                                            # a first install
    machine_linux.apply(None)
    commands.clear()
    machine_linux.stop()
    assert commands == [["systemctl", "stop", "steerholm.service", "steerholm-spawner.service"]]


def test_a_failed_command_says_which(monkeypatch):
    monkeypatch.setattr(subprocess, "run",
                        MagicMock(return_value=MagicMock(returncode=9, stderr="no\n", stdout="")))
    with pytest.raises(RuntimeError, match="groupadd --system steerholm failed: no"):
        machine_linux._run(["groupadd", "--system", "steerholm"])


class TestThePerUserDaemonRetires:
    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setattr(per_user_install.sys, "platform", "linux")
        unit = tmp_path / ".config" / "systemd" / "user" / "steerholm.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Service]\n")
        old = tmp_path / ".local" / "bin" / "holm"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"\x7fELF the per-user binary")
        run = MagicMock(return_value=MagicMock(returncode=0))
        monkeypatch.setattr(per_user_install.subprocess, "run", run)
        monkeypatch.setattr(machine, "runs", lambda uid, binary, command: False)
        return tmp_path, unit, old, run

    def test_its_service_and_binary_go(self, home):
        import pwd
        root, unit, old, run = home
        per_user_install._retire_per_user_daemon(f"uid:{os.getuid()}", root)
        assert not unit.exists() and not old.exists()
        name = pwd.getpwuid(os.getuid()).pw_name
        assert run.call_args_list[0].args[0] == [
            "runuser", "-u", name, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{os.getuid()}",
            "systemctl", "--user", "disable", "--now", "steerholm"]

    def test_a_service_manager_not_running_is_no_failure(self, home):
        root, unit, old, run = home
        run.return_value = MagicMock(returncode=1)
        per_user_install._retire_per_user_daemon(f"uid:{os.getuid()}", root)
        assert not unit.exists() and not old.exists()

    def test_retired_even_when_the_state_does_not_move(self, home, tmp_path, monkeypatch):
        root, unit, old, _ = home
        store = tmp_path / "store"
        store.mkdir()
        (store / "config.json").write_text("{}")                     # a system install of its own
        (root / ".steerholm").mkdir()
        (root / ".steerholm" / "config.json").write_text("{}")
        monkeypatch.setattr(per_user_install, "invoking_person",
                            lambda: (f"uid:{os.getuid()}", root / ".steerholm"))
        assert "was not moved" in per_user_install.run(store)
        assert not unit.exists() and not old.exists()

    def test_a_holm_pip_installed_there_is_kept(self, home):
        root, unit, old, run = home
        old.write_text("#!/usr/bin/python3\nfrom steerholm.main import app\n")
        per_user_install._retire_per_user_daemon(f"uid:{os.getuid()}", root)
        assert old.exists() and not unit.exists()

    def test_nothing_there_runs_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(per_user_install.sys, "platform", "linux")
        run = MagicMock()
        monkeypatch.setattr(per_user_install.subprocess, "run", run)
        per_user_install._retire_per_user_daemon(f"uid:{os.getuid()}", tmp_path)
        assert not run.called


class TestASetupThatFails:
    """Steerholm is left as it was, and running setup again finishes it."""

    @pytest.fixture
    def setup(self, tmp_path, monkeypatch):
        from steerholm import machine
        calls = []
        services = MagicMock()
        services.installed.return_value = True
        services.stop.side_effect = lambda: calls.append("stop")
        services.start.side_effect = lambda: calls.append("start")
        services.apply.return_value = False
        monkeypatch.setattr(machine, "services", lambda: services)
        monkeypatch.setattr(machine, "_person_name", lambda: None)
        store = tmp_path / "store"
        store.mkdir()
        return machine, services, calls, store

    @pytest.mark.parametrize("where", ["stop", "apply", "move"])
    def test_the_services_run_again(self, setup, monkeypatch, where):
        machine, services, calls, store = setup
        boom = RuntimeError("it failed")
        if where == "stop":                     # part way: one service down
            services.stop.side_effect = lambda: (calls.append("stop"), (_ for _ in ()).throw(boom))
        elif where == "apply":
            services.apply.side_effect = boom
        else:
            monkeypatch.setattr(machine.per_user_install, "run", MagicMock(side_effect=boom))
        with pytest.raises(RuntimeError, match="it failed"):
            machine.setup(store)
        assert calls == ["stop", "start"]

    def test_a_first_install_starts_nothing_it_did_not_have(self, setup):
        machine, services, calls, store = setup
        services.installed.return_value = False
        services.apply.side_effect = RuntimeError("it failed")
        with pytest.raises(RuntimeError):
            machine.setup(store)
        assert calls == ["stop"]

    def test_running_it_again_finishes_a_move_that_failed(self, setup, monkeypatch, tmp_path):
        import shutil
        from pathlib import Path
        machine, services, calls, store = setup
        source = tmp_path / "home" / ".steerholm"
        shutil.copytree(Path(__file__).parent.parent / "fixtures" / "per_user" / "0.1.2" / ".steerholm",
                        source)
        monkeypatch.setattr(per_user_install, "invoking_person",
                            lambda: (f"uid:{os.getuid()}", source))
        real = per_user_install._set_owner
        monkeypatch.setattr(per_user_install, "_set_owner",
                            MagicMock(side_effect=RuntimeError("it failed")))
        with pytest.raises(RuntimeError):
            machine.setup(store)
        monkeypatch.setattr(per_user_install, "_set_owner", real)
        moved, _ = machine.setup(store)
        assert moved.agents == 2 and (store / "config.json").exists()
        assert calls == ["stop", "start", "stop", "start"]


class TestTheRefusalSaysWhy:
    @pytest.fixture
    def group(self, monkeypatch):
        import grp
        import pwd
        from steerholm import admin
        me = pwd.getpwuid(os.getuid()).pw_name

        def as_listed(members, session_has_it):
            entry = MagicMock(gr_mem=members, gr_gid=4242)
            monkeypatch.setattr(grp, "getgrnam", lambda name: entry)
            monkeypatch.setattr(os, "getgroups", lambda: [4242] if session_has_it else [1])
        return admin, me, as_listed

    def test_added_since_signing_in(self, group):
        admin, me, as_listed = group
        as_listed([me], session_has_it=False)
        assert admin._refusal() == admin.JOINED_AFTER_SIGN_IN

    def test_not_a_member(self, group):
        admin, me, as_listed = group
        as_listed(["someone-else"], session_has_it=False)
        assert admin._refusal() == admin.NOT_ALLOWED

    def test_no_group_on_this_machine(self, monkeypatch):
        import grp
        from steerholm import admin
        monkeypatch.setattr(grp, "getgrnam", MagicMock(side_effect=KeyError("steerholm")))
        assert admin._refusal() == admin.NOT_ALLOWED


def test_the_services_run_the_file_not_the_link_to_it(tmp_path, monkeypatch):
    # /usr/local/bin/holm links to the file in root's folder, which the
    # services run: /usr/local/bin can be a person's.
    import sys
    from steerholm import machine
    real = tmp_path / "steerholm" / "holm"
    real.parent.mkdir()
    real.write_text("")
    link = tmp_path / "bin" / "holm"
    link.parent.mkdir()
    link.symlink_to(real)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(link))
    assert machine.binary() == str(real)
