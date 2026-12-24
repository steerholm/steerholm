"""`holm setup` and its per-user move, on the state the released per-user
installs really left (tests/fixtures/per_user, written by the published
binaries: scripts/make_per_user_fixtures.sh).

The move runs as another account than the one that wrote the state, as it does
on a machine: the person's keyring is not the one this test process sees (the
suite's keyring is an empty in-memory one, tests/conftest.py)."""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import bcrypt
import pytest
from typer.testing import CliRunner

import steerholm.config as config_mod
from steerholm import machine, migrations
from steerholm.main import app
from steerholm.migrations import per_user_install

FIXTURES = Path(__file__).parent.parent / "fixtures" / "per_user"
VERSIONS = sorted(p.name for p in FIXTURES.iterdir())
ME = "S-1-5-21-1-2-3-1001" if os.name == "nt" else f"uid:{os.getuid()}"


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "system" / "store"
    path.mkdir(parents=True)
    path.chmod(0o700)                                        # as the machine's desired state makes it
    return path


def _per_user(tmp_path, version):
    """The person's per-user folder, as `version` left it."""
    source = tmp_path / "home" / ".steerholm"
    shutil.copytree(FIXTURES / version / ".steerholm", source)
    keys = dict(line.split() for line in (FIXTURES / version / "keys").read_text().splitlines())
    return source, keys


@pytest.fixture
def person(monkeypatch):
    def as_person(source):
        monkeypatch.setattr(per_user_install, "invoking_person", lambda: (ME, source))
    return as_person


def _manager(monkeypatch, store):
    monkeypatch.setattr(config_mod, "CONFIG_DIR", store)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", store / "config.json")
    monkeypatch.setattr(config_mod, "POLICIES_DIR", store / "policies")
    return config_mod.ConfigManager()


