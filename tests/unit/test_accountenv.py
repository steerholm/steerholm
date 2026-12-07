"""The account's environment, read fresh for every server start."""
import os
from types import SimpleNamespace

import pytest

from steerholm import accountenv

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows reads no shell")


@pytest.mark.asyncio
async def test_the_accounts_own_variables_are_read():
    env = await accountenv.account_env()
    assert env.get("PATH")
    assert set(k.upper() for k in env) <= set(accountenv.DEFAULT_INHERITED_ENV_VARS)
    home = "USERPROFILE" if os.name == "nt" else "HOME"
    assert env[home] == os.path.expanduser("~")


@pytest.mark.skipif(os.name != "nt", reason="Windows' own environment block")
@pytest.mark.asyncio
async def test_windows_gives_every_variable_the_sdk_passes_on():
    # The spawner will rely on this block alone; in the per-user install the SDK
    # would fill a gap from the daemon's environment and hide it.
    env = await accountenv.account_env()
    assert set(accountenv.DEFAULT_INHERITED_ENV_VARS) - set(env) == set()


def _shell(tmp_path, monkeypatch, body: str):
    """A stand-in login shell: runs `body`, then the command it is given."""
    script = tmp_path / "shell"
    script.write_text(f'#!/bin/sh\n{body}\nshift 3\neval "$1"\n')
    script.chmod(0o755)
    monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_shell=str(script)))
    return script


@posix_only
@pytest.mark.asyncio
async def test_it_is_what_the_shells_startup_files_set_now(tmp_path, monkeypatch):
    # What they print is not taken for the environment, nor is any variable
    # outside the SDK's list.
    _shell(tmp_path, monkeypatch, "echo 'Welcome back'\n"
           "export PATH=/home/u/.nvm/bin:/usr/bin SECRET_TOKEN=t\n"
           "export SHELL='() { :; }'")
    env = await accountenv.account_env()
    assert env["PATH"] == "/home/u/.nvm/bin:/usr/bin"
    assert "SECRET_TOKEN" not in env
    assert "SHELL" not in env                 # a shell function, as the SDK skips


@posix_only
@pytest.mark.asyncio
async def test_a_shell_that_hangs_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(accountenv, "SHELL_TIMEOUT", 0.3)
    script = _shell(tmp_path, monkeypatch, "sleep 5")
    with pytest.raises(accountenv.AccountEnvError, match=f"{script}.*did not finish starting"):
        await accountenv.account_env()


@posix_only
@pytest.mark.asyncio
async def test_a_shell_that_exits_early_is_reported(tmp_path, monkeypatch):
    _shell(tmp_path, monkeypatch, "exit 3")
    with pytest.raises(accountenv.AccountEnvError, match="exited with code 3"):
        await accountenv.account_env()


@posix_only
@pytest.mark.asyncio
async def test_a_shell_that_cannot_run_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr("pwd.getpwuid",
                        lambda uid: SimpleNamespace(pw_shell=str(tmp_path / "missing")))
    with pytest.raises(accountenv.AccountEnvError, match="Could not run your login shell"):
        await accountenv.account_env()


@posix_only
@pytest.mark.parametrize("shell,flags", [("/bin/bash", ["-l", "-i"]), ("/bin/tcsh", ["-i"])])
def test_csh_and_tcsh_start_interactive_without_the_login_flag(monkeypatch, shell, flags):
    # csh takes -l only as its sole flag.
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout=(accountenv._MARKER + "\nPATH=/x\n").encode(), returncode=0)

    monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_shell=shell))
    monkeypatch.setattr(accountenv.subprocess, "run", run)
    assert accountenv._from_login_shell() == {"PATH": "/x"}
    assert calls[0][:-1] == [shell, *flags, "-c"]


@posix_only
@pytest.mark.asyncio
async def test_names_are_matched_exactly(tmp_path, monkeypatch):
    # On Linux and macOS `path` is not `PATH`.
    _shell(tmp_path, monkeypatch, "export path=/not-it")
    assert "path" not in await accountenv.account_env()


@posix_only
@pytest.mark.asyncio
async def test_a_startup_file_can_tell_it_is_being_read(tmp_path, monkeypatch):
    # The guard the docs give for lines like `exec tmux`.
    _shell(tmp_path, monkeypatch,
           '[ -z "$STEERHOLM_RESOLVING_ENVIRONMENT" ] && exec false\n'
           "export PATH=/guarded")
    assert (await accountenv.account_env())["PATH"] == "/guarded"


@posix_only
@pytest.mark.asyncio
async def test_a_path_keeps_its_bytes(tmp_path, monkeypatch):
    _shell(tmp_path, monkeypatch, "export PATH=$(printf '/home/jos\\303\\251/bin')")
    assert (await accountenv.account_env())["PATH"] == "/home/josé/bin"


@posix_only
def test_macos_gets_at_most_16_groups_with_the_accounts_own_among_them(monkeypatch):
    account = SimpleNamespace(pw_uid=1001, pw_gid=20, pw_name="u", pw_dir="/Users/u")
    monkeypatch.setattr(accountenv.os, "getgrouplist", lambda name, gid: list(range(100, 130)) + [20])
    monkeypatch.setattr(accountenv.sys, "platform", "darwin")
    groups = accountenv.run_as(account)["extra_groups"]
    assert len(groups) == 16 and groups[0] == 20
    monkeypatch.setattr(accountenv.sys, "platform", "linux")
    assert len(accountenv.run_as(account)["extra_groups"]) == 31