@pytest.mark.parametrize("version", VERSIONS)
def test_each_release_moves_whole(version, tmp_path, store, person, monkeypatch):
    source, keys = _per_user(tmp_path, version)
    person(source)
    shape = migrations.resolve_version(migrations.MigrationStore(source))
    moved = per_user_install.run(store)
    assert migrations.resolve_version(migrations.MigrationStore(store)) == shape  # the daemon's to upgrade
    migrations.run(store)                                    # as the daemon does when it starts

    assert (moved.servers, moved.agents) == (2, 2)
    assert moved.kept_at == source.with_name(".steerholm.imported") and moved.kept_at.exists()
    assert not source.exists()
    assert migrations.resolve_version(migrations.MigrationStore(store)) == migrations.CURRENT_VERSION
    assert not (store / per_user_install.STAGING).exists()

    manager = _manager(monkeypatch, store)
    git, api = manager.get_server("git"), manager.get_server("api")
    assert git.command == "uvx mcp-server-git" and api.url == "http://127.0.0.1:9000/mcp"
    if version != "0.1.0":                                   # --env came in 0.1.1
        assert git.env == {"GIT_AUTHOR_NAME": "ana"}
    entries = [git, api, manager.get_agent("coder"), manager.get_agent("reviewer")]
    assert {e.owner.id for e in entries} == {ME}

    coder = manager.load_policy("coder")
    rules = coder.permissions[git.id]
    assert [r.name for r in rules] == ["git_*"]
    assert [(p.arg_name, p.pattern) for p in rules[0].policies] == [("repo_path", "/home/ana/**")]
    assert api.id in manager.load_policy("reviewer").permissions

    if version >= "0.1.2":                                   # the key hash was in config.json
        assert moved.without_key == []
        for name, key in keys.items():
            assert bcrypt.checkpw(key.encode(), manager.get_agent(name).key_hash.encode())
    else:                                                    # in the person's keyring
        assert moved.without_key == ["coder", "reviewer"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_moved_files_are_the_store_owners_alone(tmp_path, store, person):
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    os.chmod(source / "config.json", 0o644)
    person(source)
    per_user_install.run(store)
    for folder, _, files in os.walk(store):
        assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700, folder
        assert os.stat(folder).st_uid == store.stat().st_uid
        for name in files:
            assert stat.S_IMODE(os.stat(os.path.join(folder, name)).st_mode) == 0o600, name


@pytest.mark.skipif(os.name != "nt", reason="Windows access lists")
def test_the_moved_files_are_the_daemons_and_the_administrators_alone(tmp_path, store, person):
    # Each its own access list: a move keeps what a file inherited where it was
    # made, which was staging's, the administrators' alone.
    from steerholm import winacl
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    person(source)
    per_user_install.run(store)
    want = sorted([winacl.SYSTEM, winacl.ADMINISTRATORS, config_mod.DAEMON_SID])
    for folder, _, files in os.walk(store):
        for path in [Path(folder)] + [Path(folder, name) for name in files]:
            if path == store:
                continue
            assert winacl.is_protected(path), path
            assert winacl.owner_of(path) == winacl.ADMINISTRATORS, path
            assert sorted(sid for sid, _ in winacl.grants_of(path)) == want, path


@pytest.mark.skipif(os.name == "nt", reason="POSIX owners")
def test_a_folder_is_given_away_only_once_what_is_in_it_is(tmp_path, store, person, monkeypatch):
    # Until then it is root's: no name in it can be swapped for a link.
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    person(source)
    given = []                                  # ("file", its folder's inode) | ("folder", inode)
    chown, fchown = os.chown, os.fchown

    def by_name(path, uid, gid, *, dir_fd=None, follow_symlinks=True):
        assert dir_fd is not None and not follow_symlinks, f"{path} given away by its path"
        given.append(("file", os.fstat(dir_fd).st_ino))
        chown(path, uid, gid, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    staged = store / per_user_install.STAGING
    inodes = {}

    def by_descriptor(fd, uid, gid):
        given.append(("folder", os.fstat(fd).st_ino))
        inodes.update(staged=os.stat(staged).st_ino, policies=os.stat(staged / "policies").st_ino)
        fchown(fd, uid, gid)

    monkeypatch.setattr(os, "chown", by_name)
    monkeypatch.setattr(os, "fchown", by_descriptor)
    per_user_install.run(store)
    folders = [inode for kind, inode in given if kind == "folder"]
    assert len(folders) == len(set(folders)) > 1                    # each once; policies too
    for i, (kind, inode) in enumerate(given):
        if kind == "file":
            assert ("folder", inode) in given[i + 1:], "a folder was given away before its files"
    # Deepest first: policies before the staging folder, which is last.
    assert given.index(("folder", inodes["policies"])) < given.index(("folder", inodes["staged"]))
    assert given[-1] == ("folder", inodes["staged"])


def test_the_audit_log_moves_and_the_per_user_files_do_not(tmp_path, store, person):
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    (source / "events-000001.jsonl").write_text('{"decision": "allowed"}\n')
    (source / "daemon.log").write_text("the per-user daemon's")
    (source / "update-check.json").write_text("{}")
    person(source)
    per_user_install.run(store)
    assert (store / "events-000001.jsonl").exists()
    assert not (store / "daemon.log").exists() and not (store / "update-check.json").exists()


@pytest.mark.parametrize("left", ["config.json", "migrations/version", "events-000001.jsonl"])
def test_a_store_that_is_not_empty_is_never_written(tmp_path, store, person, left):
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    (store / left).parent.mkdir(parents=True, exist_ok=True)
    (store / left).write_text("theirs")
    person(source)
    said = per_user_install.run(store)
    assert "was not moved" in said and str(source) in said
    assert (store / left).read_text() == "theirs"
    assert sorted(p.name for p in store.rglob("*")) == sorted(Path(left).parts)
    assert (source / "config.json").exists()


def test_nothing_to_move(tmp_path, store, person):
    person(tmp_path / "home" / ".steerholm")
    assert per_user_install.run(store) is None
    assert list(store.iterdir()) == []


def test_no_person_is_said(store, monkeypatch):
    monkeypatch.setattr(per_user_install, "invoking_person", lambda: None)
    assert "sudo" in per_user_install.run(store)


def test_a_folder_in_use_fails_before_anything_changes(tmp_path, store, person, monkeypatch):
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    person(source)
    monkeypatch.setattr(Path, "rename", _fails)
    with pytest.raises(PermissionError):
        per_user_install.run(store)
    assert list(store.iterdir()) == [] and (source / "config.json").exists()


def test_a_move_that_stopped_before_config_is_redone(tmp_path, store, person):
    source, _ = _per_user(tmp_path, VERSIONS[0])
    source.rename(source.with_name(".steerholm.moving"))
    (store / per_user_install.STAGING / "policies").mkdir(parents=True)
    (store / "policies").mkdir()                             # moved in before the stop
    (store / "policies" / "stale.json").write_text("{}")
    person(source)
    moved = per_user_install.run(store)
    assert moved.agents == 2 and moved.kept_at.exists()
    assert not source.with_name(".steerholm.moving").exists()
    assert not (store / per_user_install.STAGING).exists()
    migrations.run(store)                                    # and the daemon still upgrades it whole
    assert migrations.resolve_version(migrations.MigrationStore(store)) == migrations.CURRENT_VERSION
    assert sorted(p.name for p in (store / "policies").iterdir()) == sorted(
        f"{a['id']}.json" for a in json.loads((store / "config.json").read_text())["agents"].values())


def test_a_move_that_stopped_before_the_last_rename_is_finished(tmp_path, store, person, monkeypatch):
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    person(source)
    real = Path.rename
    monkeypatch.setattr(Path, "rename",
                        lambda self, to: _fails() if Path(to).name.endswith(".imported") else real(self, to))
    with pytest.raises(PermissionError):
        per_user_install.run(store)
    monkeypatch.setattr(Path, "rename", real)
    config = (store / "config.json").read_bytes()
    moved = per_user_install.run(store)
    assert moved.agents == 2 and moved.kept_at == source.with_name(".steerholm.imported")
    assert (store / "config.json").read_bytes() == config    # not moved twice
    assert not source.with_name(".steerholm.moving").exists()


def _fails(*_):
    raise PermissionError("in use")


def test_an_earlier_kept_folder_is_not_overwritten(tmp_path, store, person):
    source, _ = _per_user(tmp_path, VERSIONS[-1])
    earlier = source.with_name(".steerholm.imported")
    earlier.mkdir()
    person(source)
    moved = per_user_install.run(store)
    assert moved.kept_at == source.with_name(".steerholm.imported-2") and earlier.exists()


@pytest.mark.skipif(os.name == "nt", reason="sudo")
class TestInvokingPersonUnix:
    def test_the_account_that_ran_sudo(self, monkeypatch):
        import pwd
        monkeypatch.setenv("SUDO_UID", str(os.getuid()))
        home = pwd.getpwuid(os.getuid()).pw_dir
        assert per_user_install.invoking_person() == (ME, Path(home) / ".steerholm")

    @pytest.mark.parametrize("uid", [None, "0", "", "x"])
    def test_no_person(self, monkeypatch, uid):
        if uid is None:
            monkeypatch.delenv("SUDO_UID", raising=False)
        else:
            monkeypatch.setenv("SUDO_UID", uid)
        assert per_user_install.invoking_person() is None

    def test_an_account_since_deleted(self, monkeypatch):
        monkeypatch.setenv("SUDO_UID", "4000000000")
        assert per_user_install.invoking_person() is None


@pytest.mark.skipif(os.name != "nt", reason="the elevated session")
class TestInvokingPersonWindows:
    def test_the_account_signed_in_to_the_session(self, monkeypatch):
        # Elevated with an administrator's password, the process is theirs:
        # the person is the session's.
        from steerholm import admin
        me = admin.own_identity()
        monkeypatch.setattr(admin, "own_identity", lambda: "S-1-5-21-1-2-3-500")
        monkeypatch.setattr(per_user_install, "_session_person", lambda: me)
        assert per_user_install.invoking_person() == (
            me, Path(os.environ["APPDATA"]) / "steerholm")

    def test_with_no_one_signed_in_the_process_own_account(self, monkeypatch):
        from steerholm import admin
        monkeypatch.setattr(per_user_install, "_session_person", lambda: None)
        me = admin.own_identity()
        assert per_user_install.invoking_person()[0] == me

    def test_the_profile_is_the_machines_record(self):
        from steerholm import admin
        assert per_user_install.profile(admin.own_identity()) == Path.home()

    def test_app_data_is_where_the_account_has_it(self):
        # Read from their settings, as Explorer does: redirected, it is there.
        from steerholm import admin
        me = admin.own_identity()
        assert per_user_install.app_data(me) == Path(os.environ["APPDATA"])
        assert per_user_install.app_data(me, local=True) == Path(os.environ["LOCALAPPDATA"])

    def test_app_data_of_an_account_not_signed_in_is_in_its_profile(self, monkeypatch, tmp_path):
        monkeypatch.setattr(per_user_install, "profile", lambda sid: tmp_path)
        assert per_user_install.app_data("S-1-5-21-1-2-3-1001") == tmp_path / "AppData" / "Roaming"
        assert (per_user_install.app_data("S-1-5-21-1-2-3-1001", local=True)
                == tmp_path / "AppData" / "Local")

    def test_system_is_no_person(self, monkeypatch):
        from steerholm import admin
        monkeypatch.setattr(per_user_install, "_session_person", lambda: None)
        monkeypatch.setattr(admin, "own_identity", lambda: "S-1-5-18")
        assert per_user_install.invoking_person() is None


@pytest.mark.usefixtures("system_install")
class TestSetup:
    runner = CliRunner()

    @pytest.fixture
    def elevated(self, monkeypatch, store):
        monkeypatch.setattr(machine, "is_elevated", lambda: True)
        monkeypatch.setattr(machine, "services", lambda: None)       # the OS's part: its own tests
        monkeypatch.setattr(config_mod, "system_store", lambda: store)

    def test_refused_unless_elevated(self, monkeypatch, store):
        monkeypatch.setattr(machine, "is_elevated", lambda: False)
        monkeypatch.setattr(config_mod, "system_store", lambda: store)
        result = self.runner.invoke(app, ["setup"])
        assert result.exit_code == 1 and "Run this" in result.output
        assert list(store.iterdir()) == []

    def test_moves_and_records_the_version(self, elevated, tmp_path, store, person):
        from steerholm import __version__
        source, _ = _per_user(tmp_path, VERSIONS[0])
        person(source)
        result = self.runner.invoke(app, ["setup"])
        assert result.exit_code == 0, result.output
        assert "Moved 2 server(s) and 2 agent(s)" in result.output
        assert "coder, reviewer" in result.output and "holm rotate agent" in result.output
        assert (store / machine.VERSION_FILE).read_text() == __version__ + "\n"

    def test_says_when_it_added_them_to_the_group(self, elevated, monkeypatch):
        monkeypatch.setattr(machine, "setup", lambda store: (None, True))
        result = self.runner.invoke(app, ["setup"])
        assert result.exit_code == 0 and "Sign out and" in result.output

    def test_running_it_again_changes_nothing(self, elevated, tmp_path, store, person):
        source, _ = _per_user(tmp_path, VERSIONS[-1])
        person(source)
        assert self.runner.invoke(app, ["setup"]).exit_code == 0
        before = {p: p.read_bytes() for p in store.rglob("*") if p.is_file()}
        result = self.runner.invoke(app, ["setup"])
        assert result.exit_code == 0 and result.output == ""
        assert {p: p.read_bytes() for p in store.rglob("*") if p.is_file()} == before



@pytest.mark.skipif(not (sys.platform.startswith("linux") or sys.platform == "darwin"),
                    reason="pgrep")
class TestRuns:
    """`machine.runs` finds an account's service by the file it runs and its
    command, matched whole, characters a pattern would read included."""

    @staticmethod
    def _daemon(path):
        """`<path> serve`, as the per-user service ran it: a copy of bash, which
        keeps the name it is run as, reading the script `serve`."""
        path.parent.mkdir(exist_ok=True)
        shutil.copy(shutil.which("bash"), path)
        (path.parent / "serve").write_text("sleep 30\n")
        return subprocess.Popen([str(path), "serve"], cwd=path.parent,
                                start_new_session=True)

    @staticmethod
    def _end(proc):
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()

    def test_a_process_running_it_until_it_ends(self, tmp_path):
        binary = tmp_path / "a dir.(x)" / "holm"
        proc = self._daemon(binary)
        try:
            assert machine.runs(os.getuid(), str(binary), "serve")
        finally:
            self._end(proc)
        assert not machine.runs(os.getuid(), str(binary), "serve")

    def test_not_another_file_or_account(self, tmp_path):
        binary = tmp_path / "bin" / "holm"
        proc = self._daemon(binary.with_name("holmx"))
        try:
            assert not machine.runs(os.getuid(), str(binary), "serve")
            assert machine.runs(os.getuid(), str(binary.with_name("holmx")), "serve")
            assert not machine.runs(os.getuid() + 1, str(binary.with_name("holmx")), "serve")
        finally:
            self._end(proc)

    def test_not_their_holm_update(self, tmp_path):
        # It started this setup, and runs until setup ends.
        binary = tmp_path / "bin" / "holm"
        binary.parent.mkdir()
        shutil.copy(shutil.which("bash"), binary)
        (binary.parent / "update").write_text("sleep 30\n")
        proc = subprocess.Popen([str(binary), "update"], cwd=binary.parent,
                                start_new_session=True)
        try:
            assert not machine.runs(os.getuid(), str(binary), "serve")
            assert machine.runs(os.getuid(), str(binary), "update")
        finally:
            self._end(proc)

    def test_pgrep_failing_is_said(self, monkeypatch):
        monkeypatch.setattr(machine.subprocess, "run",
                            lambda *a, **k: subprocess.CompletedProcess(a, 2, "", "bad\n"))
        with pytest.raises(RuntimeError, match="pgrep failed: bad"):
            machine.runs(0, "/usr/local/steerholm/holm", "serve")
